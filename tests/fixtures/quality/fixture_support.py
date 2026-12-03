"""Acceptance-only inspection and specific failure probes for generated notebooks."""

import ast
import base64
import json
import textwrap
import uuid


def notebook_source(path):
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.workspace import ExportFormat

    return base64.b64decode(WorkspaceClient().workspace.export(str(path), format=ExportFormat.SOURCE).content).decode()


def notebook_configuration(path):
    for node in ast.walk(ast.parse(notebook_source(path))):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "quality_rules" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("Generated notebook has no inline quality configuration")


def _unchanged_tables(spark, configuration, params):
    """Delta IDs and versions detect writes, replacement, creation and deletion."""
    target = params["catalog_name"] + "." + configuration["target"]
    tables = [target, target + "_quarantine", params["catalog_name"] + ".quality.dqx_metrics"]
    states = {}
    for table in tables:
        if not spark.catalog.tableExists(table):
            if table != target + "_quarantine":
                raise AssertionError("Acceptance fixture is missing required table: " + table)
            states[table] = None
            continue
        quoted = ".".join("`" + part.replace("`", "``") + "`" for part in table.split("."))
        detail = spark.sql("DESCRIBE DETAIL " + quoted).first()
        version = spark.sql("DESCRIBE HISTORY " + quoted + " LIMIT 1").first().version
        states[table] = (detail.id, version)
    return states


def _condition_matches(condition, expected):
    return isinstance(condition, str) and any(
        condition == item or condition.startswith(item + ".") for item in expected
    )


def _check_failure_proof(result, probe):
    proof = json.loads(result)
    if not isinstance(proof, dict) or any(proof.get(key) != probe[key] for key in ("nonce", "check_id", "expression")):
        raise AssertionError("Missing or mismatched SQL expression failure proof")
    if proof.get("kind") == "SQL_ERROR" and _condition_matches(proof.get("condition"), probe["conditions"]):
        return proof
    if proof.get("kind") == "DQX_SKIP" and proof.get("message") == probe["skip_message"]:
        return proof
    raise AssertionError("Notebook did not prove the expected SQL error or check-specific DQX skip")


def _probe_source(probe):
    # Only the negative copy uses this observer. There is no runtime prevalidation.
    return (
        "\n_expression_probe = "
        + repr(probe)
        + "\n_expression_failure_proof = None\n"
        + textwrap.dedent("""
        class _ExpectedExpressionFailure:
            def __init__(self, engine):
                self.engine = engine

            def apply_checks_by_metadata(self, df, checks):
                global _expression_failure_proof
                from pyspark.sql import functions as F

                try:
                    matching = [check for check in checks if check["name"] == _expression_probe["check_id"]]
                    if (len(matching) != 1 or matching[0]["check"]["arguments"]["expression"]
                            != _expression_probe["expression"]):
                        raise AssertionError("Probe did not receive the expected modified rule")
                    checked = self.engine.apply_checks_by_metadata(df, checks)
                    skipped = checked.select(F.explode(F.concat(
                        F.coalesce(F.col("_errors"), F.array()),
                        F.coalesce(F.col("_warnings"), F.array()),
                    )).alias("failure")).where(
                        (F.col("failure.name") == _expression_probe["check_id"])
                        & F.col("failure.skipped")
                        & (F.col("failure.message") == _expression_probe["skip_message"])
                    ).take(1)
                except Exception as error:
                    method = getattr(error, "getCondition", None) or getattr(error, "getErrorClass", None)
                    condition = method() if callable(method) else None
                    if not isinstance(condition, str) or not any(
                        condition == item or condition.startswith(item + ".")
                        for item in _expression_probe["conditions"]
                    ):
                        raise
                    _expression_failure_proof = {**_expression_probe, "kind": "SQL_ERROR", "condition": condition}
                    raise
                else:
                    if skipped:
                        _expression_failure_proof = {**_expression_probe, "kind": "DQX_SKIP",
                                                     "message": skipped[0].failure.message}
                    return checked

        quality_engine = _ExpectedExpressionFailure(quality_engine)
        """)
    )


def expect_expression_failure(
    dbutils, spark, path, expression, params, *, expected_conditions, assignment="quality_record_rules"
):
    """Require a specific native SQL error/skip and unchanged target and audit tables.

    Import, permission, infrastructure and unrelated notebook errors propagate.
    A normal exit, a different check's skip or an unobserved empty-input failure
    cannot satisfy this negative test. The observer requires the real notebook to
    reject an observed skip before any write.
    """
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.workspace import ImportFormat, Language

    source = notebook_source(path)
    tree = ast.parse(source)
    node = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == assignment for t in n.targets)
    )
    checks = ast.literal_eval(node.value)
    if assignment in ("aggregate_rules", "quality_record_rules"):
        checks[0]["definition"]["expression"] = expression
        check_id = checks[0]["id"]
    else:
        checks[0]["check"]["arguments"]["expression"] = expression
        check_id = checks[0]["name"]
    probe = {
        "nonce": uuid.uuid4().hex,
        "check_id": check_id,
        "expression": expression,
        "conditions": tuple(expected_conditions),
        "skip_message": "Check evaluation skipped due to invalid sql expression: '" + expression + "'",
    }
    lines = source.splitlines(keepends=True)
    cell_end = next(
        (i for i in range(node.end_lineno, len(lines)) if lines[i].startswith("# COMMAND ----------")), len(lines)
    )
    cell = assignment + " = " + repr(checks) + "\n" + "".join(lines[node.end_lineno : cell_end])
    catcher = textwrap.dedent("""
        except Exception as error:
            if _expression_failure_proof is None:
                raise
            if _expression_failure_proof["kind"] == "DQX_SKIP" and (
                not isinstance(error, ValueError) or str(error) not in (
                    "DQX skipped checks due to invalid technical configuration; refusing a partial evaluation",
                    "DQX skipped a monitoring check; refusing a partial evaluation",
                )
            ):
                raise
            import json
            dbutils.notebook.exit(json.dumps(_expression_failure_proof))
        raise AssertionError("Expected expression failure was not raised by the generated notebook")
        """)
    lines[node.lineno - 1 : cell_end] = [_probe_source(probe) + "try:\n" + textwrap.indent(cell, "    ") + catcher]
    configuration = next(
        ast.literal_eval(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "quality_rules" for t in n.targets)
    )
    before = _unchanged_tables(spark, configuration, params)
    copy = str(path) + "__invalid_" + probe["nonce"]
    client = WorkspaceClient()
    created = False
    try:
        client.workspace.import_(
            copy,
            content=base64.b64encode("".join(lines).encode()).decode(),
            format=ImportFormat.SOURCE,
            language=Language.PYTHON,
            overwrite=True,
        )
        created = True
        result = dbutils.notebook.run(copy, 180, params)
        return _check_failure_proof(result, probe)
    finally:
        try:
            after = _unchanged_tables(spark, configuration, params)
            if before != after:
                raise AssertionError(f"Negative SQL probe changed target or audit tables: {before} -> {after}")
        finally:
            if created:
                client.workspace.delete(copy)
