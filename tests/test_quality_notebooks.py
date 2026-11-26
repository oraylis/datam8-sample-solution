"""Generate real quality notebooks and check their reviewable execution contracts."""

import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from generation_checks import check_notebook_markdown_cells  # noqa: E402
from bundle_assets import required_assets  # noqa: E402


class QualityNotebookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="dm8-readable-quality-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name) / "solution"
        excluded = {".git", ".venv", "output", "__pycache__", ".ruff_cache", ".databricks"}
        shutil.copytree(ROOT, cls.root, ignore=lambda directory, names: [n for n in names if n.casefold() in excluded])
        original = json.loads((ROOT / "tests/fixtures/quality/QualityProbe.json").read_text())
        for number, name, mode in [
            (9001, "QualityProbe", "mixed"),
            (9005, "QualityMonitorProbe", "monitor"),
            (9006, "QualityRowsProbe", "rows"),
            (9007, "QualitySummaryProbe", "summary"),
            (9008, "QualityEnforceProbe", "enforcement"),
            (9009, "QualityNoneProbe", "none"),
            (9010, "QualityNoDmlProbe", "no_dml"),
        ]:
            entity = json.loads(json.dumps(original))
            entity.update(id=number, name=name)
            checks = entity["quality"]["checks"]
            if mode in ("monitor", "rows"):
                for check in checks:
                    check["execution"] = "monitoring"
            if mode == "rows":
                entity["quality"]["checks"] = checks[:3]
            elif mode == "summary":
                entity["quality"]["checks"] = checks[3:]
            elif mode == "enforcement":
                entity["quality"]["checks"] = checks[:3]
            elif mode == "none":
                entity["quality"]["checks"] = []
            elif mode == "no_dml":
                entity["transformations"] = []
            path = cls.root / "model/020-Core/MasterData/Customer"
            (path / f"{name}.json").write_text(json.dumps(entity))
            (path / name).mkdir(exist_ok=True)
            shutil.copy2(ROOT / "tests/fixtures/quality/QualityProbe.py", path / "QualityProbe.py")
        native = json.loads((ROOT / "tests/fixtures/quality/QualityNativeProbe.json").read_text())
        reference = json.loads((ROOT / "tests/fixtures/quality/QualityReferenceProbe.json").read_text())
        (path / "QualityReferenceProbe.json").write_text(json.dumps(reference))
        shutil.copy2(ROOT / "tests/fixtures/quality/QualityReferenceProbe.py", path / "QualityReferenceProbe.py")
        (path / "QualityNativeProbe.json").write_text(json.dumps(native))
        functions = json.loads((ROOT / "tests/fixtures/quality/QualityFunctionProbe.json").read_text())
        (path / "QualityFunctionProbe.json").write_text(json.dumps(functions))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "datam8",
                "generate",
                "databricks",
                "-s",
                str(cls.root / "ORAYLISDatabricksSample.dm8s"),
                "--clean-output",
            ],
            cwd=cls.root,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.output = cls.root / "output/databricks"

    def notebook(self, phase, name="QualityProbe"):
        return (self.output / f"notebooks/020-Core/{phase}/MasterData/Customer/{name}.py").read_text()

    def test_function_notebooks_use_identical_execution_and_literal_payloads(self):
        sys.path.insert(0, str(ROOT / "generate/databricks-lake/__modules"))
        from quality_payloads import native_check

        fixture = json.loads((ROOT / "tests/fixtures/quality/QualityFunctionProbe.json").read_text())
        for phase in ("dml", "quality"):
            code = self.notebook(phase, "QualityFunctionProbe")
            tree = ast.parse(code)
            checks = [
                ast.literal_eval(node.value)
                for node in ast.walk(tree)
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(t, ast.Name) and t.id in ("enforcement_checks", "monitoring_checks")
                    for t in node.targets
                )
            ]
            expected = [
                native_check(r)
                for r in fixture["quality"]["checks"]
                if r["execution"] == ("enforcement" if phase == "dml" else "monitoring")
            ]
            self.assertCountEqual([r for group in checks for r in group], expected)
            self.assertIn("quality_engine.apply_checks_by_metadata", code)
            self.assertIn("validate_row_preserving_checks", code)
            self.assertIn("is_unique" if phase == "dml" else "is_valid_email", code)
            check_notebook_markdown_cells(self.output)
        self.assertFalse(list(self.output.rglob("*quality*.yaml")))
        self.assertFalse((self.output / "quality").exists())

    def test_fixture_function_is_present_in_generated_notebooks(self):
        functions = list(
            (self.output / "notebooks/020-Core/dml/MasterData/Customer").glob("Quality*_functions/QualityProbe.py")
        )
        self.assertGreater(len(functions), 0)
        for function in functions:
            self.assertIn("business_function = spark.table", function.read_text())

    def test_generated_cells_and_assets_are_complete(self):
        check_notebook_markdown_cells(self.output)
        for file in self.output.rglob("*.py"):
            ast.parse(file.read_text(), filename=str(file))
        required_assets(self.root / "deployment/databricks", self.output)

    def test_ddl_contains_explicit_nullable_quality_sql(self):
        code = self.notebook("ddl")
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS `{catalog_name}`.`core`.`MasterData_Customer_QualityProbe_quarantine`", code
        )
        self.assertIn("`__dm8_dq_audit` STRING", code)
        self.assertIn("CREATE SCHEMA IF NOT EXISTS", code)
        self.assertIn("quality.dqx_metrics (", code)
        self.assertNotIn("quality_runtime.ensure_tables(", code)
        assignment = next(
            n
            for n in ast.walk(ast.parse(code))
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "quarantine_sql" for t in n.targets)
        )
        literal = assignment.value.func.value.value
        self.assertNotIn("NOT NULL", literal)
        self.assertNotIn("IDENTITY", literal)
        self.assertNotIn("PRIMARY KEY", literal)
        self.assertIn("`__InsertTimestampUTC` TIMESTAMP", literal)

    def test_enforcement_order_split_and_gate_are_visible(self):
        code = self.notebook("dml")
        self.assertIn("quality_engine.apply_checks_by_metadata", code)
        self.assertIn("where(~quality_has_errors).select(*quality_input_columns)", code)
        self.assertIn("failure_rate_pct > max_failure_rate_pct", code)
        self.assertIn("SKIPPED_EMPTY_QUALITY_OUTPUT", code)
        self.assertLess(code.index("quality_runtime.write_quarantine("), code.index("final_write_df.write"))
        self.assertLess(code.index("final_write_df.write"), code.rindex("quality_runtime.write_metrics("))
        self.assertLess(
            code.rindex("quality_runtime.write_metrics("), code.rindex("raise quality_runtime.QualityThresholdExceeded")
        )
        for removed in ["enforce(", "finish_enforcement(", "monitor(", "ensure_tables("]:
            self.assertNotIn("quality_runtime." + removed, code)

    def test_monitoring_contains_sql_dqx_statuses_and_no_framework_target_write(self):
        code = self.notebook("quality")
        for part in [
            "COUNT(Email) * 1.0 / NULLIF(COUNT(*), 0)",
            "TIMESTAMPDIFF(MICROSECOND, MAX(Updated), CURRENT_TIMESTAMP)",
            "IDENTIFIER(:dm8_target)",
            "quality_engine.apply_checks_by_metadata",
            '"NO_DATA"',
            "display(monitoring_metric_df.select",
        ]:
            self.assertIn(part, code)
        for part in ["quality_runtime.monitor(", ".saveAsTable(", "QualityThresholdExceeded", "write_quarantine("]:
            self.assertNotIn(part, code)

    def test_only_configured_groups_are_rendered(self):
        self.assertIn("monitoring_checked_df", self.notebook("quality", "QualityMonitorProbe"))
        self.assertIn("monitoring_sql =", self.notebook("quality", "QualityMonitorProbe"))
        self.assertNotIn("monitoring_sql =", self.notebook("quality", "QualityRowsProbe"))
        self.assertNotIn("apply_checks_by_metadata(monitoring_df,", self.notebook("quality", "QualitySummaryProbe"))
        for name in ["QualityEnforceProbe", "QualityNoneProbe"]:
            self.assertFalse((self.output / f"notebooks/020-Core/quality/MasterData/Customer/{name}.py").exists())
        self.assertNotIn("quality_runtime", self.notebook("dml", "QualityNoneProbe"))
        self.assertNotIn("enforcement_metrics", self.notebook("dml", "QualityNoDmlProbe"))

    def test_monitoring_only_has_no_dqx_in_load_notebook_or_task(self):
        for name in ["QualityMonitorProbe", "QualityRowsProbe", "QualitySummaryProbe"]:
            code = self.notebook("dml", name)
            for text in ["DQEngine", "QualityFramework", "quality_reference_dfs", "enforcement_metrics"]:
                self.assertNotIn(text, code)
            self.assertIn('dbutils.notebook.exit("SKIPPED_EMPTY_QUALITY_OUTPUT")', code)
        jobs = yaml.safe_load((self.output / "jobs/load_sales_daily.yml").read_text())["resources"]["jobs"]
        tasks = [t for job in jobs.values() for t in job["tasks"]]
        matching = [
            t for t in tasks if t.get("notebook_task", {}).get("notebook_path", "").endswith("/QualityMonitorProbe")
        ]
        self.assertEqual(len(matching), 2)
        for task in matching:
            if "/dml/" in task["notebook_task"]["notebook_path"]:
                self.assertNotIn("libraries", task)
            else:
                self.assertNotIn("run_if", task)
                self.assertIn("libraries", task)

    def test_gate_monitoring_is_attempt_guarded_and_native_references_are_resolved(self):
        code = self.notebook("quality")
        self.assertLess(code.index("quality_upstream_result"), code.index("DQEngineCore"))
        self.assertIn('quality_gate_signal.get("attempt")', code)
        self.assertIn('quality_context["attemptId"]', self.notebook("dml"))
        native_code = self.notebook("dml", "QualityNativeProbe")
        monitor_code = self.notebook("quality", "QualityNativeProbe")
        self.assertIn("MasterData_Customer_QualityReferenceProbe", monitor_code)
        assignment = next(
            n
            for n in ast.walk(ast.parse(native_code))
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "enforcement_checks" for t in n.targets)
        )
        native = ast.literal_eval(assignment.value)
        fixture = json.loads((ROOT / "tests/fixtures/quality/QualityNativeProbe.json").read_text())
        self.assertEqual(
            [r["check"]["arguments"]["expression"] for r in native],
            [r["expression"] for r in fixture["quality"]["checks"] if r["execution"] == "enforcement"],
        )
        self.assertTrue(all("user_metadata" not in check for check in native))
        jobs = yaml.safe_load((self.output / "jobs/load_sales_daily.yml").read_text())["resources"]["jobs"]
        tasks = [t for job in jobs.values() for t in job["tasks"]]
        monitor = next(t for t in tasks if t["task_key"] == "quality_monitor_9011")
        self.assertEqual(monitor["run_if"], "ALL_DONE")
        self.assertIn("{{tasks.", monitor["notebook_task"]["base_parameters"]["quality_upstream_result"])
        self.assertEqual(monitor["libraries"], [{"pypi": {"package": "databricks-labs-dqx==0.17.2"}}])
        self.assertTrue(
            any(
                "QualityReferenceProbe" in dependency["task_key"]
                or dependency["task_key"].endswith("qualityreferenceprobe")
                for dependency in monitor["depends_on"]
            )
        )

    def test_native_rule_changes_and_last_rule_deletion_remove_stale_assets(self):
        with tempfile.TemporaryDirectory(prefix="dm8-native-crud-") as temporary:
            root = Path(temporary) / "solution"
            shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("output", "__pycache__"))
            entity_path = root / "model/020-Core/MasterData/Customer/QualityNativeProbe.json"
            entity = json.loads(entity_path.read_text())
            legacy = root / "output/databricks/quality/9011"
            legacy.mkdir(parents=True)
            for filename in [
                "manifest.json",
                "enforcement.yaml",
                "monitoring_rows.yaml",
                "monitoring_aggregate_old.yaml",
            ]:
                (legacy / filename).write_text("obsolete quality artifact")
            for mode in ("monitoring", "enforcement", "deleted"):
                if mode == "deleted":
                    entity["quality"]["checks"] = []
                else:
                    if mode == "enforcement":
                        entity["quality"]["checks"] = [c for c in entity["quality"]["checks"] if "sql" not in c]
                    for check in entity["quality"]["checks"]:
                        check["execution"] = mode
                entity_path.write_text(json.dumps(entity))
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "datam8",
                        "generate",
                        "databricks",
                        "-s",
                        str(root / "ORAYLISDatabricksSample.dm8s"),
                        "--clean-output",
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                output = root / "output/databricks"
                dml = (output / "notebooks/020-Core/dml/MasterData/Customer/QualityNativeProbe.py").read_text()
                monitor = output / "notebooks/020-Core/quality/MasterData/Customer/QualityNativeProbe.py"
                self.assertEqual("DQEngineCore" in dml, mode == "enforcement")
                self.assertEqual(monitor.exists(), mode == "monitoring")
                self.assertFalse((output / "quality").exists())
                self.assertTrue((output / "manifest.json").is_file())
                self.assertTrue((output / "jobs/load_sales_daily.yml").is_file())

    def test_rules_are_inline_and_removed_constructs_never_appear(self):
        self.assertFalse((self.output / "quality").exists())
        for file in self.output.rglob("*.py"):
            code = file.read_text()
            for removed in [
                "load_checks(",
                "validate_boolean_expression(",
                "validate_check_inputs(",
                "validate_monitoring_query(",
                "validate_checks(",
                "__dm8_dq_evaluated_at",
                "datam8_check_id",
                "manifest.json",
                "enforcement.yaml",
            ]:
                self.assertNotIn(removed, code, str(file))
        for name in ["QualityMonitorProbe", "QualityRowsProbe", "QualitySummaryProbe"]:
            ddl = self.notebook("ddl", name)
            self.assertNotIn("quarantine_sql", ddl)
            self.assertNotIn("_quarantine", ddl)
            self.assertIn("quality.dqx_metrics (", ddl)

    def test_arbitrary_and_invalid_sql_generate_without_syntax_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "solution"
            shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("output", "__pycache__"))
            entity_path = root / "model/020-Core/MasterData/Customer/QualityProbe.json"
            data = json.loads(entity_path.read_text())
            expression = "NOT VALID SQL ( CURRENT_TIMESTAMP TIMESTAMPDIFF("
            data["quality"]["checks"][0]["expression"] = expression
            data["quality"]["checks"][-1]["sql"] = "invalid SELECT FROM {target} -- keep this"
            entity_path.write_text(json.dumps(data))
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "datam8",
                    "generate",
                    "databricks",
                    "-s",
                    str(root / "ORAYLISDatabricksSample.dm8s"),
                    "--clean-output",
                ],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            code = (root / "output/databricks/notebooks/020-Core/dml/MasterData/Customer/QualityProbe.py").read_text()
            self.assertIn(repr(expression), code)

    def test_aggregate_query_executes_once_and_dqx_uses_detached_values(self):
        tree = ast.parse(self.notebook("quality"))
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
        actions = []
        original = SimpleNamespace(schema="aggregate-schema")

        def take(limit):
            actions.append("source query")
            return [{"checked_rows": 1, "measured_value": len(actions)}]

        original.take = take

        def detached(rows, schema):
            self.assertEqual(schema, "aggregate-schema")
            return SimpleNamespace(rows=rows)

        def native(df, checks):
            self.assertIsNot(df, original)
            self.assertEqual(df.rows, [{"checked_rows": 1, "measured_value": 1}])
            return SimpleNamespace(take=lambda limit: [{"_errors": [], "_warnings": []}])

        metrics = []
        namespace = {
            "spark": SimpleNamespace(sql=lambda *a, **kw: original, createDataFrame=detached),
            "quality_query_args": {},
            "quality_context": {},
            "monitoring_metrics": metrics,
            "quality_engine": SimpleNamespace(apply_checks_by_metadata=native),
            "quality_runtime": SimpleNamespace(
                validate_aggregate_result=lambda schema, rows: rows[0],
                validate_row_preserving_checks=lambda checks: None,
                metric=lambda rule, ctx, mode, count, failed, value, status: (value, status),
            ),
        }
        exec(compile(ast.Module(body=tree.body[start : end + 1], type_ignores=[]), "aggregate", "exec"), namespace)
        self.assertEqual(actions, ["source query"])
        self.assertEqual(metrics, [(1, "PASSED")])

    def test_reference_without_matching_databricks_table_is_rejected_with_alias(self):
        for folder in ("040-Consumer", "raw"):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "solution"
                shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("output", "__pycache__"))
                reference = root / "model/020-Core/MasterData/Customer/QualityReferenceProbe.json"
                destination = root / "model" / folder / "QualityReferenceProbe.json"
                destination.parent.mkdir(parents=True, exist_ok=True)
                reference.rename(destination)
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "datam8",
                        "generate",
                        "databricks",
                        "-s",
                        str(root / "ORAYLISDatabricksSample.dm8s"),
                        "--clean-output",
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("quality reference permitted (entityId 9012)", result.stdout + result.stderr)
                self.assertIn("no supported Databricks target table", result.stdout + result.stderr)

    def test_cross_job_reference_requires_preprovisioned_table_without_starting_jobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "solution"
            shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("output", "__pycache__"))
            path = root / "model/020-Core/MasterData/Customer/QualityReferenceProbe.json"
            data = json.loads(path.read_text())
            next(p for p in data["properties"] if p["property"] == "jobs")["value"] = "sales_weekly"
            path.write_text(json.dumps(data))
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "datam8",
                    "generate",
                    "databricks",
                    "-s",
                    str(root / "ORAYLISDatabricksSample.dm8s"),
                    "--clean-output",
                ],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            jobs = yaml.safe_load((root / "output/databricks/jobs/load_sales_daily.yml").read_text())["resources"][
                "jobs"
            ]
            tasks = [t for job in jobs.values() for t in job["tasks"]]
            monitor = next(t for t in tasks if t["task_key"] == "quality_monitor_9011")
            self.assertEqual(monitor["depends_on"], [{"task_key": "core_masterdata_customer_qualitynativeprobe"}])
            self.assertFalse(any("run_job_task" in t for t in tasks))
            code = (
                root / "output/databricks/notebooks/020-Core/quality/MasterData/Customer/QualityNativeProbe.py"
            ).read_text()
            self.assertIn("MasterData_Customer_QualityReferenceProbe", code)
