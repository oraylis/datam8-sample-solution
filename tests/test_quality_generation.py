"""Rules are literal model expressions; only monitoring table placeholders bind."""

import copy
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from datam8.errors import Datam8ValidationError
from datam8_model.quality import Quality

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "generate/databricks-lake/__modules"))
sys.path.insert(0, str(ROOT / "utils"))
from QualityFramework import bind_monitoring_sql, native_check  # noqa: E402
from quality_payloads import notebook_quality, quality_ddl, sql_python_literal  # noqa: E402


def entity(quality):
    return SimpleNamespace(id=77, quality=Quality.model_validate(quality))


class QualityGenerationTests(unittest.TestCase):
    def test_native_rule_metadata_is_preserved_and_info_uses_warning_channel(self):
        value = {
            "filter": "Id > 1",
            "message_expr": "'custom'",
            "user_metadata": {"nested": [None, False, 2.5]},
            "check": {
                "function": "future_function",
                "for_each_column": ["Id"],
                "arguments": {"opaque": [None, True, 0, " keep "]},
            },
        }
        definition = {"type": "native", "format": "json", "value": value}
        rule = {"id": "native", "execution": "enforcement", "severity": "info", "definition": definition}
        original = copy.deepcopy(rule)
        self.assertEqual(native_check(rule), {**value, "name": "native", "criticality": "warn"})
        self.assertEqual(rule, original)
        for changes in [
            {"name": "different"},
            {"criticality": "error"},
            {"check": {"function": "future_function", "for_each_column": ["Id", "Other"]}},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                native_check({**rule, "definition": {**definition, "value": {**value, **changes}}})

    def test_unsupported_active_native_formats_fail_with_check_context(self):
        for format_, value in [("yaml", "name: example"), ("text", "raw")]:
            rule = {
                "id": "bad",
                "execution": "monitoring",
                "definition": {"type": "native", "format": format_, "value": value},
            }
            with (
                self.subTest(format=format_),
                self.assertRaisesRegex(Datam8ValidationError, "Entity 77 quality check bad"),
            ):
                notebook_quality(entity({"checks": [rule]}), "core.Example")
            rule["enabled"] = False
            self.assertIsNone(notebook_quality(entity({"checks": [rule]}), "core.Example"))

    def test_native_and_sql_checks_share_groups_hash_and_overview(self):
        import ast

        value = json.loads((ROOT / "tests/fixtures/quality/QualityFunctionProbe.json").read_text())["quality"]
        before = copy.deepcopy(value)
        spec = notebook_quality(entity(value), "core.Example")
        enforcement = [r for r in value["checks"] if r["execution"] == "enforcement"]
        self.assertEqual(ast.literal_eval(spec["enforcement_rules_literal"]), enforcement)
        config = ast.literal_eval(spec["enforcement_context_literal"])
        self.assertEqual(config["maxFailureRatePct"], value.get("maxFailureRatePct"))
        self.assertNotIn("quality", config)
        self.assertEqual(ast.literal_eval(spec["row_rules_literal"]), [
            r for r in value["checks"] if r["execution"] == "monitoring" and "input" not in r
        ])
        self.assertEqual(len(spec["monitoring_aggregates"]), 1)
        aggregate = next(r for r in value["checks"] if "input" in r)
        group = spec["monitoring_aggregates"][0]
        self.assertEqual(ast.literal_eval(group["sql_literal"]), aggregate["input"]["query"])
        (rendered_rule,) = ast.literal_eval(group["rules_literal"])
        self.assertNotIn("query", rendered_rule["input"])
        rendered_rule["input"]["query"] = ast.literal_eval(group["sql_literal"])
        self.assertEqual(rendered_rule, aggregate)
        self.assertIn("Native DQX", spec["enforcement_overview"])
        self.assertIn("(SQL,", spec["enforcement_overview"])
        self.assertEqual(value, before)
        value["checks"][1]["description"] = "Change the full configuration hash"
        changed = notebook_quality(entity(value), "core.Example")
        self.assertNotEqual(
            ast.literal_eval(spec["enforcement_context_literal"])["ruleSetHash"],
            ast.literal_eval(changed["enforcement_context_literal"])["ruleSetHash"],
        )

    def test_expressions_are_byte_for_byte_unchanged(self):
        for expression in [
            "Amount >= 0",
            "COALESCE(Amount >= 0, FALSE)",
            "  Amount >= 0\n-- keep this comment\n",
            "TIMESTAMPDIFF(MICROSECOND, Updated, CURRENT_TIMESTAMP) <= 1",
            '"Customer Key" IS NOT NULL',
            "Id IS NULL OR COUNT(*) OVER (PARTITION BY Id, Tenant) = 1",
            "custom_rule(Id, ARRAY(1, 2)) AND EXISTS(SELECT 1 FROM some_table)",
            "NOT VALID SQL (",
            "1",
            "",  # Core validates nonblank fields, not native_check.
        ]:
            with self.subTest(expression=expression):
                native = native_check(
                    {"id": "check", "execution": "enforcement", "definition": {"type": "sql", "expression": expression}}
                )
                self.assertEqual(
                    native,
                    {
                        "name": "check",
                        "criticality": "error",
                        "check": {"function": "sql_expression", "arguments": {"expression": expression}},
                    },
                )

    def test_description_and_severity_are_the_only_optional_native_settings(self):
        rule = {
            "id": "warn",
            "execution": "monitoring",
            "severity": "warning",
            "definition": {"type": "sql", "expression": "1 = 1"},
            "description": "Explain failure",
        }
        native = native_check(rule)
        self.assertEqual(native["criticality"], "warn")
        self.assertEqual(native["check"]["arguments"]["msg"], rule["description"])
        self.assertNotIn("user_metadata", native)

    def test_notebook_metadata_has_native_rules_and_no_intermediate_assets(self):
        value = json.loads((ROOT / "tests/fixtures/quality/QualityProbe.json").read_text())["quality"]
        before = copy.deepcopy(value)
        spec = notebook_quality(entity(value), "core.Example")
        self.assertEqual(spec, notebook_quality(entity(value), "core.Example"))
        self.assertEqual(len(spec["monitoring_aggregates"]), 3)
        import ast

        native = [native_check(rule) for rule in ast.literal_eval(spec["enforcement_rules_literal"])]
        self.assertEqual(
            [r["definition"]["expression"] for r in value["checks"][:3]],
            [r["check"]["arguments"]["expression"] for r in native],
        )
        self.assertEqual(value, before)
        for removed in ["compiled", "files", "expression_groups", "monitoring_groups"]:
            self.assertNotIn(removed, spec)
        self.assertIsNone(notebook_quality(SimpleNamespace(quality=None), "core.X"))
        self.assertIsNone(notebook_quality(entity({"checks": []}), "core.X"))

    def test_query_binding_preserves_literal_relations_and_other_sql(self):
        sql = "SELECT * FROM {target} t JOIN catalog.core.allowed x ON t.Id=x.Id"
        self.assertEqual(bind_monitoring_sql(sql), sql.replace("{target}", "IDENTIFIER(:dm8_target)"))
        self.assertEqual(bind_monitoring_sql("NOT VALID SQL ("), "NOT VALID SQL (")

    def test_literals_identifiers_escapes_and_comments_are_not_bindings(self):
        for literal in [
            "'{target}'",
            "'it''s {references.unknown}'",
            r"'it\'s {target}'",
            '"{target}"',
            "`{target}`",
            "'''{references.unknown}'''",
            '"""{target}"""',
            "-- {references.unknown}\n",
            "-- {target}\r",
            "/* {target} /* {references.unknown} */ still {target} */",
        ]:
            with self.subTest(literal=literal):
                sql = literal + " FROM {target} -- {references.unknown}"
                self.assertEqual(
                    bind_monitoring_sql(sql),
                    literal + " FROM IDENTIFIER(:dm8_target) -- {references.unknown}",
                )

    def test_raw_strings_and_backtick_identifiers_do_not_escape_closing_quotes(self):
        for token in ["r'{references.unknown}\\'", 'R"{target}\\"', "`literal{target}\\`"]:
            sql = "SELECT " + token + " FROM {target}"
            self.assertEqual(bind_monitoring_sql(sql), "SELECT " + token + " FROM IDENTIFIER(:dm8_target)")

    def test_fixture_null_semantics_are_explicit_in_the_model(self):
        checks = json.loads((ROOT / "tests/fixtures/quality/QualityProbe.json").read_text())["quality"]["checks"]
        for check in checks:
            if check["id"] in ["amount_range", "updated_fresh", "row_count", "email_completeness"]:
                self.assertTrue(check["definition"]["expression"].startswith("COALESCE("))
                self.assertEqual(
                    native_check(check)["check"]["arguments"]["expression"], check["definition"]["expression"]
                )

    def test_ddl_is_nullable_and_monitoring_has_only_metrics(self):
        ddl = eval(
            quality_ddl([{"name": "Identity", "delta_type": "BIGINT"}], "core", "Example")["quarantine_sql"],
            {"__builtins__": {}},
        )
        for constraint in ["NOT NULL", "IDENTITY", "PRIMARY KEY"]:
            self.assertNotIn(constraint, ddl)
        self.assertNotIn("quarantine_sql", quality_ddl([], "core", "X", enforcement=False))
        text = 'SELECT """quoted""", \\path\nFROM `a``b`'
        self.assertEqual(eval(sql_python_literal(text), {"__builtins__": {}}), text)
