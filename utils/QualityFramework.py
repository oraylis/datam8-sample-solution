"""Technical quality validation and audit I/O; execution stays in notebooks.

DQX is needed only when quality-enabled artifacts execute. No cloud I/O occurs
at import time. Target writes remain owned by generated DML notebooks.
"""

from __future__ import annotations

import json
import math
import uuid
from collections import Counter
from datetime import datetime, timezone


class QualityThresholdExceeded(RuntimeError):
    pass


class QualityViolationFailed(RuntimeError):
    pass


ACTION_PRIORITY = {"keep": 1, "drop": 2, "quarantine": 3, "fail": 4}


def violation_priority(rule):
    default = "quarantine" if rule.get("severity", "error") == "error" else "keep"
    return ACTION_PRIORITY[rule.get("onViolation", default)]


def context(spark, target_table, spec, job_run_id="", attempt_id=""):
    return {
        "spark": spark,
        "target": target_table.replace("`", ""),
        "entityId": spec["entityId"],
        "ruleSetHash": spec["ruleSetHash"],
        "runId": str(job_run_id or uuid.uuid4()),
        "attemptId": str(attempt_id or "0"),
        "evaluatedAt": datetime.now(timezone.utc),
    }


def validate_aggregate_result(schema, rows):
    """Validate already collected aggregate rows without executing another Spark action."""
    from pyspark.sql import types as T

    if len(schema.names) != 2 or set(schema.names) != {"checked_rows", "measured_value"}:
        raise ValueError("Monitoring SQL must return exactly checked_rows and measured_value")
    count_type = schema["checked_rows"].dataType
    if not (
        isinstance(count_type, (T.ByteType, T.ShortType, T.IntegerType, T.LongType))
        or isinstance(count_type, T.DecimalType)
        and count_type.scale == 0
    ):
        raise ValueError("checked_rows must have an integer data type")
    measure_type = schema["measured_value"].dataType
    if not isinstance(measure_type, (T.NumericType, T.NullType)):
        raise ValueError("measured_value must be numeric or NULL")
    if len(rows) != 1:
        raise ValueError("Monitoring SQL must return exactly one row")
    row = rows[0]
    count = row["checked_rows"]
    measured = row["measured_value"]
    if count is None or isinstance(count, bool) or not 0 <= count <= 9223372036854775807:
        raise ValueError("checked_rows must be a nonnegative, non-NULL BIGINT-compatible integer")
    if measured is not None and not math.isfinite(float(measured)):
        raise ValueError("measured_value must be finite or NULL")
    return {"checked_rows": int(count), "measured_value": measured}


def validate_target_columns(schema):
    if any(f.name.startswith("__dm8_dq_") or f.name in ("_errors", "_warnings", "_dq_info") for f in schema):
        raise ValueError("Target uses reserved quality audit column names")


def validate_row_preserving_checks(checks):
    """Require DQX's own row-preservation contract before routing/counting rows.

    Resolution and argument validation belong to DQX at runtime. No function
    catalogue is maintained here. Unmarked dataset checks cannot safely be
    used with DataM8's row counts or quarantine routing.
    """
    from databricks.labs.dqx.checks_serializer import deserialize_checks
    from databricks.labs.dqx.rule import DQRowRule, CHECK_FUNC_ROW_PRESERVING_ATTRIBUTE

    rules = deserialize_checks(checks)
    if Counter(rule.name for rule in rules) != Counter(check["name"] for check in checks):
        raise ValueError("DQX must resolve each DataM8 check ID to exactly one rule with the same name")
    for rule in rules:
        if not isinstance(rule, DQRowRule) and not getattr(rule.check_func, CHECK_FUNC_ROW_PRESERVING_ATTRIBUTE, False):
            raise ValueError("DQX check does not guarantee input row preservation: " + rule.name)


def quote(name):
    return "`" + name.replace("`", "``") + "`"


def metric(rule, ctx, execution, total, failed, measured, status):
    return {
        "entity_id": int(ctx["entityId"]),
        "target_table": ctx["target"],
        "run_id": ctx["runId"],
        "attempt_id": ctx["attemptId"],
        "rule_set_hash": ctx["ruleSetHash"],
        "check_id": rule["id"],
        "execution": execution,
        "severity": rule.get("severity", "error"),
        "evaluated_at": ctx["evaluatedAt"],
        "checked_rows": int(total),
        "failed_rows": int(failed) if failed is not None else None,
        "measured_value": float(measured) if measured is not None else None,
        "parameters": json.dumps(rule, sort_keys=True),
        "status": status,
    }


def write_quarantine(invalid, quarantine_count, ctx):
    from pyspark.sql import functions as F

    if invalid is None or not quarantine_count:
        return
    audit = F.to_json(
        F.struct(
            F.col("_errors").alias("errors"),
            F.col("_warnings").alias("warnings"),
            F.lit(ctx["runId"]).alias("runId"),
            F.lit(ctx["attemptId"]).alias("attemptId"),
            F.lit(ctx["ruleSetHash"]).alias("ruleSetHash"),
            F.lit(ctx["evaluatedAt"]).alias("evaluatedAt"),
        )
    )
    rows = invalid.withColumn("__dm8_dq_audit", audit).drop("_errors", "_warnings", "_dq_info")
    (
        rows.write.format("delta")
        .mode("append")
        .option("mergeSchema", "true")
        .option("txnAppId", f"dm8-quality-quarantine:{ctx['entityId']}:{ctx['runId']}:{ctx['attemptId']}")
        .option("txnVersion", 0)
        .saveAsTable(ctx["target"] + "_quarantine")
    )


def write_metrics(metrics, ctx):
    if not metrics:
        return
    spark = ctx["spark"]
    table = quote(ctx["target"].replace("`", "").split(".")[0]) + ".quality.dqx_metrics"
    schema = spark.table(table).schema
    rows = spark.createDataFrame(metrics, schema=schema)
    execution = metrics[0]["execution"]
    (
        rows.write.format("delta")
        .mode("append")
        .option("txnAppId", f"dm8-quality-metrics:{execution}:{ctx['entityId']}:{ctx['runId']}:{ctx['attemptId']}")
        .option("txnVersion", 0)
        .saveAsTable(table)
    )
    return rows
