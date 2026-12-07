"""Generate real quality notebooks and check their reviewable execution contracts."""

import ast
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "utils"))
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
            (9014, "QualityDisabledProbe", "disabled"),
            (9010, "QualityNoDmlProbe", "no_dml"),
            (9019, "QualityGroupedProbe", "grouped"),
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
            elif mode == "grouped":
                checks[3]["input"]["query"] = (
                    "WITH permitted AS (SELECT 1 AS Id UNION ALL SELECT 2) "
                    "SELECT t.Id AS customer_id, t.Email AS contact_email, p.Id AS permitted_id "
                    "FROM {target} t LEFT JOIN permitted p ON t.Id = p.Id"
                )
                checks.append({
                    **checks[3],
                    "id": "native_completeness",
                    "description": "Check the *joined* value.\nSee <permitted>.",
                    "severity": "info",
                    "definition": {"type": "native", "format": "json", "value": {
                        "check": {"function": "is_not_null", "arguments": {"column": "permitted_id"}},
                    }},
                    "input": {**checks[3]["input"], "onEmpty": "evaluate"},
                })
            elif mode == "enforcement":
                entity["quality"]["checks"] = checks[:3]
            elif mode == "none":
                entity["quality"]["checks"] = []
            elif mode == "disabled":
                for check in checks:
                    check["enabled"] = False
            elif mode == "no_dml":
                entity["transformations"] = []
            path = cls.root / "model/020-Core/MasterData/Customer"
            (path / f"{name}.json").write_text(json.dumps(entity))
            (path / name).mkdir(exist_ok=True)
            shutil.copy2(ROOT / "tests/fixtures/quality/QualityProbe.py", path / "QualityProbe.py")
        native = json.loads((ROOT / "tests/fixtures/quality/QualityNativeProbe.json").read_text())
        (path / "QualityNativeProbe.json").write_text(json.dumps(native))
        functions = json.loads((ROOT / "tests/fixtures/quality/QualityFunctionProbe.json").read_text())
        (path / "QualityFunctionProbe.json").write_text(json.dumps(functions))
        actions = ROOT / "tests/fixtures/quality/QualityActionProbe.json"
        shutil.copy2(actions, path / actions.name)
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
            rule_variables = {"quality_record_rules"} if phase == "dml" else {"row_rules", "sql_rules"}
            checks = [
                ast.literal_eval(node.value)
                for node in ast.walk(tree)
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(t, ast.Name) and t.id in rule_variables
                    for t in node.targets
                )
            ]
            expected = [
                native_check(r)
                for r in fixture["quality"]["checks"]
                if r["execution"] == ("enforcement" if phase == "dml" else "monitoring")
            ]
            flattened = [r for group in checks for r in group]
            self.assertCountEqual([native_check(rule) for rule in flattened], expected)
            self.assertIn("quality_engine.apply_checks_by_metadata", code)
            self.assertIn("validate_row_preserving_checks", code)
            if phase == "quality":
                self.assertIn("evaluate_monitoring(query_df, query_rules)", code)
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
        self.assertIn("## Quality audit tables", code)
        self.assertIn("stores each check's status, counts and measurements", code)
        self.assertIn("stores rows routed to quarantine", code)
        self.assertNotIn("id_required", code)
        self.assertNotIn("email_completeness", code)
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
        self.assertIn("## Enforcement rules", code)
        self.assertIn("`id_required` (SQL, Error). On violation: `quarantine`.", code)
        self.assertIn("`email_present` (SQL, Warning). On violation: `keep`.", code)
        self.assertEqual(code.count("Id IS NOT NULL"), 1)
        self.assertNotIn("email_completeness", code)
        self.assertIn('quality_row_action <= quality_runtime.ACTION_PRIORITY["keep"]', code)
        self.assertIn("failure_rate_pct > max_failure_rate_pct", code)
        self.assertIn("SKIPPED_EMPTY_QUALITY_OUTPUT", code)
        self.assertLess(
            code.index("raise quality_runtime.QualityViolationFailed"), code.index("quality_runtime.write_quarantine(")
        )
        self.assertLess(code.index("quality_runtime.write_quarantine("), code.index("final_write_df.write"))
        self.assertIn("if quality_target_written:", code)
        self.assertLess(code.index("final_write_df.write"), code.rindex("quality_runtime.write_metrics("))
        self.assertLess(
            code.rindex("quality_runtime.write_metrics("), code.rindex("raise quality_runtime.QualityThresholdExceeded")
        )
        for removed in ["enforce(", "finish_enforcement(", "monitor(", "ensure_tables("]:
            self.assertNotIn("quality_runtime." + removed, code)

    def test_gate_error_distinguishes_completed_and_skipped_target_write(self):
        import QualityFramework as quality

        tree = ast.parse(self.notebook("dml"))
        gate = next(
            node for node in tree.body
            if isinstance(node, ast.Try) and any(
                isinstance(child, ast.Attribute) and child.attr == "QualityThresholdExceeded"
                for child in ast.walk(node)
            )
        )
        code = compile(ast.Module(body=[gate], type_ignores=[]), "generated_quality_gate", "exec")
        for written, message in (
            (True, "Target write completed."),
            (False, "No rows remained after enforcement. The target was not written."),
        ):
            with self.subTest(target_written=written):
                signals = []
                audits = []
                namespace = {
                    "quality_runtime": SimpleNamespace(
                        write_metrics=lambda metrics, ctx: audits.append(metrics),
                        QualityThresholdExceeded=quality.QualityThresholdExceeded,
                    ),
                    "enforcement_metrics": ["one metric"],
                    "quality_context": {"attemptId": "7"},
                    "quality_rules": {"maxFailureRatePct": 25},
                    "quality_error_rows": 1,
                    "quality_total_rows": 1,
                    "quality_target_written": written,
                    "quality_checked_df": None,
                    "dbutils": SimpleNamespace(jobs=SimpleNamespace(
                        taskValues=SimpleNamespace(set=lambda **signal: signals.append(signal)),
                    )),
                }
                with self.assertRaises(quality.QualityThresholdExceeded) as error:
                    exec(code, namespace)
                self.assertEqual(str(error.exception), f"Quality error rate 100.00% exceeds 25%. {message}")
                self.assertEqual(audits, [["one metric"]])
                self.assertEqual(signals, [{"key": "quality_gate_after_write", "value": {"attempt": "7"}}] if written else [])

    def test_monitoring_contains_sql_dqx_statuses_and_no_framework_target_write(self):
        code = self.notebook("quality")
        for part in [
            "SELECT Email AS contact_email",
            "TIMESTAMPDIFF(MICROSECOND, MAX(Updated), CURRENT_TIMESTAMP)",
            "FROM {target}",
            "evaluate_monitoring(query_df, query_rules)",
            'orderBy("check_id")',
            "display(monitoring_metric_df.select",
        ]:
            self.assertIn(part, code)
        for part in ["quality_runtime.monitor(", ".saveAsTable(", "QualityThresholdExceeded", "write_quarantine("]:
            self.assertNotIn(part, code)

    def test_only_configured_groups_are_rendered(self):
        self.assertIn("spark.table(quality_target), row_rules", self.notebook("quality", "QualityMonitorProbe"))
        self.assertIn("monitoring_sql =", self.notebook("quality", "QualityMonitorProbe"))
        self.assertNotIn("monitoring_sql =", self.notebook("quality", "QualityRowsProbe"))
        self.assertNotIn("spark.table(quality_target)", self.notebook("quality", "QualitySummaryProbe"))
        for name in ["QualityEnforceProbe", "QualityNoneProbe", "QualityDisabledProbe"]:
            self.assertFalse((self.output / f"notebooks/020-Core/quality/MasterData/Customer/{name}.py").exists())
        self.assertNotIn("quality_runtime", self.notebook("dml", "QualityNoneProbe"))
        self.assertNotIn("quality_runtime", self.notebook("dml", "QualityDisabledProbe"))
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

    def test_gate_monitoring_is_attempt_guarded_and_depends_on_its_load(self):
        from QualityFramework import native_check

        code = self.notebook("quality")
        self.assertLess(code.index("quality_upstream_result"), code.index("DQEngineCore"))
        self.assertIn('quality_gate_signal.get("attempt")', code)
        self.assertIn('quality_context["attemptId"]', self.notebook("dml"))
        native_code = self.notebook("dml", "QualityNativeProbe")
        assignment = next(
            n
            for n in ast.walk(ast.parse(native_code))
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "quality_record_rules" for t in n.targets)
        )
        native = [native_check(rule) for rule in ast.literal_eval(assignment.value)]
        fixture = json.loads((ROOT / "tests/fixtures/quality/QualityNativeProbe.json").read_text())
        self.assertEqual(
            [r["check"]["arguments"]["expression"] for r in native],
            [r["definition"]["expression"] for r in fixture["quality"]["checks"] if r["execution"] == "enforcement"],
        )
        self.assertTrue(all("user_metadata" not in check for check in native))
        jobs = yaml.safe_load((self.output / "jobs/load_sales_daily.yml").read_text())["resources"]["jobs"]
        tasks = [t for job in jobs.values() for t in job["tasks"]]
        monitor = next(t for t in tasks if t["task_key"] == "quality_monitor_9011")
        self.assertEqual(monitor["run_if"], "ALL_DONE")
        self.assertIn("{{tasks.", monitor["notebook_task"]["base_parameters"]["quality_upstream_result"])
        self.assertEqual(monitor["libraries"], [{"pypi": {"package": "databricks-labs-dqx==0.17.2"}}])
        self.assertEqual(monitor["depends_on"], [{"task_key": "core_masterdata_customer_qualitynativeprobe"}])
        self.assertNotIn("quality_reference_results", monitor["notebook_task"]["base_parameters"])
        self.assertFalse(any(t["task_key"] == "quality_monitor_9014" for t in tasks))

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
                        entity["quality"]["checks"] = [c for c in entity["quality"]["checks"] if "input" not in c]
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
            data["quality"]["checks"][0]["definition"]["expression"] = expression
            data["quality"]["checks"][-1]["input"]["query"] = "invalid SELECT FROM {target} -- keep this"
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

    def test_custom_sql_checks_share_join_result_and_count_checked_rows(self):
        import QualityFramework as quality

        code = self.notebook("quality", "QualityGroupedProbe")
        cells = code.split("# COMMAND ----------")
        evaluator = next(cell for cell in cells if "def evaluate_monitoring(" in cell)
        query_cells = [cell for cell in cells if "monitoring_sql =" in cell]
        self.assertEqual(len(query_cells), 3)
        self.assertIn("## Custom SQL input for email_completeness", code)
        self.assertIn(r"Check the \*joined\* value. See &lt;permitted&gt;.", code)
        self.assertIn("When the query returns no rows: Report `NO_DATA`.", code)
        self.assertEqual(code.count("LEFT JOIN permitted"), 1)
        self.assertEqual(code.count("apply_checks_by_metadata("), 1)
        self.assertNotIn("validate_aggregate_result", code)
        model = self.root / "model/020-Core/MasterData/Customer/QualityGroupedProbe.json"
        rules = {rule["id"]: rule for rule in json.loads(model.read_text())["quality"]["checks"]}

        for data in ([(1, "a@example.test"), (2, None), (3, "c@example.test")], []):
            with self.subTest(data=data), closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                db.execute("CREATE TABLE fixture_target (Id INTEGER, Email TEXT)")
                db.executemany("INSERT INTO fixture_target VALUES (?, ?)", data)
                spark = MagicMock()
                frames = []

                def sql(query, args):
                    self.assertIn("FROM IDENTIFIER(:dm8_target)", query)
                    self.assertEqual(args, {"dm8_target": "fixture_target"})
                    cursor = db.execute(query.replace("IDENTIFIER(:dm8_target)", args["dm8_target"]))
                    frame = MagicMock()
                    frame.rows = cursor.fetchall()
                    frame.schema = [SimpleNamespace(name=c[0]) for c in cursor.description]
                    frame.isEmpty.return_value = not frame.rows
                    frames.append(frame)
                    return frame

                def apply_checks(frame, checks):
                    self.assertIs(frame, frames[-1])
                    counts = {"total_rows": len(frame.rows), "skipped_rows": 0}
                    for i, check in enumerate(checks):
                        definition = check["check"]
                        if definition["function"] == "is_not_null":
                            failed = sum(row[definition["arguments"]["column"]] is None for row in frame.rows)
                        else:
                            expression = definition["arguments"]["expression"]
                            if expression == "customer_count >= 1":
                                failed = sum(row["customer_count"] < 1 for row in frame.rows)
                            else:
                                self.assertEqual(expression, "contact_email IS NOT NULL")
                                failed = sum(row["contact_email"] is None for row in frame.rows)
                        counts[f"failed_{i}"] = failed
                    checked = MagicMock()
                    checked.agg.return_value.first.return_value.asDict.return_value = counts
                    return checked

                spark.sql.side_effect = sql
                engine = SimpleNamespace(apply_checks_by_metadata=MagicMock(side_effect=apply_checks))
                functions = MagicMock()
                functions.size.return_value = 0
                namespace = {
                    "F": functions,
                    "spark": spark,
                    "quality_query_args": {"dm8_target": "fixture_target"},
                    "quality_context": quality.context(spark, "test_target", {"entityId": 9019, "ruleSetHash": "test"}),
                    "quality_engine": engine,
                    "quality_runtime": quality,
                }
                with patch.object(quality, "validate_row_preserving_checks"):
                    exec(compile(evaluator, "monitoring_evaluator", "exec"), namespace)
                    exec(compile(query_cells[0], "monitoring_join", "exec"), namespace)
                    names = [check["name"] for check in engine.apply_checks_by_metadata.call_args.args[1]]
                    self.assertEqual(names, ["email_completeness", "native_completeness"] if data else ["native_completeness"])
                    exec(compile(query_cells[2], "monitoring_count", "exec"), namespace)
                self.assertEqual(spark.sql.call_count, 2)
                frames[0].persist.assert_called_once()
                frames[0].unpersist.assert_called_once()
                for frame in frames:
                    frame.collect.assert_not_called()
                metrics = {m["check_id"]: m for m in namespace["monitoring_metrics"]}
                for key in ["email_completeness", "native_completeness"]:
                    self.assertEqual(metrics[key]["checked_rows"], len(data))
                    self.assertEqual(metrics[key]["failed_rows"], 1 if data else 0)
                    self.assertEqual(metrics[key]["measured_value"], 1 / 3 if data else None)
                    self.assertEqual(metrics[key]["status"], "FAILED" if data else "NO_DATA")
                    self.assertEqual(json.loads(metrics[key]["parameters"]), rules[key])
                self.assertEqual(metrics["row_count"]["checked_rows"], 1)
                self.assertEqual(metrics["row_count"]["failed_rows"], 0 if data else 1)
                self.assertEqual(metrics["row_count"]["status"], "PASSED" if data else "FAILED")
