# Databricks notebook source
"""Operator-run acceptance of generated SQL/native checks with DQX 0.17.2."""

from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import sys
import uuid

from databricks.labs.dqx.engine import DQEngineCore
from databricks.labs.dqx.errors import InvalidCheckError
from databricks.sdk import WorkspaceClient
from pyspark.sql import functions as F

assert version("databricks-labs-dqx") == "0.17.2"
for key in ("catalog_name", "owner", "workspace_root"):
    dbutils.widgets.text(key, "")
catalog = dbutils.widgets.get("catalog_name")
assert catalog.startswith("dm8_quality_test_"), "Use the isolated acceptance catalog"
root = Path(dbutils.widgets.get("workspace_root"))
sys.path.insert(0, str(root / "utils"))
sys.path.insert(0, str(root / "tests/fixtures/quality"))
import QualityFramework as quality  # noqa: E402
from fixture_support import notebook_configuration  # noqa: E402

for schema_name in ("acceptance", "quality", "core"):
    spark.sql(f"CREATE SCHEMA IF NOT EXISTS `{catalog}`.{schema_name}")
run_id = "functions-" + uuid.uuid4().hex
input_table = catalog + ".acceptance.function_input"
schema = "Id INT, Amount DOUBLE, Email STRING, Updated TIMESTAMP"
now = datetime.now(timezone.utc)
paths = {
    phase: str(root / f"output/databricks/notebooks/020-Core/{phase}/MasterData/Customer/QualityFunctionProbe")
    for phase in ("ddl", "dml", "quality")
}
params = {
    "catalog_name": catalog,
    "owner": dbutils.widgets.get("owner"),
    "quality_input_table": input_table,
    "job_run_id": run_id,
}
configuration = notebook_configuration(paths["dml"])
target = catalog + "." + configuration["target"]
for table in (target, target + "_quarantine"):
    spark.sql(f"DROP TABLE IF EXISTS {table}")
dbutils.notebook.run(paths["ddl"], 180, params)


def input_rows(rows):
    spark.createDataFrame(rows, schema).write.mode("overwrite").saveAsTable(input_table)


def metrics(audit_run):
    rows = (
        spark.table(catalog + ".quality.dqx_metrics")
        .where((F.col("entity_id") == 9013) & (F.col("run_id") == audit_run))
        .collect()
    )
    assert len(rows) == len({r.check_id for r in rows}), "Metrics must be idempotent"
    return {r.check_id: r.asDict() for r in rows}


def target_version():
    return spark.sql(f"DESCRIBE HISTORY {target} LIMIT 1").first().version


def expect_gate(parameters):
    try:
        dbutils.notebook.run(paths["dml"], 180, parameters)
    except Exception as error:
        assert "QualityThresholdExceeded" in str(error), str(error)
    else:
        raise AssertionError("Expected quality gate failure")


# NULL Amount fails two rules but counts once; warning-only rows stay valid.
input_rows(
    [
        (1, 10.0, "a@example.test", now),
        (2, 5.0, "invalid-email", now),
        (None, 25.0, "b@example.test", now),
        (3, None, "c@example.test", now),
    ]
)
dbutils.notebook.run(paths["dml"], 180, params)
assert {r.Id for r in spark.table(target).select("Id").collect()} == {1, 2}
assert spark.table(target + "_quarantine").count() == 2
main = metrics(run_id)
assert len(main) == 6
for check_id in ("id_required", "amount_positive", "sql_amount", "email_warning"):
    assert main[check_id]["failed_rows"] == 1
before = target_version()
dbutils.notebook.run(paths["quality"], 180, params)
main = metrics(run_id)
assert len(main) == 9
assert main["email_valid"]["status"] == "FAILED" and main["email_valid"]["failed_rows"] == 1
assert main["amount_range"]["status"] == "PASSED"
assert main["email_completeness"]["measured_value"] == 0.0
assert main["email_completeness"]["failed_rows"] == 0
assert target_version() == before
dbutils.notebook.run(paths["quality"], 180, params)
assert len(metrics(run_id)) == 9

# A NULL email on an otherwise valid row fails the native check on the query result.
input_rows([(1, 10.0, None, now)])
dbutils.notebook.run(paths["dml"], 180, dict(params, job_run_id=run_id + "-incomplete"))
before = target_version()
dbutils.notebook.run(paths["quality"], 180, dict(params, job_run_id=run_id + "-incomplete"))
incomplete = metrics(run_id + "-incomplete")
assert incomplete["email_completeness"]["status"] == "FAILED"
assert incomplete["email_completeness"]["checked_rows"] == 1
assert incomplete["email_completeness"]["failed_rows"] == 1
assert incomplete["email_completeness"]["measured_value"] == 1.0
assert target_version() == before

# Identical duplicates retain both physical copies and fail both key variants.
input_rows([(1, 10.0, "a@example.test", now), (1, 10.0, "a@example.test", now), (2, 5.0, "b@example.test", now)])
expect_gate(dict(params, job_run_id=run_id + "-duplicates"))
duplicates = metrics(run_id + "-duplicates")
assert duplicates["unique_id"]["checked_rows"] == 3
assert duplicates["unique_id"]["failed_rows"] == 2
assert duplicates["unique_composite"]["failed_rows"] == 2
assert spark.table(target).count() == 1 and spark.table(target).first().Id == 2
assert spark.table(target + "_quarantine").count() == 4

# Empty and all-invalid inputs preserve the last valid target.
input_rows([])
before = target_version()
dbutils.notebook.run(paths["dml"], 180, dict(params, job_run_id=run_id + "-empty"))
assert target_version() == before
assert all(r["status"] == "NO_DATA" for r in metrics(run_id + "-empty").values())
input_rows([(None, -1.0, "invalid-email", now)])
expect_gate(dict(params, job_run_id=run_id + "-invalid"))
assert target_version() == before
assert metrics(run_id + "-invalid")["id_required"]["status"] == "FAILED"
spark.sql(f"TRUNCATE TABLE {target}")
dbutils.notebook.run(paths["quality"], 180, dict(params, job_run_id=run_id + "-empty-target"))
assert all(r["status"] == "NO_DATA" for r in metrics(run_id + "-empty-target").values())

# Require DQX configuration errors specifically; infrastructure errors cannot pass.
engine = DQEngineCore(WorkspaceClient(), spark)
df = spark.createDataFrame([(1,), (1,), (2,)], "Id INT")
for function, arguments in [("dm8_function_does_not_exist", {}), ("is_not_null", {"wrong_argument": "Id"})]:
    checks = [
        {"name": "invalid_native", "criticality": "error", "check": {"function": function, "arguments": arguments}}
    ]
    try:
        engine.apply_checks_by_metadata(df, checks).collect()
    except InvalidCheckError:
        pass
    else:
        raise AssertionError("Invalid native configuration did not fail technically")

for columns in (["Id"], ["Id", "Tenant"]):
    data = df.withColumn("Tenant", F.lit("tenant"))
    checks = [
        {
            "name": "unique",
            "criticality": "error",
            "check": {"function": "is_unique", "arguments": {"columns": columns, "nulls_distinct": True}},
        }
    ]
    quality.validate_row_preserving_checks(checks)
    checked = engine.apply_checks_by_metadata(data, checks)
    assert checked.count() == 3
    assert checked.where(F.size("_errors") > 0).count() == 2

# Non-row-preserving native dataset behavior is rejected before execution/writes.
checks = [
    {
        "name": "unsupported_dataset",
        "check": {
            "function": "compare_datasets",
            "arguments": {"columns": ["Id"], "ref_columns": ["Id"], "ref_table": target},
        },
    }
]
try:
    quality.validate_row_preserving_checks(checks)
except ValueError as error:
    assert str(error) == "DQX check does not guarantee input row preservation: unsupported_dataset"
else:
    raise AssertionError("Unmarked dataset check was accepted")

# Keep check-specific skip recognition alongside existing SQL acceptance.
checks = [
    {
        "name": "skipped",
        "criticality": "error",
        "check": {"function": "sql_expression", "arguments": {"expression": "not valid SQL ("}},
    }
]
skipped = engine.apply_checks_by_metadata(df, checks)
assert skipped.where(F.exists("_errors", lambda failure: failure["skipped"])).count() == 3
dbutils.notebook.exit(json.dumps({"status": "PASSED", "run_id": run_id, "dqx_version": version("databricks-labs-dqx")}))
