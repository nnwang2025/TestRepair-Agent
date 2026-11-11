from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from scripts.evaluate_agent import (
    _acceptance_report, _test_counts, agent_source_fingerprint, changed_files, copy_repository, load_manifest, main,
    run_acceptance, run_task, summarize,
)


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="minidevagent-eval-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "calculator.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.heldout = self.root / "private_tests"
        self.heldout.mkdir()
        (self.heldout / "test_acceptance.py").write_text(
            "import unittest\nfrom calculator import add\n"
            "class Acceptance(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        self.manifest = self.root / "tasks.json"
        self.task = {
            "id": "addition", "task_type": "fix", "repo": "repo",
            "question": "Fix addition for positive numbers.",
            "acceptance": {"runner": "unittest", "source": "private_tests", "target": "evaluation_tests"},
        }

    def write_manifest(self, tasks=None):
        self.manifest.write_text(json.dumps({"version": 1, "tasks": tasks or [self.task]}), encoding="utf-8")
        return self.manifest

    def test_default_only_validates_and_does_not_import_runtime(self):
        loaded_before = "src.runtime.harness" in sys.modules
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main([str(self.write_manifest())])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(output.getvalue())["executed"])
        self.assertEqual("src.runtime.harness" in sys.modules, loaded_before)
        self.assertFalse((self.repo / "evaluation_tests").exists())

    def test_agent_fingerprint_uses_python_source_paths_and_bytes_only(self):
        source = self.root / "src"
        source.mkdir()
        module = source / "agent.py"
        module.write_text("VALUE = 1\n", encoding="utf-8")
        baseline = agent_source_fingerprint(self.root)
        (self.root / ".env").write_text("KEY=ignored", encoding="utf-8")
        (source / ".env.py").write_text("KEY=also-ignored", encoding="utf-8")
        (source / "notes.md").write_text("not Python source", encoding="utf-8")
        self.assertEqual(agent_source_fingerprint(self.root), baseline)
        self.assertEqual(baseline["agent_source_file_count"], 1)
        module.write_text("VALUE = 2\n", encoding="utf-8")
        changed = agent_source_fingerprint(self.root)
        self.assertNotEqual(changed["agent_source_sha256"], baseline["agent_source_sha256"])
        module.rename(source / "renamed.py")
        self.assertNotEqual(agent_source_fingerprint(self.root)["agent_source_sha256"], changed["agent_source_sha256"])

    def test_report_captures_agent_source_fingerprint_once_before_tasks(self):
        source = self.root / "src"
        source.mkdir()
        module = source / "agent.py"
        module.write_text("VALUE = 1\n", encoding="utf-8")
        expected = agent_source_fingerprint(self.root)
        output = self.root / "report.json"
        manifest = self.write_manifest([self.task, {**self.task, "id": "addition-two"}])

        def scripted_run(task, **kwargs):
            module.write_text("VALUE = 2\n", encoding="utf-8")
            return {"id": task["id"], "outcome": "passed", "scoring_requested": True, "valid_scored_task": True}

        with patch("scripts.evaluate_agent.ROOT", self.root), patch("scripts.evaluate_agent.run_task", side_effect=scripted_run), \
                patch("scripts.evaluate_agent.agent_source_fingerprint", wraps=agent_source_fingerprint) as fingerprint, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(manifest), "--execute", "--output", str(output)]), 0)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["agent_source_sha256"], expected["agent_source_sha256"])
        self.assertEqual(report["agent_source_file_count"], 1)
        self.assertTrue(report["complete"])
        self.assertEqual(fingerprint.call_count, 1)

    def test_task_selection_is_explicit_and_invalid_ids_fail_before_execution(self):
        second = {**self.task, "id": "addition-two"}
        manifest = self.write_manifest([self.task, second])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([str(manifest), "--task", "addition-two"]), 0)
        self.assertEqual(json.loads(output.getvalue())["task_ids"], ["addition-two"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([str(manifest), "--task", "unknown", "--execute"])

    def test_edits_need_external_acceptance_and_safe_target(self):
        for target in ("../escape", "C:\\escape", "a/../../escape", "/tmp/test", ".git/tests"):
            with self.subTest(target=target):
                self.task["acceptance"]["target"] = target
                with self.assertRaises(ValueError):
                    load_manifest(self.write_manifest())
        self.task["acceptance"]["target"] = "evaluation_tests"
        self.task["acceptance"]["source"] = "repo"
        with self.assertRaisesRegex(ValueError, "outside"):
            load_manifest(self.write_manifest())
        self.task.pop("acceptance")
        with self.assertRaisesRegex(ValueError, "require"):
            load_manifest(self.write_manifest())

    def test_duplicate_ids_and_target_collision_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_manifest(self.write_manifest([self.task, self.task]))
        (self.repo / "evaluation_tests").mkdir()
        with self.assertRaisesRegex(ValueError, "overwrite"):
            load_manifest(self.write_manifest())

    def test_copy_excludes_credentials_environments_and_links(self):
        (self.repo / ".env").write_text("SECRET=do-not-copy", encoding="utf-8")
        (self.repo / ".venv").mkdir()
        (self.repo / ".venv" / "python").write_text("ignored", encoding="utf-8")
        link = self.repo / "linked_tests"
        try:
            link.symlink_to(self.heldout, target_is_directory=True)
        except OSError:
            link = None  # Creating symlinks needs a Windows privilege on some hosts.
        copy_repository(self.repo, self.root / "copy")
        self.assertTrue((self.root / "copy" / "calculator.py").exists())
        self.assertFalse((self.root / "copy" / ".env").exists())
        self.assertFalse((self.root / "copy" / ".venv").exists())
        if link:
            self.assertFalse((self.root / "copy" / "linked_tests").exists())
        with self.assertRaisesRegex(ValueError, "outside"):
            copy_repository(self.repo, self.repo / "nested")

    def test_zero_tests_and_all_skipped_are_not_success(self):
        self.assertEqual(_test_counts("unittest", "Ran 0 tests in 0.000s\nOK"), (0, 0))
        (self.heldout / "test_acceptance.py").write_text("# no tests\n", encoding="utf-8")
        task = load_manifest(self.write_manifest())[0]
        copy_repository(self.repo, self.root / "zero")
        result = run_acceptance(self.root / "zero", task["acceptance"], sys.executable, 10)
        self.assertEqual(result["tests"], 0)
        self.assertFalse(result["passed"])
        (self.heldout / "test_acceptance.py").write_text(
            "import unittest\n@unittest.skip('not applicable')\n"
            "class Acceptance(unittest.TestCase):\n    def test_skip(self): pass\n", encoding="utf-8")
        copy_repository(self.repo, self.root / "skipped")
        result = run_acceptance(self.root / "skipped", task["acceptance"], sys.executable, 10)
        self.assertEqual(result["tests"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertFalse(result["passed"])

    def test_pytest_counts_require_report_and_non_skipped_cases(self):
        self.assertEqual(_test_counts("pytest", "all tests passed"), (0, 0))
        report = self.root / "junit.xml"
        report.write_text('<testsuites><testsuite><testcase name="one"/><testcase name="two"><skipped/></testcase></testsuite></testsuites>', encoding="utf-8")
        self.assertEqual(_test_counts("pytest", "", report), (2, 1))
        report.write_text("not XML", encoding="utf-8")
        self.assertEqual(_test_counts("pytest", "", report), (0, 0))

    def test_pytest_collection_error_is_not_an_executed_behavioral_test(self):
        report = self.root / "collection.xml"
        report.write_text(
            '<testsuites><testsuite tests="1" errors="1"><testcase name="test_import.py">'
            '<error message="collection failure">ModuleNotFoundError</error>'
            '</testcase></testsuite></testsuites>', encoding="utf-8")
        result = _acceptance_report("pytest", report, 2)
        self.assertTrue(result["report_valid"])
        self.assertEqual(result["load_errors"], 1)
        self.assertEqual(result["executed_tests"], 0)
        # A partial report plus an interrupted collection is invalid as well.
        report.write_text('<testsuites><testsuite><testcase name="test_one"/></testsuite></testsuites>', encoding="utf-8")
        self.assertEqual(_acceptance_report("pytest", report, 2)["load_errors"], 1)

    def test_import_error_baseline_cannot_be_counted_as_repaired_behavior(self):
        (self.heldout / "test_acceptance.py").write_text(
            "import unittest\nfrom missing_fixture import VALUE\n"
            "class Acceptance(unittest.TestCase):\n"
            "    def test_fixture(self): self.assertEqual(VALUE, 5)\n", encoding="utf-8")
        task = load_manifest(self.write_manifest())[0]

        class ImportRepairRuntime:
            def create_session(self, project_path, session_id):
                self.repo = Path(project_path)

            def ask(self, session_id, question, engine):
                return {"status": "completed", "pending_patch": {"patch_id": "fixture-repair"}}

            def apply_pending_patch(self, session_id, patch_id):
                (self.repo / "missing_fixture.py").write_text("VALUE = 5\n", encoding="utf-8")
                return {"applied": True}

        result = run_task(task, runtime_factory=ImportRepairRuntime)
        self.assertTrue(result["candidate_acceptance"]["passed"], result)
        self.assertEqual(result["baseline_acceptance"]["load_errors"], 1)
        self.assertEqual(result["baseline_acceptance"]["executed_tests"], 0)
        self.assertFalse(result["valid_scored_task"])
        self.assertEqual(result["outcome"], "invalid_baseline")

    def test_missing_feature_errors_inside_test_methods_are_valid_baselines(self):
        self.task["task_type"] = "feature"
        for expression, replacement, exception in (
            ("calculator.subtract(7, 2)", "def subtract(a, b):\n    return a - b\n", "AttributeError"),
            ("calculator.add(2, 3, offset=0)", "def add(a, b, *, offset=0):\n    return a + b + offset\n", "TypeError"),
        ):
            with self.subTest(exception=exception):
                (self.heldout / "test_acceptance.py").write_text(
                    "import unittest\nimport calculator\nclass Acceptance(unittest.TestCase):\n"
                    f"    def test_feature(self): self.assertEqual({expression}, 5)\n", encoding="utf-8")
                task = load_manifest(self.write_manifest())[0]

                class FeatureRuntime:
                    def create_session(self, project_path, session_id):
                        self.repo = Path(project_path)

                    def ask(self, session_id, question, engine):
                        return {"status": "completed", "pending_patch": {"patch_id": "feature"}}

                    def apply_pending_patch(self, session_id, patch_id):
                        (self.repo / "calculator.py").write_text(replacement, encoding="utf-8")
                        return {"applied": True}

                result = run_task(task, runtime_factory=FeatureRuntime)
                self.assertEqual(result["outcome"], "passed", result)
                self.assertIn(exception, result["baseline_acceptance"]["output"])
                self.assertEqual(result["baseline_acceptance"]["load_errors"], 0)
                self.assertEqual(result["baseline_acceptance"]["executed_tests"], 1)
                self.assertTrue(result["valid_scored_task"])

    def test_unchanged_refactor_and_maintenance_never_earn_a_pass(self):
        (self.heldout / "test_acceptance.py").write_text(
            "import unittest\nfrom calculator import add\nclass Acceptance(unittest.TestCase):\n"
            "    def test_existing_behavior(self): self.assertEqual(add(2, 3), -1)\n", encoding="utf-8")

        class NoopRuntime:
            def create_session(self, project_path, session_id):
                pass

            def ask(self, session_id, question, engine):
                return {"status": "completed", "pending_patch": None}

        for task_type in ("refactor", "maintenance"):
            with self.subTest(task_type=task_type):
                self.task["task_type"] = task_type
                result = run_task(load_manifest(self.write_manifest())[0], runtime_factory=NoopRuntime)
                self.assertTrue(result["valid_scored_task"], result)
                self.assertTrue(result["candidate_acceptance"]["passed"])
                self.assertEqual(result["modified_files"], [])
                self.assertFalse(result["required_changes_present"])
                self.assertEqual(result["outcome"], "failed")

    def test_refactor_can_start_with_failing_structural_acceptance(self):
        self.task["task_type"] = "refactor"
        (self.heldout / "test_acceptance.py").write_text(
            "import unittest\nimport calculator\nclass Acceptance(unittest.TestCase):\n"
            "    def test_behavior(self): self.assertEqual(calculator.add(2, 3), -1)\n"
            "    def test_structure(self): self.assertTrue(callable(getattr(calculator, '_compute', None)))\n",
            encoding="utf-8")

        class RefactorRuntime:
            def create_session(self, project_path, session_id):
                self.repo = Path(project_path)

            def ask(self, session_id, question, engine):
                return {"status": "completed", "pending_patch": {"patch_id": "refactor"}}

            def apply_pending_patch(self, session_id, patch_id):
                (self.repo / "calculator.py").write_text(
                    "def _compute(a, b):\n    return a - b\ndef add(a, b):\n    return _compute(a, b)\n",
                    encoding="utf-8")
                return {"applied": True}

        result = run_task(load_manifest(self.write_manifest())[0], runtime_factory=RefactorRuntime)
        self.assertEqual(result["outcome"], "passed", result)
        self.assertFalse(result["baseline_acceptance"]["passed"])
        self.assertEqual(result["baseline_acceptance"]["load_errors"], 0)
        self.assertEqual(result["baseline_acceptance"]["executed_tests"], 2)

    def test_heldout_tests_injected_only_after_agent_and_source_untouched(self):
        task = load_manifest(self.write_manifest())[0]
        test_case = self

        class FakeRuntime:
            def __init__(self):
                self.settings = SimpleNamespace(agent_python="wrong-environment", model_name="scripted-not-real")

            def create_session(self, project_path, session_id):
                self.repo = Path(project_path)
                test_case.assertFalse(self.repo.is_relative_to(test_case.repo))
                test_case.assertEqual(self.settings.agent_python, sys.executable)

            def ask(self, session_id, question, engine):
                test_case.assertFalse((self.repo / "evaluation_tests").exists())
                test_case.assertFalse((self.repo / "private_tests").exists())
                return {"status": "needs_review", "pending_patch": {"patch_id": "patch-one"}, "agent_trace": []}

            def apply_pending_patch(self, session_id, patch_id):
                test_case.assertEqual(patch_id, "patch-one")
                (self.repo / "calculator.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                return {"applied": True}

        result = run_task(task, runtime_factory=FakeRuntime)
        self.assertEqual(result["outcome"], "passed", result)
        self.assertFalse(result["baseline_acceptance"]["passed"])
        self.assertTrue(result["candidate_acceptance"]["passed"])
        self.assertEqual(result["modified_files"], [{"path": "calculator.py", "change": "modified"}])
        self.assertIn("return a - b", (self.repo / "calculator.py").read_text())
        self.assertFalse((self.repo / "evaluation_tests").exists())
        self.assertEqual(result["configuration"]["model_name"], "scripted-not-real")

    def test_blocked_candidate_is_not_applied(self):
        task = load_manifest(self.write_manifest())[0]

        class BlockedRuntime:
            def create_session(self, project_path, session_id):
                pass

            def ask(self, session_id, question, engine):
                return {"status": "blocked", "pending_patch": {"patch_id": "never-apply"}}

            def apply_pending_patch(self, *args, **kwargs):
                raise AssertionError("blocked patches must not be applied")

        result = run_task(task, runtime_factory=BlockedRuntime)
        self.assertEqual(result["agent_status"], "blocked")
        self.assertEqual(result["outcome"], "failed", result)
        self.assertEqual(result["modified_files"], [])

    def test_diff_change_types_and_summary_no_fabricated_score(self):
        self.assertEqual(changed_files({"old": "1", "same": "a"}, {"new": "2", "same": "a"}), [
            {"path": "new", "change": "added"}, {"path": "old", "change": "deleted"},
        ])
        self.assertIsNone(summarize([{"outcome": "manual_review"}])["success_rate"])
        summary = summarize([
            {"outcome": "passed", "scoring_requested": True, "valid_scored_task": True},
            {"outcome": "error", "scoring_requested": True},
            {"outcome": "invalid_baseline", "scoring_requested": True, "valid_scored_task": False},
        ])
        self.assertEqual(summary["success_rate"], 0.5)
        self.assertEqual(summary["scored_tasks"], 2)

    def test_summary_separates_partial_reported_usage_from_complete_cost(self):
        result = summarize([{"agent_metrics": {"model_calls": 2, "tool_calls": 4,
                             "token_usage": {"total_tokens": 35}, "usage_complete": False}},
                            {"agent_metrics": {"model_calls": 1, "tool_calls": 0, "token_usage": None}}])
        self.assertEqual(result["model_calls"], 3)
        self.assertEqual(result["tool_calls"], 4)
        self.assertEqual(result["reported_token_usage"]["total_tokens"], 35)
        self.assertFalse(result["token_usage_complete"])
        self.assertIsNone(result["cost"])


if __name__ == "__main__":
    unittest.main()
