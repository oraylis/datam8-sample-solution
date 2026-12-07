# Databricks notebook source
"""Execute the generated custom SQL input with an observable, volatile source.

The accumulator/UDF instruments test input only; the model SQL and native DQX
expression remain unchanged. No Delta tables or audit records are written.
"""

import json
import sys
import uuid
from importlib.metadata import version
from pathlib import Path

from databricks.labs.dqx.engine import DQEngineCore
from databricks.sdk import WorkspaceClient
from pyspark.sql import functions as F, types as T

for key in ("workspace_root",):
    dbutils.widgets.text(key, "")
root = Path(dbutils.widgets.get("workspace_root"))
sys.path.insert(0, str(root / "utils"))
sys.path.insert(0, str(root / "tests/fixtures/quality"))
import QualityFramework as quality  # noqa: E402
from fixture_support import notebook_source  # noqa: E402

assert version("databricks-labs-dqx") == "0.17.2"
path = root / "output/databricks/notebooks/020-Core/quality/MasterData/Customer/QualityProbe"
source = notebook_source(path)
cells = source.split("# COMMAND ----------")
evaluation_cell = next(cell for cell in cells if "def evaluate_monitoring(" in cell)
query_cell = next(cell for cell in cells if "monitoring_sql =" in cell)
evaluations = spark.sparkContext.accumulator(0)


def counted_email(row_id):
    evaluations.add(1)
    return None if row_id == 0 else "valid@example.test"


view = "dq_snapshot_" + uuid.uuid4().hex
source = spark.range(0, 3, numPartitions=1).select(
    F.udf(counted_email, T.StringType()).asNondeterministic()(F.col("id")).alias("Email")
)
source.createOrReplaceTempView(view)
namespace = {
    "F": F,
    "spark": spark,
    "quality_runtime": quality,
    "quality_engine": DQEngineCore(WorkspaceClient(), spark),
    "quality_query_args": {"dm8_target": "`" + view + "`"},
    "quality_context": {
        "spark": spark,
        "entityId": 9001,
        "target": view,
        "runId": "snapshot",
        "attemptId": "0",
        "ruleSetHash": "test-only",
        "evaluatedAt": None,
    },
}
try:
    exec(compile(evaluation_cell, "generated_monitoring_evaluator", "exec"), namespace)
    exec(compile(query_cell, "generated_sql_input", "exec"), namespace)
    assert evaluations.value == 3, evaluations.value
    (metric,) = namespace["monitoring_metrics"]
    assert metric["checked_rows"] == 3 and metric["failed_rows"] == 1, metric
    assert metric["measured_value"] == 1 / 3 and metric["status"] == "FAILED", metric
finally:
    spark.catalog.dropTempView(view)
dbutils.notebook.exit(
    json.dumps(
        {
            "status": "PASSED",
            "dqx_version": version("databricks-labs-dqx"),
            "source_evaluations": evaluations.value,
            "metric": metric,
        }
    )
)
