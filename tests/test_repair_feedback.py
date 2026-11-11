"""Structured repair feedback generated from real test subprocesses.

Every test here creates a real candidate, executes real unittest/pytest
subprocesses, and asserts runtime-owned facts.  No model is involved.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.repair_contract import RepairContract
from src.runtime.repair_feedback import RepairFeedbackController, RepairFeedbackError
from src.runtime.workspace import Workspace


BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
CALC_TEST = ("import unittest\nfrom calc import add\nclass CalcTests(unittest.TestCase):\n"
             "    def test_add(self): self.assertEqual(add(2, 3), 5)\n")


class FeedbackTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-feedback-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def calculator(self) -> Path:
        return self.project({"calc.py": BUGGY, "tests/test_calc.py": CALC_TEST})

    def tools(self, root: Path, **contract_overrides) -> EngineeringTools:
        values = {
            "task_id": "tr-feedback", "project_id": "calc", "baseline_revision": None,
            "target_tests": ("test_calc.CalcTests.test_add",),
            "regression_tests": ("test_calc",), "allowed_edit_paths": ("calc.py",),
            "max_attempts": 3,
        }
        values.update(contract_overrides)
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.enable_testrepair(RepairContract(**values))
        engine.update_plan("Repair addition", ["visible tests pass"], ["run", "diagnose", "edit"])
        return engine

    def diagnose(self, engine: EngineeringTools, suspected=None) -> None:
        report = engine.get_test_report()
        source = engine.read_file(suspected or "calc.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=[suspected or "calc.py"], suspected_symbols=["add"],
            root_cause_hypothesis="The arithmetic operation is incorrect.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]],
        )


class FeedbackContentTests(FeedbackTestBase):
    def test_feedback_uses_real_report_signatures_coverage_and_budget(self):
        root = self.calculator()
        engine = self.tools(root)
        check = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(check["success"])

        feedback = engine.get_repair_feedback()
        latest = feedback["latest"]
        self.assertEqual(latest["test_run_id"], check["evidence_id"])
        self.assertEqual(latest["failure_test_ids"], ["test_calc.CalcTests.test_add"])
        self.assertEqual(latest["failure_signatures"],
                         [check["test_report"]["failures"][0]["failure_signature"]])
        self.assertEqual(latest["target_coverage"]["failing"],
                         ["test_calc.CalcTests.test_add"])
        self.assertEqual(latest["regression_coverage"]["failing"], ["test_calc"])
        self.assertFalse(latest["target_coverage"]["complete"])
        self.assertEqual(latest["budget"]["attempts_used"], 0)
        self.assertEqual(latest["budget"]["max_attempts"], 3)
        self.assertEqual(latest["budget"]["test_runs_used"], 1)
        self.assertEqual(latest["no_progress_streak"], 0)
        self.assertFalse(latest["progress"]["progressed"])
        self.assertIsNone(latest["termination"]["reason"])

    def test_a_real_edit_with_identical_failures_is_not_progress(self):
        root = self.calculator()
        engine = self.tools(root)
        baseline = engine.run_check("unittest", "tests")["check"]
        self.diagnose(engine)
        engine.write_file("calc.py", BUGGY + "\n# formatting-only change\n")
        after = engine.run_check("unittest", "tests")["check"]
        self.assertEqual(after["revision"], engine.workspace.revision())
        self.assertNotEqual(after["revision"], baseline["revision"])

        latest = engine.get_repair_feedback()["latest"]
        self.assertTrue(latest["progress"]["revision_changed"])
        self.assertFalse(latest["progress"]["progressed"])
        self.assertEqual(latest["persistent_failure_signatures"],
                         [baseline["test_report"]["failures"][0]["failure_signature"]])
        self.assertEqual(latest["no_progress_streak"], 1)
        self.assertEqual(latest["attempt_status"], "failed")
        self.assertIn("unresolved_failures", latest["categories"])

    def test_resolved_and_persistent_failures_are_distinguished(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n\n"
                       "def mul(a, b):\n    return a + b\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add, mul\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                "    def test_mul(self): self.assertEqual(mul(2, 3), 6)\n"),
        })
        engine = self.tools(root, target_tests=(
            "test_calc.CalcTests.test_add", "test_calc.CalcTests.test_mul"))
        baseline = engine.run_check("unittest", "tests")["check"]
        self.assertEqual(len(baseline["test_report"]["failures"]), 2)
        report = engine.get_test_report()
        source = engine.read_file("calc.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["calc.py"], suspected_symbols=["add", "mul"],
            root_cause_hypothesis="Both arithmetic helpers use the wrong operator.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]],
        )
        add_failure = next(item for item in baseline["test_report"]["failures"]
                           if "test_add" in item["test_id"])
        mul_failure = next(item for item in baseline["test_report"]["failures"]
                           if "test_mul" in item["test_id"])
        engine.write_file("calc.py", "def add(a, b):\n    return a + b\n\n"
                                     "def mul(a, b):\n    return a + b\n")
        engine.run_check("unittest", "tests")

        latest = engine.get_repair_feedback()["latest"]
        self.assertEqual(latest["resolved_failure_signatures"],
                         [add_failure["failure_signature"]])
        self.assertEqual(latest["persistent_failure_signatures"],
                         [mul_failure["failure_signature"]])
        self.assertTrue(latest["progress"]["progressed"])
        self.assertEqual(latest["target_coverage"]["passed_count"], 1)
        self.assertEqual(latest["target_coverage"]["failing"],
                         ["test_calc.CalcTests.test_mul"])
        self.assertIn("partial_target_progress", latest["categories"])


class CoverageConsistencyTests(FeedbackTestBase):
    def test_passed_report_with_missing_selector_still_requires_iteration(self):
        contract = RepairContract(
            task_id="tr-feedback", project_id="calc", baseline_revision=None,
            target_tests=("test_calc.CalcTests.test_add",
                          "test_calc.CalcTests.test_not_collected"),
            regression_tests=("test_calc",), allowed_edit_paths=("calc.py",))
        controller = RepairFeedbackController(contract)
        controller.observe_test_result(
            attempt=None,
            check={
                "revision": "a" * 64,
                "test_report": {
                    "status": "passed",
                    "output_digest": "digest",
                    "tests": [{
                        "test_id": "tests/test_calc.py::CalcTests::test_add",
                        "outcome": "passed",
                    }],
                },
            },
            checkpoint=None, diff=None,
            budget={"attempts_used": 0, "max_attempts": 3,
                    "test_runs_used": 1, "max_test_runs": 6,
                    "test_seconds_used": 1, "max_test_seconds": 300})
        summary = controller.summary()
        latest = summary["latest"]
        self.assertEqual(latest["report_status"], "passed")
        self.assertIn("coverage_incomplete", latest["categories"])
        self.assertFalse(latest["target_coverage"]["complete"])
        self.assertEqual(latest["target_coverage"]["missing"],
                         ["test_calc.CalcTests.test_not_collected"])
        self.assertTrue(summary["iteration_required"])
        self.assertIsNone(summary["continuation_blocked"])
        self.assertIsNone(summary["write_blocked"])


class ExecutionAnomalyTests(FeedbackTestBase):
    def test_syntax_error_from_a_real_edit_is_classified(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        engine.write_file("calc.py", "def add(a, b)\n    return a + b\n")
        check = engine.run_check("unittest", "tests")["check"]
        latest = check["repair_feedback"]
        self.assertFalse(check["success"])
        self.assertIn("syntax_error", latest["anomalies"])
        self.assertIn("syntax_or_import_error", latest["categories"])
        self.assertEqual(latest["attempt_status"], "failed")

    def test_collection_failure_is_classified(self):
        root = self.project({
            "calc.py": FIXED,
            "tests/test_broken.py": "import missing_dependency_xyz\n\n"
                                    "def test_nothing():\n    assert True\n",
        })
        engine = self.tools(root, target_tests=("test_broken",),
                            regression_tests=("tests",))
        check = engine.run_check("pytest", "tests")["check"]
        self.assertTrue(check["test_report"]["collection_error"])
        latest = check["repair_feedback"]
        self.assertIn("collection_failure", latest["anomalies"])
        self.assertIn("collection_or_tool_failure", latest["categories"])
        self.assertFalse(latest["target_coverage"]["complete"])

    def test_timeout_is_classified(self):
        root = self.project({
            "calc.py": FIXED,
            "tests/test_slow.py": ("import time\nimport unittest\n"
                                   "class SlowTests(unittest.TestCase):\n"
                                   "    def test_slow(self):\n        time.sleep(5)\n"),
        })
        engine = self.tools(root, target_tests=("test_slow.SlowTests.test_slow",),
                            regression_tests=("test_slow",))
        check = engine.run_check("unittest", "tests", timeout_seconds=1)["check"]
        self.assertTrue(check["timed_out"])
        latest = check["repair_feedback"]
        self.assertIn("timeout", latest["anomalies"])
        self.assertIn("execution_timeout", latest["categories"])


class StrategyValidationTests(FeedbackTestBase):
    def test_strategy_requires_feedback_and_known_evidence(self):
        root = self.calculator()
        engine = self.tools(root)
        with self.assertRaises(RepairFeedbackError) as missing:
            engine.submit_repair_strategy("explore", "inspect the module", [])
        self.assertEqual(missing.exception.detail["reason"], "feedback_missing")

        check = engine.run_check("unittest", "tests")["check"]
        with self.assertRaises(RepairFeedbackError) as unknown:
            engine.submit_repair_strategy("explore", "inspect the module", ["e999"])
        self.assertEqual(unknown.exception.detail["reason"], "unknown_strategy_evidence")

        accepted = engine.submit_repair_strategy(
            "explore", "Read the arithmetic implementation cited by the failure",
            [check["evidence_id"]])
        self.assertEqual(accepted["decision"]["status"], "accepted")
        self.assertEqual(accepted["decision"]["failure_categories"],
                         ["unresolved_failures"])
        with self.assertRaises(RepairFeedbackError) as duplicate:
            engine.submit_repair_strategy(
                "explore", "Read the arithmetic implementation cited by the failure",
                [check["evidence_id"]])
        self.assertEqual(duplicate.exception.detail["reason"], "duplicate_repair_strategy")

    def test_strategy_rejects_illegal_attempt_transitions(self):
        root = self.calculator()
        engine = self.tools(root)
        check = engine.run_check("unittest", "tests")["check"]
        with self.assertRaises(RepairFeedbackError) as no_attempt:
            engine.submit_repair_strategy(
                "rollback_and_retry", "Rollback and try another approach",
                [check["evidence_id"]])
        self.assertEqual(no_attempt.exception.detail["reason"], "no_active_attempt")

        self.diagnose(engine)
        engine.write_file("calc.py", "def add(a, b):\n    return a * b\n")
        failed = engine.run_check("unittest", "tests")["check"]
        with self.assertRaises(RepairFeedbackError) as not_writable:
            engine.submit_repair_strategy(
                "revise_patch", "Adjust the failed candidate in place",
                [failed["evidence_id"]], plan_version=1)
        self.assertEqual(not_writable.exception.detail["reason"], "attempt_not_writable")

        accepted = engine.submit_repair_strategy(
            "rollback_and_retry", "The multiplication patch did not fix addition",
            [failed["evidence_id"]], rollback_reason="wrong operator")
        self.assertEqual(accepted["decision"]["decision"], "rollback_and_retry")

    def test_terminate_strategy_stops_further_replanning(self):
        root = self.calculator()
        engine = self.tools(root)
        check = engine.run_check("unittest", "tests")["check"]
        terminated = engine.submit_repair_strategy(
            "terminate", "No further safe repair is available",
            [check["evidence_id"]])
        self.assertEqual(terminated["decision"]["decision"], "terminate")
        self.assertEqual(engine.get_repair_feedback()["termination"]["reason"],
                         "agent_terminated")
        with self.assertRaises(RepairFeedbackError) as denied:
            engine.submit_repair_strategy(
                "update_plan", "Keep trying", [check["evidence_id"]], plan_version=1)
        self.assertEqual(denied.exception.detail["reason"], "agent_terminated")


if __name__ == "__main__":
    unittest.main()
