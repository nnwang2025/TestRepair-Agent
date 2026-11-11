"""Diagnosis, attempt and write-gate state contracts (no model calls)."""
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
        "e3": {"id": "e3", "kind": "search", "revision": revision,
               "detail": {"query": "broken", "matches": [{"file": "pkg/mod.py"}]}},
    }


def report(revision=REV, status="failed", test_ids=(TEST_A,), frames=None):
    frames = frames if frames is not None else [
        {"file": "pkg/mod.py", "line": 2, "function": "broken", "in_candidate": True}
    ]
    failures = []
    for index, test_id in enumerate(test_ids):
        failures.append({
            "test_id": test_id,
            "outcome": "failed",
            "kind": "assertion",
            "exception_type": None,
            "message": "assertion failed",
            "file": "tests/test_mod.py",
            "line": 5,
            "frames": frames,
            "failure_signature": SIG_A if test_id == TEST_A else SIG_B,
        })
    return {"status": status, "revision": revision, "output_digest": "digest-" + revision[:4],
            "failures": failures}


def make_state(*, baseline=REV, max_attempts=3, allowed=("pkg",), targets=(TEST_A,)):
    contract = RepairContract(
        task_id="tr-state", project_id="project", baseline_revision=baseline,
        target_tests=targets, regression_tests=("pkg.test_mod",),
        allowed_edit_paths=allowed, max_attempts=max_attempts,
    )
    return RepairRunState(contract, protected_test_paths={"tests/test_mod.py"})


def submit(state, *, revision=REV, test_ids=(TEST_A,), signatures=(SIG_A,),
           evidence_refs=("e1", "e2"), files=("pkg/mod.py",),
           symbols=("broken",), report_value=None):
    return state.submit_diagnosis(
        report=report_value if report_value is not None else report(revision=revision,
                                                                   test_ids=test_ids),
        test_ids=test_ids,
        failure_signatures=signatures,
        suspected_files=files,
        suspected_symbols=symbols,
        root_cause_hypothesis="The bounds branch returns the wrong endpoint.",
        evidence_refs=evidence_refs,
        evidence_by_id=evidence(revision),
        report_evidence_id="e1",
        current_revision=revision,
    )


class RepairDiagnosisTests(unittest.TestCase):
    def test_valid_failure_report_binds_real_tests_signatures_and_evidence(self):
        state = make_state()
        diagnosis = submit(state)
        self.assertEqual(diagnosis.diagnosis_id, "d1")
        self.assertEqual(diagnosis.task_id, "tr-state")
        self.assertEqual(diagnosis.contract_id, state.contract.contract_id)
        self.assertEqual(diagnosis.base_revision, REV)
        self.assertEqual(diagnosis.target_test_ids, [TEST_A])
        self.assertEqual(diagnosis.failure_signatures, [SIG_A])
        self.assertEqual(diagnosis.evidence_refs, ["e1", "e2"])
        self.assertEqual(diagnosis.status, "validated")
        self.assertTrue(diagnosis.root_cause_is_hypothesis)
        self.assertEqual(state.gate_status(REV)["write_allowed"], True)
        self.assertEqual(state.summary()["baseline_failure_count"], 1)

    def test_missing_failed_tests_forged_evidence_and_wrong_revision_are_rejected(self):
        cases = [
            ({"test_ids": ("pkg.test_mod.TestClass.nonexistent",),
              "report_value": report()}, "unknown_test_ids"),
            ({"evidence_refs": ("e1", "e999")}, "unknown_evidence_ids"),
            ({"evidence_refs": ("e1",)}, "source_evidence_required"),
            ({"report_value": report(revision=REV2)}, "stale_test_report"),
            ({"report_value": report(status="passed")}, "test_report_not_diagnosable"),
            ({"files": ("pkg/other.py",)}, "suspected_file_without_evidence"),
            ({"signatures": ("c" * 64,)}, "failure_signature_mismatch"),
            ({"symbols": ("not-a-symbol",)}, "invalid_symbols"),
        ]
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                state = make_state()
                values = {"test_ids": (TEST_A,), "signatures": (SIG_A,)}
                values.update(overrides)
                with self.assertRaises(RepairGateError) as raised:
                    submit(state, **values)
                self.assertEqual(raised.exception.detail["reason"], reason)
                self.assertEqual(state.diagnoses, [])
                self.assertFalse(state.gate_status(REV)["write_allowed"])

    def test_tests_outside_contract_and_missing_contract_targets_are_rejected(self):
        state = make_state()
        with self.assertRaises(RepairGateError) as raised:
            submit(state, report_value=report(test_ids=(TEST_A, TEST_B)),
                   test_ids=(TEST_A, TEST_B), signatures=(SIG_A, SIG_B))
        self.assertEqual(raised.exception.detail["reason"], "test_outside_contract")

        state = make_state(targets=(TEST_A, TEST_B))
        with self.assertRaises(RepairGateError) as raised:
            submit(state, report_value=report(test_ids=(TEST_A,)),
                   test_ids=(TEST_A,), signatures=(SIG_A,))
        self.assertEqual(raised.exception.detail["reason"], "contract_target_not_failing")

    def test_absent_candidate_frames_yield_explicit_degraded_diagnosis(self):
        state = make_state()
        diagnosis = submit(state, report_value=report(frames=[]))
        self.assertEqual(diagnosis.status, "validated_degraded")
        self.assertEqual(diagnosis.degraded_reasons, ["no_candidate_traceback_frames"])
        self.assertTrue(state.gate_status(REV)["write_allowed"])

    def test_first_diagnosis_must_be_at_trusted_baseline(self):
        state = make_state()
        with self.assertRaises(RepairGateError) as raised:
            submit(state, revision=REV2, report_value=report(revision=REV2))
        self.assertEqual(raised.exception.detail["reason"], "contract_baseline_mismatch")


class RepairGateTests(unittest.TestCase):
    def test_no_diagnosis_protected_forbidden_and_outside_paths_are_denied(self):
        state = make_state()
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/mod.py", REV)
        self.assertEqual(raised.exception.detail["reason"], "diagnosis_required")

        submit(state)
        for path, reason in [
            ("tests/test_mod.py", "protected_test_or_config"),
            ("pkg/conftest.py", "protected_test_or_config"),
            ("outside.py", "outside_allowed_paths"),
            ("../escape.py", "unsafe_path"),
        ]:
            with self.subTest(path=path):
                with self.assertRaises(RepairGateError) as raised:
                    state.authorize_write(path, REV)
                self.assertEqual(raised.exception.detail["reason"], reason)

    def test_one_attempt_groups_multiple_writes_across_normal_revision_changes(self):
        state = make_state()
        submit(state)
        first = state.authorize_write("pkg/mod.py", REV)
        self.assertEqual(first["attempt_id"], "a1")
        self.assertEqual(first["candidate_revision"], REV)
        state.record_write("pkg/mod.py", REV2)
        second = state.authorize_write("pkg/helpers.py", REV2)
        self.assertEqual(second["attempt_id"], "a1")
        self.assertEqual(second["base_revision"], REV)
        self.assertEqual(second["candidate_revision"], REV2)
        state.record_write("pkg/helpers.py", REV3)
        attempt = state.active_attempt()
        self.assertEqual(attempt.candidate_revision, REV3)
        self.assertEqual(attempt.edits, ["pkg/mod.py", "pkg/helpers.py"])

    def test_completion_requires_current_passing_report_for_targets_and_regressions(self):
        state = make_state()
        submit(state)
        test = {"test_id": TEST_A, "outcome": "passed"}
        check = {"kind": "unittest", "revision": REV, "success": True, "evidence_id": "e9",
                 "test_report": {"status": "passed", "output_digest": "d", "tests": [test]}}
        self.assertTrue(state.acceptance_status([check], REV)["satisfied"])
        self.assertFalse(state.acceptance_status([check], REV2)["satisfied"])
        failed = {**check, "test_report": {**check["test_report"], "status": "failed"}}
        self.assertFalse(state.acceptance_status([failed], REV)["satisfied"])
        skipped = {**check, "test_report": {**check["test_report"],
                                           "tests": [{"test_id": TEST_A, "outcome": "skipped"}]}}
        self.assertFalse(state.acceptance_status([skipped], REV)["satisfied"])
        no_tests = {**check, "test_report": {**check["test_report"], "tests": []}}
        self.assertFalse(state.acceptance_status([no_tests], REV)["satisfied"])

    def test_attempt_revision_mismatch_after_external_change_is_denied(self):
        state = make_state()
        submit(state)
        state.authorize_write("pkg/mod.py", REV)
        state.record_write("pkg/mod.py", REV2)
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/helpers.py", REV3)
        self.assertEqual(raised.exception.detail["reason"], "attempt_revision_mismatch")
        self.assertEqual(state.gate_status(REV3)["write_allowed"], False)

    def test_stale_diagnosis_blocks_writes_until_reanalysis(self):
        state = make_state()
        submit(state)
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/mod.py", REV2)
        self.assertEqual(raised.exception.detail["reason"], "stale_diagnosis")
        self.assertFalse(state.gate_status(REV2)["write_allowed"])

        new = submit(state, revision=REV2, report_value=report(revision=REV2))
        self.assertEqual(new.diagnosis_id, "d2")
        self.assertEqual(state.diagnoses[0].status, "superseded")
        allowed = state.authorize_write("pkg/mod.py", REV2)
        self.assertEqual(allowed["attempt_id"], "a1")

    def test_new_diagnosis_supersedes_attempt_and_closing_invalidates_diagnosis(self):
        state = make_state()
        submit(state)
        state.authorize_write("pkg/mod.py", REV)
        state.record_write("pkg/mod.py", REV2)
        submit(state, revision=REV2, report_value=report(revision=REV2))
        self.assertEqual(state.attempts[0].status, "superseded")
        self.assertEqual(state.attempts[0].failure_reason,
                         "A new diagnosis replaced this attempt")
        self.assertEqual(state.diagnoses[0].status, "superseded")
        self.assertEqual(state.active_diagnosis().diagnosis_id, "d2")

        state.authorize_write("pkg/mod.py", REV2)
        state.close_attempt("failed", "tests still fail")
        self.assertEqual(state.active_diagnosis(), None)
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/mod.py", REV3)
        self.assertEqual(raised.exception.detail["reason"], "diagnosis_required")

    def test_attempt_budget_and_task_switch_are_enforced(self):
        state = make_state(max_attempts=1)
        submit(state)
        state.authorize_write("pkg/mod.py", REV)
        state.close_attempt("failed", "no change", invalidate_diagnosis=False)
        with self.assertRaises(RepairGateError) as raised:
            state.authorize_write("pkg/mod.py", REV)
        self.assertEqual(raised.exception.detail["reason"], "attempt_budget_exhausted")

        switched = make_state()
        submit(switched)
        switched.active_diagnosis().task_id = "another-task"
        with self.assertRaises(RepairGateError) as raised:
            switched.authorize_write("pkg/mod.py", REV)
        self.assertEqual(raised.exception.detail["reason"], "diagnosis_task_mismatch")


if __name__ == "__main__":
    unittest.main()
