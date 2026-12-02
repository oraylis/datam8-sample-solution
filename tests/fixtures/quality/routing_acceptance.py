# Databricks notebook source
"""Opt-in acceptance of Quality v2 routing and the independent quality gate."""

import uuid
from datetime import datetime, timezone
from pathlib import Path

for key in ("catalog_name", "owner", "workspace_root"):
    dbutils.widgets.text(key, "")
catalog = dbutils.widgets.get("catalog_name")
assert catalog.startswith("dm8_quality_test_"), "Use an isolated quality test catalog"
root = Path(dbutils.widgets.get("workspace_root"))
notebooks = root / "output/databricks/notebooks/020-Core"
entity = "MasterData/Customer/QualityActionProbe"
target = f"{catalog}.core.MasterData_Customer_QualityActionProbe"
quarantine = target + "_quarantine"
input_table = f"{catalog}.acceptance.quality_actions_input"
params = {
    "catalog_name": catalog,
    "owner": dbutils.widgets.get("owner"),
    "quality_input_table": input_table,
}
spark.sql(f"CREATE SCHEMA IF NOT EXISTS `{catalog}`.acceptance")
for table in (target, quarantine):
    spark.sql(f"DROP TABLE IF EXISTS {table}")
dbutils.notebook.run(str(notebooks / "ddl" / entity), 180, params)
run_id = "quality-actions-" + uuid.uuid4().hex


def load(ids, scenario, *, fails=False):
    schema = "Id INT, Amount DOUBLE, Email STRING, Updated TIMESTAMP"
    observed_at = datetime.now(timezone.utc)
    spark.createDataFrame([(i, 1.0, "test@example.test", observed_at) for i in ids], schema).write.mode(
        "overwrite"
    ).saveAsTable(input_table)
    try:
        dbutils.notebook.run(str(notebooks / "dml" / entity), 180, dict(params, job_run_id=f"{run_id}-{scenario}"))
    except Exception:
        if not fails:
            raise
    else:
        assert not fails, f"Expected {scenario} to fail"


def table_ids(table):
    return sorted(row.Id for row in spark.table(table).select("Id").collect())


def version(table):
    return spark.sql(f"DESCRIBE HISTORY {table}").first().version


def metrics(scenario):
    rows = (
        spark.table(f"{catalog}.quality.dqx_metrics")
        .where(f"entity_id = 9015 AND run_id = '{run_id}-{scenario}'")
        .collect()
    )
    assert len(rows) == 5, "Expected exactly one metric per enabled check"
    return {row.check_id: row for row in rows}


load([1, 2, 3, 4, 6], "mixed")
assert table_ids(target) == [1, 4]
assert table_ids(quarantine) == [3, 6]
assert metrics("mixed")["info_drop"].severity == "info"
assert metrics("mixed")["info_drop"].failed_rows == 2
target_version, quarantine_version = version(target), version(quarantine)

# Info drops the only row. Neither the target nor the quarantine changes.
load([2], "drop_all")
assert (version(target), version(quarantine)) == (target_version, quarantine_version)
assert metrics("drop_all")["info_drop"].failed_rows == 1

# Fail beats drop on row 5 and aborts even the quarantine of another row.
for _ in range(2):
    load([1, 3, 5], "fail", fails=True)
    assert (version(target), version(quarantine)) == (target_version, quarantine_version)
    assert metrics("fail")["warning_fail"].failed_rows == 1

# Two error rules hit the same row. With two input rows the gate sees 50%.
load([7, 4], "distinct_errors")
assert table_ids(target) == [4, 7]
assert metrics("distinct_errors")["keep_errors"].failed_rows == 1
assert metrics("distinct_errors")["second_error"].failed_rows == 1

# Both errors still count for kept rows. The gate fails after writing the target.
load([7], "gate", fails=True)
assert table_ids(target) == [7]
assert version(quarantine) == quarantine_version
assert metrics("gate")["keep_errors"].failed_rows == 1
dbutils.notebook.exit("PASSED")
