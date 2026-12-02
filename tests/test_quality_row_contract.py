"""Routing uses DQX's row contract rather than an independent function catalogue."""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location(
    "quality_runtime", Path(__file__).parents[1] / "utils/QualityFramework.py"
)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class RowContractTests(unittest.TestCase):
    def test_dqx_resolves_checks_and_unmarked_dataset_rules_are_rejected(self):
        class RowRule:
            pass

        def dataset_function():
            pass

        dataset = SimpleNamespace(name="dataset", check_func=dataset_function)
        serializer = ModuleType("databricks.labs.dqx.checks_serializer")
        serializer.deserialize_checks = Mock(return_value=[dataset])
        rule = ModuleType("databricks.labs.dqx.rule")
        rule.DQRowRule = RowRule
        rule.CHECK_FUNC_ROW_PRESERVING_ATTRIBUTE = "dqx_row_preserving"
        checks = [{"name": "dataset", "check": {"function": "future_function", "arguments": {}}}]
        with patch.dict(sys.modules, {serializer.__name__: serializer, rule.__name__: rule}):
            with self.assertRaisesRegex(ValueError, "does not guarantee input row preservation: dataset"):
                runtime.validate_row_preserving_checks(checks)
            serializer.deserialize_checks.return_value = [dataset, dataset]
            with self.assertRaisesRegex(ValueError, "exactly one rule"):
                runtime.validate_row_preserving_checks(checks)
            serializer.deserialize_checks.return_value = [dataset]
            dataset_function.dqx_row_preserving = True
            runtime.validate_row_preserving_checks(checks)
            serializer.deserialize_checks.assert_called_with(checks)
            # Native DQX resolution failures must remain technical failures.
            serializer.deserialize_checks.side_effect = RuntimeError("DQX invalid configuration")
            with self.assertRaisesRegex(RuntimeError, "DQX invalid configuration"):
                runtime.validate_row_preserving_checks(checks)
