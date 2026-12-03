"""Negative acceptance must never pass on unrelated failures or changed Delta tables."""

import ast
import base64
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location(
    "quality_fixture_support", Path(__file__).parent / "fixtures/quality/fixture_support.py"
)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)

SOURCE = """quality_rules = {'entityId': 1, 'target': 'core.Probe'}
quality_record_rules = [
    {'id': 'required', 'execution': 'enforcement', 'definition': {'type': 'sql', 'expression': 'Id > 0'}}
]
enforcement_checks = [quality_runtime.native_check(rule) for rule in quality_record_rules]
quality_engine.apply_checks_by_metadata(input_df, enforcement_checks)
"""


class FailureProbeTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.dbutils = Mock()
        self.params = {"catalog_name": "isolated", "job_run_id": "negative"}
        self.state = {"target": ("target-id", 1), "quarantine": ("q-id", 2), "metrics": ("metrics-id", 3)}
        self.sdk = types.ModuleType("databricks.sdk")
        self.sdk.WorkspaceClient = Mock(return_value=self.client)
        self.workspace = types.ModuleType("databricks.sdk.service.workspace")
        self.workspace.ImportFormat = types.SimpleNamespace(SOURCE="SOURCE")
        self.workspace.Language = types.SimpleNamespace(PYTHON="PYTHON")
        self.modules = patch.dict(
            sys.modules, {"databricks.sdk": self.sdk, "databricks.sdk.service.workspace": self.workspace}
        )
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.source = patch.object(fixture, "notebook_source", return_value=SOURCE)
        self.source.start()
        self.addCleanup(self.source.stop)
        self.states = patch.object(fixture, "_unchanged_tables", return_value=self.state)
        self.snapshot = self.states.start()
        self.addCleanup(self.states.stop)

    def proof(self, **changes):
        content = self.client.workspace.import_.call_args.kwargs["content"]
        tree = ast.parse(base64.b64decode(content).decode())
        probe = next(
            ast.literal_eval(n.value)
            for n in tree.body
            if isinstance(n, ast.Assign)
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "_expression_probe"
        )
        return {
            "nonce": probe["nonce"],
            "check_id": probe["check_id"],
            "expression": probe["expression"],
            "kind": "SQL_ERROR",
            "condition": "PARSE_SYNTAX_ERROR",
            **changes,
        }

    def run_probe(self):
        return fixture.expect_expression_failure(
            self.dbutils, Mock(), "/probe", "NOT SQL (", self.params, expected_conditions=("PARSE_SYNTAX_ERROR",)
        )

    def test_accepts_specific_sql_condition_and_deletes_copy(self):
        self.dbutils.notebook.run.side_effect = lambda *args: json.dumps(self.proof())
        self.assertEqual(self.run_probe()["kind"], "SQL_ERROR")
        self.assertEqual(self.snapshot.call_count, 2)
        self.client.workspace.delete.assert_called_once()

    def test_accepts_only_skip_of_exact_rule_and_expression(self):
        self.dbutils.notebook.run.side_effect = lambda *args: json.dumps(
            self.proof(kind="DQX_SKIP", message="Check evaluation skipped due to invalid sql expression: 'NOT SQL ('")
        )
        self.assertEqual(self.run_probe()["kind"], "DQX_SKIP")
        self.dbutils.notebook.run.side_effect = lambda *args: json.dumps(
            self.proof(kind="DQX_SKIP", message="Check evaluation skipped due to invalid check filter")
        )
        with self.assertRaises(AssertionError):
            self.run_probe()

    def test_infrastructure_import_and_permission_errors_propagate(self):
        for error in [PermissionError("denied"), ImportError("missing package"), ConnectionError("transport failed")]:
            with self.subTest(error=error):
                self.dbutils.notebook.run.side_effect = error
                with self.assertRaises(type(error)):
                    self.run_probe()
        self.assertEqual(self.client.workspace.delete.call_count, 3)

    def test_unrelated_conditions_wrong_nonce_and_other_check_cannot_pass(self):
        for override in [
            {"condition": "INSUFFICIENT_PERMISSIONS"},
            {"check_id": "other"},
            {"nonce": "stale"},
            {"kind": "DQX_SKIP", "message": "unrelated"},
        ]:
            with self.subTest(override=override):
                self.dbutils.notebook.run.side_effect = lambda *args: json.dumps(self.proof(**override))
                with self.assertRaises(AssertionError):
                    self.run_probe()
        self.dbutils.notebook.run.side_effect = lambda *args: "normal successful exit"
        with self.assertRaises(ValueError):
            self.run_probe()

    def test_target_quarantine_or_metric_change_fails_even_with_expected_error(self):
        self.dbutils.notebook.run.side_effect = lambda *args: json.dumps(self.proof())
        for table in self.state:
            with self.subTest(table=table):
                after = {**self.state, table: ("changed-table-id", 99)}
                self.snapshot.side_effect = [self.state, after]
                with self.assertRaisesRegex(AssertionError, "changed target or audit tables"):
                    self.run_probe()
        self.assertEqual(self.client.workspace.delete.call_count, 3)
