"""Solution-owned native DQX metadata and literal monitoring table bindings."""

from __future__ import annotations

import hashlib
import json
import re
from html import escape
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

from datam8.errors import Datam8ValidationError
from datam8.quality import validate_quality_value


# Load the same adapter the notebooks deploy, regardless of the CLI working directory.
_runtime_path = Path(__file__).resolve().parents[3] / "utils" / "QualityFramework.py"
_runtime_spec = spec_from_file_location("dm8_solution_quality", _runtime_path)
assert _runtime_spec is not None and _runtime_spec.loader is not None
_runtime = module_from_spec(_runtime_spec)
_runtime_spec.loader.exec_module(_runtime)
native_check = _runtime.native_check


def _python_literal(value: Any, depth: int = 0) -> str:
    """Render inline notebook data with standard block indentation."""
    indent = "    " * depth
    child = indent + "    "
    if isinstance(value, dict) and value:
        if depth and all(not isinstance(item, (dict, list)) for item in value.values()):
            inline = repr(value)
            if len(child) + len(inline) <= 80:
                return inline
        items = [f"{child}{key!r}: {_python_literal(item, depth + 1)}," for key, item in value.items()]
        return "{\n" + "\n".join(items) + f"\n{indent}" + "}"
    if isinstance(value, list) and value and any(isinstance(item, (dict, list)) for item in value):
        items = [f"{child}{_python_literal(item, depth + 1)}," for item in value]
        return "[\n" + "\n".join(items) + f"\n{indent}]"
    return repr(value)


def _rule_overview(rules: list[dict[str, Any]]) -> str:
    lines = []
    for rule in rules:
        definition_type = "SQL" if rule["definition"]["type"] == "sql" else "Native DQX"
        severity = rule.get("severity", "error").title()
        line = f"# MAGIC - `{rule['id']}` ({definition_type}, {severity})"
        if rule["execution"] == "enforcement":
            line += f". On violation: `{_runtime.violation_action(rule)}`."
        elif "input" in rule:
            mode = rule["input"].get("onEmpty", "evaluate")
            behavior = "Report `NO_DATA`" if mode == "no_data" else "Run the check"
            line += f". When the query returns no rows: {behavior}."
        if rule.get("description"):
            description = " ".join(rule["description"].split())
            description = re.sub(r"([\\`*_|\[\]~])", r"\\\1", escape(description, quote=False))
            line += (" " if line.endswith(".") else ". ") + description
        lines.append(line)
    return "\n".join(lines)


def quoted(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def notebook_quality(entity: Any, target: str) -> dict[str, Any] | None:
    quality = getattr(entity, "quality", None)
    if quality is None or not quality.checks:
        return None
    value = quality.model_dump(mode="json", exclude_unset=True)
    validate_quality_value(value)
    checks = [r for r in value["checks"] if r.get("enabled", True)]
    if not checks:
        return None
    enforcement = [r for r in checks if r["execution"] == "enforcement"]
    rows = [r for r in checks if r["execution"] == "monitoring" and "input" not in r]
    sql_rules_by_query: dict[str, list[dict[str, Any]]] = {}
    for rule in checks:
        try:
            native_check(rule)
        except ValueError as error:
            raise Datam8ValidationError(
                message=f"Entity {entity.id} quality check {rule['id']}: {error}",
                details={"entityId": entity.id, "checkId": rule["id"], "field": "definition"},
            ) from error
        if "input" in rule:
            query = rule["input"]["query"]
            sql_rules_by_query.setdefault(query, []).append(rule)
    digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    context = {"entityId": entity.id, "ruleSetHash": digest, "target": target}
    return {
        "monitoring_context_literal": _python_literal({**context, "checkCount": len(checks) - len(enforcement)}),
        "enforcement_context_literal": _python_literal({
            **context,
            "checkCount": len(enforcement),
            "maxFailureRatePct": value.get("maxFailureRatePct"),
        }),
        "enforcement": enforcement,
        "enforcement_rules_literal": _python_literal(enforcement),
        "enforcement_overview": _rule_overview(enforcement),
        "monitoring_rows": rows,
        "row_rules_literal": _python_literal(rows),
        "row_overview": _rule_overview(rows),
        "monitoring_sql_inputs": [
            {
                "title": query_rules[0]["id"],
                "overview": _rule_overview(query_rules),
                "rules_literal": _python_literal([
                    {**rule, "input": {key: item for key, item in rule["input"].items() if key != "query"}}
                    for rule in query_rules
                ]),
                "sql_literal": (
                    "(\n" + "\n".join(f"    {line!r}" for line in query.splitlines(keepends=True)) + "\n)"
                    if "\n" in query else repr(query)
                ),
            }
            for query, query_rules in sql_rules_by_query.items()
        ],
    }


def quality_ddl(columns: list[dict], zone: str, table: str, *, enforcement: bool = True) -> dict[str, str]:
    reserved = [
        c["name"]
        for c in columns
        if c["name"].startswith("__dm8_dq_") or c["name"] in ("_errors", "_warnings", "_dq_info")
    ]
    if reserved:
        raise ValueError("Target uses reserved quality audit column names: " + ", ".join(reserved))
    fields = [f"{quoted(c['name'])} {c['delta_type']}" for c in columns]
    fields.append("`__dm8_dq_audit` STRING")
    statements = {
        "quarantine_sql": f"CREATE TABLE IF NOT EXISTS `{{catalog_name}}`.{quoted(zone)}."
        f"{quoted(table + '_quarantine')} (\n  " + ",\n  ".join(fields) + "\n) USING DELTA;",
        "metrics_schema_sql": "CREATE SCHEMA IF NOT EXISTS `{catalog_name}`.quality;",
        "metrics_sql": """CREATE TABLE IF NOT EXISTS `{catalog_name}`.quality.dqx_metrics (
  entity_id BIGINT, target_table STRING, run_id STRING, attempt_id STRING, rule_set_hash STRING,
  check_id STRING, execution STRING, severity STRING, evaluated_at TIMESTAMP, checked_rows BIGINT,
  failed_rows BIGINT, measured_value DOUBLE, parameters STRING, status STRING
) USING DELTA;""",
    }
    if not enforcement:
        del statements["quarantine_sql"]
    return {name: sql_python_literal(sql) for name, sql in statements.items()}


def sql_python_literal(sql: str) -> str:
    """Keep SQL readable across source lines without allowing Python string escapes."""
    return '"""' + sql.replace("\\", "\\\\").replace('"""', '\\"""') + '"""'
