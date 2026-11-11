"""RepairAttempt lifecycle and state-transition contracts (no model calls).

These tests use the real run-scoped state machine; checkpoints and test reports
are represented by values the runtime would receive from Workspace and
EngineeringTools.  End-to-end file/test coverage is in the rollback and
lifecycle suites.
"""
import unittest

from src.runtime.repair_contract import RepairContract
from src.runtime.repair_state import RepairGateError, RepairRunState


REV = "1" * 64
REV2 = "2" * 64
REV3 = "3" * 64
SIG_A = "a" * 64
SIG_B = "b" * 64
TEST_A = "pkg.test_mod.TestClass.test_fail"
TEST_B = "pkg.test_mod.TestClass.test_other"


def evidence(revision=REV):
    return {
        "e1": {"id": "e1", "kind": "verification", "revision": revision,
               "detail": {"status": "failed"}},
        "e2": {"id": "e2", "kind": "source", "revision": revision,
               "detail": {"file": "pkg/mod.py", "excerpt": "def broken():"}},
    }


def report(revision=REV, status="failed", test_ids=(TEST_A,)):
    failures = [{
        "test_id": test_id,
        "outcome": "failed",
        "kind": "assertion",
        "message": "assertion failed",
        "file": "tests/test_mod.py",
        "line": 5,
        "frames": [{"file": "pkg/mod.py", "line": 2, "function": "broken",
                    "in_candidate": True}],
        "failure_signature": SIG_A if test_id == TEST_A else SIG_B,
    } for test_id in test_ids]
    return {"status": status, "revision": revision,
            "output_digest": "digest-" + revision[:4], "failures": failures}


def make_state(*, max_attempts=3):
    contract = RepairContract(
        task_id="tr-attempt", project_id="project", baseline_revision=REV,
        target_tests=(TEST_A,), regression_tests=("pkg.test_mod",),
        allowed_edit_paths=("pkg",), max_attempts=max_attempts,
    )
    return RepairRunState(contract, protected_test_paths={"tests/test_mod.py"})


def submit(state, *, revision=REV):
    return state.submit_diagnosis(
        report=report(revision=revision),
        test_ids=(TEST_A,),
        failure_signatures=(SIG_A,),
        suspected_files=("pkg/mod.py",),
        suspected_symbols=("broken",),
        root_cause_hypothesis="The wrong branch returns the wrong value.",
        evidence_refs=("e1", "e2"),
        evidence_by_id=evidence(revision),
        report_evidence_id="e1",
        current_revision=revision,
    )


def check(revision, *, passed, test_run_id="e9"):
    failures = [] if passed else [{
        "test_id": TEST_A, "failure_signature": SIG_A,
    }]
    return {
        "kind": "unittest", "revision": revision, "success": passed,
        "timed_out": False, "workspace_changed_during_check": False,
        "test_report": {"status": "passed" if passed else "failed",
                        "revision": revision, "failures": failures,
                        "output_digest": ("ok-" if passed else "bad-") + revision[:4]},
        "evidence_id": test_run_id,
    }


class RepairAttemptTests(unittest.TestCase):
    def test_valid_diagnosis_creates_attempt_bound_to_checkpoint_and_revision(self):
        state = make_state()
        submit(state)
        attempt = state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                                      checkpoint_revision=REV)
        self.assertEqual(attempt["attempt_id"], "a1")
        self.assertEqual(attempt["attempt_index"], 1)
        self.assertEqual(attempt["task_id"], "tr-attempt")
        self.assertEqual(attempt["diagnosis_id"], "d1")
        self.assertEqual(attempt["base_revision"], REV)
        self.assertEqual(attempt["candidate_revision"], REV)
        self.assertEqual(attempt["checkpoint_id"], "cp-1")
        self.assertEqual(attempt["checkpoint_revision"], REV)
        self.assertEqual(attempt["status"], "created")
        self.assertTrue(attempt["started_at"])
        self.assertIsNone(attempt["ended_at"])

    def test_invalid_or_stale_diagnosis_cannot_create_attempt(self):
        state = make_state()
        with self.assertRaises(RepairGateError) as raised:
            state.start_attempt(current_revision=REV)
        self.assertEqual(raised.exception.detail["reason"], "diagnosis_required")

        submit(state)
        with self.assertRaises(RepairGateError) as raised:
            state.start_attempt(current_revision=REV2, checkpoint_revision=REV2)
        self.assertEqual(raised.exception.detail["reason"], "stale_diagnosis")
        self.assertEqual(state.attempts, [])

    def test_one_attempt_accepts_multiple_files_and_records_attempt_local_diff(self):
        state = make_state()
        submit(state)
        state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                            checkpoint_revision=REV)
        first = state.authorize_write("pkg/mod.py", REV)
        self.assertEqual(first["attempt_id"], "a1")
        self.assertEqual(state.active_attempt().status, "editing")
        state.record_write("pkg/mod.py", REV2, patch_digest="d" * 64,
                           diff="--- mod\n+++ mod\n")
        state.authorize_write("pkg/other.py", REV2)
        attempt = state.record_write("pkg/other.py", REV3, patch_digest="e" * 64,
                                     diff="--- other\n+++ other\n")
        self.assertEqual(attempt["edits"], ["pkg/mod.py", "pkg/other.py"])
        self.assertEqual(attempt["candidate_revision"], REV3)
        self.assertEqual(attempt["patch_digest"], "e" * 64)
        self.assertEqual(attempt["status"], "editing")
        self.assertEqual(len(state.attempts), 1)

    def test_real_test_result_binds_attempt_revision_ids_and_status(self):
        state = make_state()
        submit(state)
        state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                            checkpoint_revision=REV)
        state.authorize_write("pkg/mod.py", REV)
        state.record_write("pkg/mod.py", REV2, patch_digest="d" * 64, diff="diff")
        begun = state.begin_test(REV2)
        self.assertEqual(begun["status"], "testing")
        attempt = state.record_test_result(
            attempt_id="a1", check=check(REV2, passed=True), current_revision=REV2,
            test_run_id="e9", patch_digest="d" * 64, diff="diff")
        self.assertEqual(attempt["status"], "passed")
        self.assertEqual(attempt["candidate_revision"], REV2)
        self.assertEqual(attempt["test_run_ids"], ["e9"])
        self.assertEqual(attempt["failure_signatures"], [])
        self.assertIsNone(attempt["failure_reason"])

    def test_failing_test_records_signature_and_failed_attempt_is_not_revived(self):
        state = make_state()
        submit(state)
        state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                            checkpoint_revision=REV)
        state.authorize_write("pkg/mod.py", REV)
        state.record_write("pkg/mod.py", REV2)
        state.begin_test(REV2)
        failed = state.record_test_result(
            attempt_id="a1", check=check(REV2, passed=False), current_revision=REV2,
            test_run_id="e9")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["failure_signatures"], [SIG_A])
        self.assertEqual(failed["failure_reason"], "Test result: failed")
        later = state.record_test_result(
            attempt_id="a1", check=check(REV2, passed=True), current_revision=REV2,
            test_run_id="e10")
        self.assertEqual(later["status"], "failed")
        self.assertEqual(later["test_run_ids"], ["e9", "e10"])

    def test_attempt_budget_is_cumulative_across_rollback(self):
        state = make_state(max_attempts=1)
        submit(state)
        state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                            checkpoint_revision=REV)
        state.record_rollback(attempt_id="a1", restored_revision=REV,
                              reason="candidate failed")
        submit(state)
        with self.assertRaises(RepairGateError) as raised:
            state.start_attempt(current_revision=REV, checkpoint_id="cp-2",
                                checkpoint_revision=REV)
        self.assertEqual(raised.exception.detail["reason"], "attempt_budget_exhausted")
        self.assertEqual(len(state.attempts), 1)

    def test_illegal_state_transitions_are_rejected(self):
        state = make_state()
        submit(state)
        state.start_attempt(current_revision=REV, checkpoint_id="cp-1",
                            checkpoint_revision=REV)
        with self.assertRaises(RepairGateError) as raised:
            state.start_attempt(current_revision=REV, checkpoint_id="cp-2",
                                checkpoint_revision=REV)
        self.assertEqual(raised.exception.detail["reason"], "attempt_already_active")

        with self.assertRaises(RepairGateError) as raised:
            state.close_attempt("completed", "not tested yet")
        self.assertEqual(raised.exception.detail["reason"], "attempt_tests_not_passed")

        state.authorize_write("pkg/mod.py", REV)
        state.record_write("pkg/mod.py", REV2)
        state.begin_test(REV2)
        with self.assertRaises(RepairGateError) as raised:
            submit(state, revision=REV2)
        self.assertEqual(raised.exception.detail["reason"],
                         "attempt_resolution_required")
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/mod.py", REV2)
        self.assertEqual(raised.exception.detail["reason"], "attempt_not_writable")


if __name__ == "__main__":
    unittest.main()
