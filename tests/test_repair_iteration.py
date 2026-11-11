"""Feedback-driven iterative repair on real projects and real test processes.

The tests exercise the same runtime an LLM drives: baseline failure, structured
feedback, diagnosis, candidate edits, real test runs, rollback and a new legal
attempt.  No model is involved, so the sequence is deterministic, but every
file change, checkpoint and subprocess result is real.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.repair_contract import RepairContract
from src.runtime.workspace import Workspace


BUGGY = "def add(a, b):\n    return a - b\n"
WRONG = "def add(a, b):\n    return a * b\n"
FIXED = "def add(a, b):\n    return a + b\n"
CALC_TEST = ("import unittest\nfrom calc import add\nclass CalcTests(unittest.TestCase):\n"
             "    def test_add(self): self.assertEqual(add(2, 3), 5)\n")


class IterationTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-iteration-")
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
            "task_id": "tr-iteration", "project_id": "calc", "baseline_revision": None,
            "target_tests": ("test_calc.CalcTests.test_add",),
            "regression_tests": ("test_calc",), "allowed_edit_paths": ("calc.py",),
            "max_attempts": 3,
        }
        values.update(contract_overrides)
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.enable_testrepair(RepairContract(**values))
        engine.update_plan("Repair addition", ["visible tests pass"],
                           ["run", "diagnose", "edit", "verify"])
        return engine

    def diagnose(self, engine: EngineeringTools, *, file: str = "calc.py",
                 symbol: str = "add") -> None:
        report = engine.get_test_report()
        source = engine.read_file(file)
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=[file], suspected_symbols=[symbol],
            root_cause_hypothesis="The arithmetic implementation is incorrect.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]],
        )

    def finish_completed(self, engine: EngineeringTools, check: dict) -> dict:
        return engine.finish(
            "completed", "Visible contract tests pass",
            [check["evidence_id"]],
            [{"criterion": "visible tests pass", "met": True,
              "evidence_ids": [check["evidence_id"]]}],
        )


class BasicIterationTests(IterationTestBase):
    def test_first_attempt_success_records_passed_feedback(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        check = engine.run_check("unittest", "tests")["check"]  # still the baseline
        self.assertFalse(check["success"])

        engine.write_file("calc.py", FIXED)
        passed = engine.run_check("unittest", "tests")["check"]
        self.assertTrue(passed["success"])
        feedback = engine.get_repair_feedback()
        self.assertEqual(feedback["latest"]["report_status"], "passed")
        self.assertTrue(feedback["latest"]["target_coverage"]["complete"])
        self.assertTrue(feedback["latest"]["regression_coverage"]["complete"])
        self.assertEqual(feedback["latest"]["categories"], ["passed"])
        self.assertFalse(feedback["iteration_required"])
        self.assertIsNone(feedback["continuation_blocked"])
        self.assertEqual(engine.repair_state.last_attempt().status, "passed")

        engine.get_diff()
        accepted = self.finish_completed(engine, passed)
        self.assertTrue(accepted["accepted"])

    def test_failure_then_strategy_rollback_and_second_attempt_success(self):
        root = self.calculator()
        engine = self.tools(root)
        baseline = engine.run_check("unittest", "tests")["check"]
        self.diagnose(engine)
        engine.write_file("calc.py", WRONG)
        failed = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(failed["success"])
        first = engine.get_repair_feedback()["latest"]
        self.assertEqual(first["attempt_status"], "failed")
        self.assertIn("new_failures", first["categories"])

        decision = engine.submit_repair_strategy(
            "rollback_and_retry",
            "The multiplication candidate produced a new failure signature",
            [failed["evidence_id"]], rollback_reason="wrong operator")
        self.assertEqual(decision["decision"]["decision"], "rollback_and_retry")
        rolled = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "wrong operator"})
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["attempt"]["status"], "rolled_back")

        restored = engine.run_check("unittest", "tests")["check"]
        self.assertEqual(restored["revision"], baseline["revision"])
        resolved = engine.get_repair_feedback()["latest"]
        self.assertEqual(resolved["resolved_failure_signatures"],
                         first["failure_signatures"])
        self.assertTrue(resolved["progress"]["progressed"])
        engine.submit_repair_strategy(
            "update_hypothesis",
            "Rollback restored the baseline failure; the first hypothesis was wrong",
            [restored["evidence_id"]], plan_version=engine.plan["version"])

        self.diagnose(engine)
        engine.write_file("calc.py", FIXED)
        final = engine.run_check("unittest", "tests")["check"]
        self.assertTrue(final["success"])
        attempts = engine.repair_state.attempts
        self.assertEqual([item.status for item in attempts], ["rolled_back", "passed"])
        self.assertTrue(attempts[0].failure_signatures)
        self.assertTrue(attempts[0].diff)
        self.assertTrue(final["repair_feedback"]["progress"]["progressed"])
        decisions = engine.get_repair_feedback()["decisions"]
        self.assertEqual([item["decision"] for item in decisions],
                         ["rollback_and_retry", "update_hypothesis"])


class RegressionIterationTests(IterationTestBase):
    def regression_project(self) -> Path:
        return self.project({
            "calc.py": "def add(a, b):\n    return a - b\n\n"
                       "def negate(value):\n    return -value\n",
            "tests/test_target.py": (
                "import unittest\nfrom calc import add\n"
                "class TargetTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
            "tests/test_regression.py": (
                "import unittest\nfrom calc import negate\n"
                "class RegressionTests(unittest.TestCase):\n"
                "    def test_negate(self): self.assertEqual(negate(4), -4)\n"),
        })

    def regression_tools(self, root: Path) -> EngineeringTools:
        return self.tools(
            root, target_tests=("test_target.TargetTests.test_add",),
            regression_tests=("test_regression.RegressionTests.test_negate",),
            allowed_edit_paths=("calc.py",))

    def test_partial_fix_that_breaks_a_regression_is_feedback_not_success(self):
        root = self.regression_project()
        engine = self.regression_tools(root)
        baseline = engine.run_check("unittest", "tests")["check"]
        report = engine.get_test_report()
        source = engine.read_file("calc.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["calc.py"], suspected_symbols=["add"],
            root_cause_hypothesis="Addition uses subtraction.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]])
        engine.write_file(
            "calc.py",
            "def add(a, b):\n    return a + b\n\ndef negate(value):\n    return value\n")
        broken = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(broken["success"])
        latest = broken["repair_feedback"]
        self.assertIn("new_regression", latest["categories"])
        self.assertIn("target_passed_regression_failed", latest["categories"])
        self.assertEqual(latest["target_coverage"]["passed"],
                         ["test_target.TargetTests.test_add"])
        self.assertEqual(latest["regression_coverage"]["failing"],
                         ["test_regression.RegressionTests.test_negate"])
        self.assertNotEqual(baseline["revision"], broken["revision"])
        self.assertEqual(engine.repair_state.last_attempt().status, "failed")

    def test_target_only_pass_cannot_complete_and_full_run_records_regression(self):
        root = self.regression_project()
        engine = self.regression_tools(root)
        engine.run_check("unittest", "tests")
        report = engine.get_test_report()
        source = engine.read_file("calc.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["calc.py"], suspected_symbols=["add"],
            root_cause_hypothesis="Addition uses subtraction.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]])
        engine.write_file(
            "calc.py",
            "def add(a, b):\n    return a + b\n\ndef negate(value):\n    return value\n")
        target_only = engine.run_check("unittest", "tests/test_target.py")["check"]
        self.assertTrue(target_only["success"])
        self.assertEqual(target_only["repair_feedback"]["categories"],
                         ["coverage_incomplete"])
        self.assertFalse(target_only["repair_feedback"]["regression_coverage"]["complete"])

        engine.get_diff()
        with self.assertRaises(ValueError) as denied:
            self.finish_completed(engine, target_only)
        self.assertIn("covering every contracted target and regression selector",
                      str(denied.exception))

        full = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(full["success"])
        self.assertEqual(engine.repair_state.last_attempt().status, "failed")
        self.assertIn("target_passed_regression_failed",
                      full["repair_feedback"]["categories"])


class SyntaxReDiagnosisTests(IterationTestBase):
    def test_syntax_error_then_rollback_rediagnose_and_fix(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        engine.write_file("calc.py", "def add(a, b)\n    return a + b\n")
        broken = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(broken["success"])
        feedback = broken["repair_feedback"]
        self.assertIn("syntax_error", feedback["anomalies"])
        self.assertIn("syntax_or_import_error", feedback["categories"])
        self.assertEqual(engine.repair_state.last_attempt().status, "failed")

        rolled = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "introduced a syntax error"})
        self.assertTrue(rolled["ok"])
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        engine.write_file("calc.py", FIXED)
        final = engine.run_check("unittest", "tests")["check"]
        self.assertTrue(final["success"])
        self.assertEqual([item.status for item in engine.repair_state.attempts],
                         ["rolled_back", "passed"])
        self.assertEqual(engine.repair_state.last_attempt().candidate_revision,
                         engine.workspace.revision())


if __name__ == "__main__":
    unittest.main()
