"""Deterministic termination and budget boundaries for iterative repair."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.repair_contract import RepairContract
from src.runtime.repair_state import RepairGateError
from src.runtime.workspace import Workspace


BUGGY = "def add(a, b):\n    return a - b\n"
WRONG_ONE = "def add(a, b):\n    return a * b\n"
WRONG_TWO = "def add(a, b):\n    return 0\n"
FIXED = "def add(a, b):\n    return a + b\n"
CALC_TEST = ("import unittest\nfrom calc import add\nclass CalcTests(unittest.TestCase):\n"
             "    def test_add(self): self.assertEqual(add(2, 3), 5)\n")


class TerminationTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-termination-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def calculator(self) -> Path:
        return self.project({"calc.py": BUGGY, "tests/test_calc.py": CALC_TEST})

    def tools(self, root: Path, **overrides) -> EngineeringTools:
        values = {
            "task_id": "tr-terminate", "project_id": "calc", "baseline_revision": None,
            "target_tests": ("test_calc.CalcTests.test_add",),
            "regression_tests": ("test_calc",), "allowed_edit_paths": ("calc.py",),
            "max_attempts": 3,
        }
        values.update(overrides)
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.enable_testrepair(RepairContract(**values))
        engine.update_plan("Repair addition", ["visible tests pass"], ["run", "diagnose", "edit"])
        return engine

    def diagnose(self, engine: EngineeringTools) -> None:
        report = engine.get_test_report()
        source = engine.read_file("calc.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["calc.py"], suspected_symbols=["add"],
            root_cause_hypothesis="The arithmetic operation is incorrect.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]])

    def failed_attempt(self, engine: EngineeringTools, patch: str) -> dict:
        engine.write_file("calc.py", patch)
        check = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(check["success"])
        return check


class NoProgressTerminationTests(TerminationTestBase):
    def test_repeated_identical_failures_stop_new_attempts_but_allow_cleanup(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        first = self.failed_attempt(engine, WRONG_ONE)
        self.assertEqual(first["repair_feedback"]["no_progress_streak"], 1)
        engine.rollback_repair_attempt("restore before retry")
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        second = self.failed_attempt(engine, WRONG_ONE)

        feedback = engine.get_repair_feedback()
        self.assertEqual(second["repair_feedback"]["no_progress_streak"], 2)
        self.assertTrue(second["repair_feedback"]["termination"]["required"])
        self.assertEqual(feedback["termination"]["reason"],
                         "repeated_failure_no_progress")
        self.assertTrue(feedback["continuation_blocked"]["required"])

        with self.assertRaises(ValueError) as denied:
            engine.finish("needs_review", "give up", [second["evidence_id"]], [])
        self.assertIn("repeated_failure_no_progress", str(denied.exception))

        # Cleanup rollback remains legal; starting a fresh attempt does not.
        rolled = engine.rollback_repair_attempt("cleanup after no progress")
        self.assertTrue(rolled["rolled_back"])
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        with self.assertRaises(RepairGateError) as blocked:
            engine.write_file("calc.py", FIXED)
        self.assertEqual(blocked.exception.detail["reason"],
                         "repeated_failure_no_progress")
        self.assertEqual(len(engine.repair_state.attempts), 2)


class AttemptBudgetTerminationTests(TerminationTestBase):
    def test_max_attempts_stops_with_a_specific_reason(self):
        root = self.calculator()
        engine = self.tools(root, max_attempts=2)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        first = self.failed_attempt(engine, WRONG_ONE)
        self.assertFalse(first["repair_feedback"]["termination"]["required"])
        engine.rollback_repair_attempt("retry with a different hypothesis")
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        second = self.failed_attempt(engine, WRONG_TWO)

        termination = second["repair_feedback"]["termination"]
        self.assertEqual(termination["reason"], "max_attempts_exhausted")
        self.assertEqual(termination["detail"]["attempts_used"], 2)
        engine.rollback_repair_attempt("cleanup before a forbidden third attempt")
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        with self.assertRaises(RepairGateError) as denied:
            engine.write_file("calc.py", FIXED)
        self.assertEqual(denied.exception.detail["reason"], "max_attempts_exhausted")
        self.assertEqual(len(engine.repair_state.attempts), 2)

    def test_test_run_budget_exhaustion_is_cumulative_and_reported(self):
        root = self.calculator()
        engine = self.tools(root, execution_budget={"max_test_runs": 2, "max_seconds": 300})
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        check = self.failed_attempt(engine, WRONG_ONE)
        self.assertEqual(check["repair_feedback"]["termination"]["reason"],
                         "test_budget_exhausted")
        self.assertEqual(engine.repair_budget()["test_runs_used"], 2)

        denied_run = engine.execute("run_check", {"kind": "unittest", "target": "tests"})
        self.assertFalse(denied_run["ok"])
        self.assertEqual(denied_run["repair_gate"]["reason"], "execution_budget_exhausted")
        with self.assertRaises(ValueError) as denied_finish:
            engine.finish("completed", "cannot verify", [check["evidence_id"]], [])
        self.assertIn("test_budget_exhausted", str(denied_finish.exception))

    def test_test_execution_time_budget_is_reported(self):
        root = self.project({
            "calc.py": FIXED,
            "tests/test_slow.py": ("import time\nimport unittest\n"
                                   "class SlowTests(unittest.TestCase):\n"
                                   "    def test_slow(self):\n        time.sleep(5)\n"),
        })
        engine = self.tools(root, target_tests=("test_slow.SlowTests.test_slow",),
                            regression_tests=("test_slow",),
                            execution_budget={"max_test_runs": 6, "max_seconds": 1})
        check = engine.run_check("unittest", "tests", timeout_seconds=2)["check"]
        self.assertTrue(check["timed_out"])
        termination = check["repair_feedback"]["termination"]
        self.assertEqual(termination["reason"], "time_budget_exhausted")
        self.assertGreaterEqual(termination["detail"]["test_seconds_used"], 1)


class RollbackFailureTests(TerminationTestBase):
    def test_external_change_makes_rollback_refuse_without_overwriting(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        failed = self.failed_attempt(engine, WRONG_ONE)
        external = "def add(a, b):\n    return 42  # external writer\n"
        (engine.workspace.root / "calc.py").write_text(external, encoding="utf-8")

        result = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "attempt was wrong"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["repair_gate"]["reason"], "rollback_conflict")
        self.assertEqual((engine.workspace.root / "calc.py").read_text(encoding="utf-8"),
                         external)
        attempt = engine.repair_state.last_attempt()
        self.assertEqual(attempt.status, "failed")
        self.assertIn("external_change_before_rollback", attempt.failure_reason)

        denied = engine.execute("write_file", {"path": "calc.py", "content": FIXED})
        self.assertFalse(denied["ok"])
        self.assertEqual((engine.workspace.root / "calc.py").read_text(encoding="utf-8"),
                         external)
        self.assertEqual(len(engine.repair_state.attempts), 1)

    def test_failed_latest_test_blocks_completed_and_needs_review(self):
        root = self.calculator()
        engine = self.tools(root)
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        failed = self.failed_attempt(engine, WRONG_ONE)
        for status in ("completed", "needs_review"):
            with self.assertRaises(ValueError) as denied:
                engine.finish(status, "not actually repaired", [failed["evidence_id"]], [])
            self.assertIn("latest real test run failed", str(denied.exception))


if __name__ == "__main__":
    unittest.main()
