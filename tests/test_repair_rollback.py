"""Real checkpoint rollback through EngineeringTools.

Every test creates a real isolated candidate, runs real unittest subprocesses,
and restores real checkpoint bytes.  No model is involved.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.repair_contract import RepairContract
from src.runtime.workspace import Workspace


BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a * b\n"
TEST = ("import unittest\nfrom calculator import add\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n")


class RollbackTestBase(unittest.TestCase):
    def project(self, files):
        temporary = tempfile.TemporaryDirectory(prefix="mda-rollback-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def tools(self, root, *, allowed=("calculator.py",), **contract_overrides):
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        values = {
            "task_id": "tr-calc", "project_id": "calculator",
            "baseline_revision": None,
            "target_tests": ("test_calc.CalcTests.test_add",),
            "regression_tests": ("test_calc",),
            "allowed_edit_paths": allowed, "max_attempts": 3,
        }
        values.update(contract_overrides)
        engine.enable_testrepair(RepairContract(**values))
        engine.update_plan("Fix addition", ["tests pass"], ["run", "diagnose", "edit"])
        return engine

    def diagnose(self, engine, *, file="calculator.py", symbol="add"):
        check = engine.run_check("unittest", "tests")["check"]
        self.assertNotEqual(check["test_report"]["status"], "passed")
        report = engine.get_test_report()
        read = engine.read_file(file)
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=[file], suspected_symbols=[symbol],
            root_cause_hypothesis="The arithmetic operation is wrong.",
            evidence_ids=[report["report_evidence_id"], read["evidence_id"]],
        )

    def calculator(self):
        return self.project({"calculator.py": BUGGY, "tests/test_calc.py": TEST})


class RepairRollbackTests(RollbackTestBase):
    def test_failed_attempt_rolls_back_candidate_and_preserves_failure_evidence(self):
        root = self.calculator()
        original = (root / "calculator.py").read_text(encoding="utf-8")
        engine = self.tools(root)
        self.diagnose(engine)

        engine.write_file("calculator.py", BAD)
        failed_check = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(failed_check["success"])
        attempt = engine.repair_state.active_attempt()
        self.assertEqual(attempt.status, "failed")
        self.assertTrue(attempt.failure_signatures)
        self.assertTrue(attempt.test_run_ids)
        self.assertTrue(attempt.patch_digest)
        self.assertIn("return a * b", attempt.diff)
        checkpoint_revision = attempt.checkpoint_revision

        rolled = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "wrong arithmetic fix"})
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["attempt"]["status"], "rolled_back")
        self.assertEqual(rolled["checkpoint"]["revision"], checkpoint_revision)
        self.assertEqual((engine.root / "calculator.py").read_text(encoding="utf-8"),
                         BUGGY)
        self.assertEqual((root / "calculator.py").read_text(encoding="utf-8"), original)
        self.assertEqual(engine.workspace.revision(), checkpoint_revision)

        saved = engine.get_repair_attempt()["last"]
        self.assertEqual(saved["status"], "rolled_back")
        self.assertEqual(saved["failure_reason"], "wrong arithmetic fix")
        self.assertEqual(saved["test_run_ids"], attempt.test_run_ids)
        self.assertEqual(saved["failure_signatures"], attempt.failure_signatures)
        self.assertIn("return a * b", saved["diff"])
        self.assertTrue(saved["patch_digest"])
        self.assertIsNone(engine.repair_state.active_attempt())
        self.assertIsNone(engine.repair_state.active_diagnosis())
        self.assertEqual(engine.repair_state.diagnoses[0].status, "invalidated")
        self.assertEqual(engine.repair_epoch, 1)
        self.assertIsNone(engine._latest_current_test_check())

    def test_rollback_restores_added_and_deleted_files(self):
        root = self.project({
            "pkg/keep.py": "def add(a, b):\n    return a - b\n",
            "pkg/remove.py": "REMOVE_ME = True\n",
            "tests/test_pkg.py": (
                "import unittest\nfrom pkg.keep import add\nfrom pkg.remove import REMOVE_ME\n"
                "class PkgTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                "    def test_marker(self): self.assertTrue(REMOVE_ME)\n"
            ),
        })
        engine = self.tools(root, allowed=("pkg",), target_tests=("test_pkg.PkgTests.test_add",),
                            regression_tests=("test_pkg",))
        self.diagnose(engine, file="pkg/keep.py")

        engine.write_file("pkg/keep.py", FIXED)
        engine.write_file("pkg/extra.py", "EXTRA = True\n")
        engine.delete_file("pkg/remove.py")
        check = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(check["success"])
        self.assertEqual(engine.repair_state.active_attempt().status, "failed")

        rolled = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "test the restore path"})
        self.assertTrue(rolled["ok"])
        self.assertIn("pkg/extra.py", rolled["checkpoint"]["removed_files"])
        self.assertIn("pkg/remove.py", rolled["checkpoint"]["restored_files"])
        self.assertTrue((engine.root / "pkg/remove.py").is_file())
        self.assertFalse((engine.root / "pkg/extra.py").exists())
        self.assertEqual((engine.root / "pkg/keep.py").read_text(encoding="utf-8"),
                         "def add(a, b):\n    return a - b\n")

    def test_external_change_blocks_rollback_and_reports_actual_revision(self):
        root = self.calculator()
        engine = self.tools(root)
        self.diagnose(engine)
        engine.write_file("calculator.py", BAD)
        expected = engine.workspace.revision()

        (engine.root / "calculator.py").write_text("EXTERNAL = True\n", encoding="utf-8")
        (engine.root / "external.py").write_text("TOUCHED = True\n", encoding="utf-8")
        actual = engine.workspace.revision()
        self.assertNotEqual(actual, expected)

        result = engine.execute("rollback_repair_attempt",
                                {"rollback_reason": "rollback conflicted"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["repair_gate"]["reason"], "rollback_conflict")
        self.assertEqual(result["repair_gate"]["actual_revision"], actual)
        self.assertEqual(result["repair_gate"]["expected_revision"], expected)
        self.assertEqual((engine.root / "calculator.py").read_text(encoding="utf-8"),
                         "EXTERNAL = True\n")
        self.assertTrue((engine.root / "external.py").is_file())
        attempt = engine.repair_state.active_attempt()
        self.assertEqual(attempt.status, "failed")
        self.assertIn("external", attempt.failure_reason)
        self.assertIn(actual, attempt.failure_reason)
        self.assertEqual(attempt.candidate_revision, expected)
        self.assertEqual(engine.get_repair_attempt()["current_revision"], actual)
        self.assertEqual((root / "calculator.py").read_text(encoding="utf-8"), BUGGY)

    def test_rollback_does_not_reset_cumulative_test_budget(self):
        root = self.calculator()
        engine = self.tools(root, execution_budget={"max_test_runs": 3, "max_seconds": 300})
        self.diagnose(engine)                     # test run 1
        engine.write_file("calculator.py", BAD)
        engine.run_check("unittest", "tests")     # test run 2, failed attempt
        self.assertTrue(engine.execute(
            "rollback_repair_attempt", {"rollback_reason": "retry"})["ok"])

        self.diagnose(engine)                     # test run 3, new diagnosis
        self.assertEqual(len(engine.checks), 3)
        engine.write_file("calculator.py", FIXED)
        result = engine.execute("run_check", {"kind": "unittest", "target": "tests"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["repair_gate"]["reason"], "execution_budget_exhausted")
        self.assertEqual(len(engine.checks), 3)
        self.assertEqual(len(engine.repair_state.attempts), 2)


if __name__ == "__main__":
    unittest.main()
