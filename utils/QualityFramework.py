"""Shared quality evaluation, validation and audit I/O for generated notebooks.

DQX is needed only when quality-enabled artifacts execute. No cloud I/O occurs
at import time. Target writes remain owned by generated DML notebooks.
"""

from __future__ import annotations

import json
import math
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any


class QualityThresholdExceeded(RuntimeError):
    pass


class QualityViolationFailed(RuntimeError):
    pass


ACTION_PRIORITY = {"keep": 1, "drop": 2, "quarantine": 3, "fail": 4}


def violation_action(rule):
    default = "quarantine" if rule.get("severity", "error") == "error" else "keep"
    return rule.get("onViolation", default)


def violation_priority(rule):
    return ACTION_PRIORITY[violation_action(rule)]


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


def bind_monitoring_sql(sql: str) -> str:
    """Bind placeholders outside quotes/comments; leave every other byte alone.

    This scanner does not parse or validate SQL. IDENTIFIER parameters keep model
    target binding separate from SQL text. Quoted tokens, escaped/doubled quotes,
    line comments and nested block comments are copied verbatim.
    """
    parts = []
    index = 0
    while index < len(sql):
        start = index
        if sql[index] in ("'", '"', "`"):
            quote = sql[index]
            raw = (
                index > 0
                and sql[index - 1] in "rR"
                and (index < 2 or not (sql[index - 2].isalnum() or sql[index - 2] == "_"))
            )
            backslash_escape = quote != "`" and not raw
            delimiter = quote * 3 if quote != "`" and sql.startswith(quote * 3, index) else quote
            index += len(delimiter)
            while index < len(sql):
                if backslash_escape and sql[index] == "\\":
                    index += 2
                elif sql.startswith(delimiter, index):
                    index += len(delimiter)
                    if len(delimiter) == 1 and sql.startswith(delimiter, index):
                        index += 1
                    else:
                        break
                else:
                    index += 1
        elif sql.startswith("--", index):
            while index < len(sql) and sql[index] not in "\r\n":
                index += 1
        elif sql.startswith("/*", index):
            index += 2
            depth = 1
            while index < len(sql) and depth:
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
        elif sql.startswith("{target}", index):
            parts.append("IDENTIFIER(:dm8_target)")
            index += len("{target}")
            continue
        else:
            index += 1
        parts.append(sql[start:index])
    return "".join(parts)


def native_check(rule: dict[str, Any]) -> dict[str, Any]:
    definition = rule["definition"]
    name = rule["id"]
    criticality = "error" if rule.get("severity", "error") == "error" else "warn"
    if definition["type"] == "sql":
        arguments = {"expression": definition["expression"]}
        if "description" in rule:
            arguments["msg"] = rule["description"]
        value = {"check": {"function": "sql_expression", "arguments": arguments}}
    else:
        if definition["format"] != "json" or not isinstance(definition["value"], dict):
            raise ValueError("DQX requires one native JSON rule object")
        value = definition["value"]
        check = value.get("check")
        if not isinstance(check, dict) or not isinstance(check.get("function"), str) or not check["function"].strip():
            raise ValueError("Native DQX rules require a check object with a function name")
        columns = check.get("for_each_column")
        if columns is not None and (not isinstance(columns, list) or len(columns) > 1):
            raise ValueError("for_each_column must not expand a DataM8 check into multiple DQX rules")
        for field, expected in (("name", name), ("criticality", criticality)):
            if field in value and value[field] != expected:
                raise ValueError(f"Native DQX {field} conflicts with DataM8 ({expected!r})")
    return {**value, "name": name, "criticality": criticality}


def evaluate_aggregate_monitoring(sql, query_args, rules, ctx, engine):
    """Run one aggregate query and evaluate each check against the same collected row."""
    spark = ctx["spark"]
    check_ids = ", ".join(rule["id"] for rule in rules)
    try:
        query_df = spark.sql(bind_monitoring_sql(sql), args=query_args)
        schema = query_df.schema
        rows = query_df.take(2)
        measurement = validate_aggregate_result(schema, rows)
    except Exception as error:
        error.add_note(f"Aggregate monitoring query for [{check_ids}]")
        raise

    metrics = []
    measurement_df = None
    checked_rows = measurement["checked_rows"]
    for rule in rules:
        # Keep the authored query in the audit record for each check.
        rule = {**rule, "input": {**rule["input"], "query": sql}}
        if checked_rows == 0 and rule["input"].get("onEmpty", "evaluate") == "no_data":
            status = "NO_DATA"
        else:
            try:
                # Detach DQX evaluation from the original SQL and keep Spark's result types.
                if measurement_df is None:
                    measurement_df = spark.createDataFrame(rows, schema=schema)
                status = _evaluate_aggregate_check(measurement_df, native_check(rule), engine)
            except Exception as error:
                error.add_note(f"Aggregate monitoring check {rule['id']}")
                raise
        metrics.append(metric(rule, ctx, "monitoring", checked_rows, None, measurement["measured_value"], status))
    return metrics


def _evaluate_aggregate_check(measurement_df, check, engine):
    validate_row_preserving_checks([check])
    results = engine.apply_checks_by_metadata(measurement_df, [check]).take(2)
    if len(results) != 1:
        raise ValueError("DQX must preserve the single aggregate result row")
    failures = (results[0]["_errors"] or []) + (results[0]["_warnings"] or [])
    if any(failure["skipped"] for failure in failures):
        raise ValueError("DQX skipped a monitoring check; refusing a partial evaluation")
    return "FAILED" if failures else "PASSED"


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
