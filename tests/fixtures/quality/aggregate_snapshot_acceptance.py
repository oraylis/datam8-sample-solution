# Databricks notebook source
"""Execute the generated aggregate cell with an observable, volatile source.

The accumulator/UDF instruments test input only; the model SQL and native DQX
expression remain unchanged. No Delta tables or audit records are written.
"""

import ast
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
tree = ast.parse(notebook_source(path))
start = next(
    i
    for i, n in enumerate(tree.body)
    if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "rule"
)
end = next(
    i
    for i in range(start, len(tree.body))
    if isinstance(tree.body[i], ast.Expr)
    and isinstance(tree.body[i].value, ast.Call)
    and isinstance(tree.body[i].value.func, ast.Attribute)
    and tree.body[i].value.func.attr == "append"
)
cell = ast.Module(body=tree.body[start : end + 1], type_ignores=[])
evaluations = spark.sparkContext.accumulator(0)


def counted_email(_):
    evaluations.add(1)
    return "valid@example.test"


view = "dq_snapshot_" + uuid.uuid4().hex
source = spark.range(0, 1, numPartitions=1).select(
    F.udf(counted_email, T.StringType()).asNondeterministic()(F.col("id")).alias("Email")
)
source.createOrReplaceTempView(view)
metrics = []
namespace = {
    "spark": spark,
    "quality_runtime": quality,
    "quality_engine": DQEngineCore(WorkspaceClient(), spark),
    "quality_query_args": {"dm8_target": "`" + view + "`"},
    "monitoring_metrics": metrics,
    "quality_context": {
        "entityId": 9001,
        "target": view,
        "runId": "snapshot",
        "attemptId": "0",
        "ruleSetHash": "test-only",
        "evaluatedAt": None,
    },
}
try:
    exec(compile(cell, "generated_aggregate_cell", "exec"), namespace)
    assert evaluations.value == 1, evaluations.value
    assert len(metrics) == 1
    assert metrics[0]["checked_rows"] == 1 and metrics[0]["measured_value"] == 1.0, metrics
    assert metrics[0]["status"] == "PASSED", metrics
finally:
    spark.catalog.dropTempView(view)
dbutils.notebook.exit(
    json.dumps(
        {
            "status": "PASSED",
            "dqx_version": version("databricks-labs-dqx"),
            "source_evaluations": evaluations.value,
            "metric": metrics[0],
        }
    )
)
