"""Diagnosis, repair attempts and the runtime write gate.

The state is deliberately run-scoped and in-memory in round three.  It records
only the contracts needed for deterministic authorization: a diagnosis binds to
one candidate revision, and an attempt groups all authorized edits made while
that diagnosis remains the active basis.  A new diagnosis, a closed attempt or a
change of task requires re-validation before further writes.

No model-provided identifier, revision, timestamp or status is trusted: those
fields are assigned here.  Evidence references are checked against the
EngineeringTools ledger by the caller and against revisions here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any, Iterable, Mapping

from .repair_contract import (
    RepairContract,
    RepairContractError,
    canonical_test_tokens,
    is_test_or_config_path,
    normalize_relative_path,
    selector_coverage,
    test_matches,
)


_SIGNATURE_RE = re.compile(r"^[0-9a-f]{64}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_VALIDATED_STATUSES = {"validated", "validated_degraded"}
_DIAGNOSABLE_REPORT_STATUSES = {"failed", "error"}
_CONTEXT_EVIDENCE_KINDS = {"source", "search", "skill"}
_ATTEMPT_WRITABLE = {"created", "editing"}
# A passed attempt may be revised; a new edit reopens it as editing and old
# verification no longer satisfies completion at the new revision.
_ATTEMPT_EDITABLE = _ATTEMPT_WRITABLE | {"passed"}
_ATTEMPT_TERMINAL = {"passed", "failed", "rolled_back", "abandoned",
                     "budget_exhausted", "completed", "superseded"}
_ATTEMPT_ROLLBACKABLE = {"created", "editing", "testing", "passed", "failed"}
_ATTEMPT_CLOSE_STATUSES = {"failed", "completed", "abandoned", "budget_exhausted", "superseded"}


class RepairGateError(ValueError):
    """A write or diagnosis was rejected by deterministic repair constraints."""

    def __init__(self, reason: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.detail = {"decision": "denied", "reason": reason, "message": message, **detail}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _report_value(report: Any, key: str, default: Any = None) -> Any:
    if isinstance(report, Mapping):
        return report.get(key, default)
    return getattr(report, key, default)


def _report_failures(report: Any) -> list[dict[str, Any]]:
    failures = _report_value(report, "failures", []) or []
    result = []
    for item in failures:
        if isinstance(item, Mapping):
            result.append(dict(item))
        elif hasattr(item, "to_dict"):
            result.append(item.to_dict())
    return result


def _resolve_report_test_ids(
    cited: Iterable[str], failure_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Resolve model-cited IDs to the exact identifiers in the current report.

    The report ID is the authoritative identity.  A model may copy it, or may
    use the same test in path/pytest/unittest notation.  A citation that
    matches several report IDs is ambiguous and must not silently pick one;
    the runtime returns the candidates so the model can correct itself once.
    """
    resolved: list[str] = []
    unknown: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    for value in cited:
        if value in failure_by_id:
            matches = [value]
        else:
            canonical = canonical_test_tokens(value)
            exact = [test_id for test_id in failure_by_id
                     if canonical_test_tokens(test_id) == canonical]
            matches = exact or [test_id for test_id in failure_by_id
                                if test_matches(value, test_id)]
        if len(matches) == 1:
            if matches[0] not in resolved:
                resolved.append(matches[0])
        elif matches:
            ambiguous[value] = sorted(matches)
        else:
            unknown.append(value)
    return resolved, unknown, ambiguous


def _evidence_revision(entry: Mapping[str, Any]) -> str | None:
    revision = entry.get("revision")
    return revision if isinstance(revision, str) else None


def _evidence_mentions_file(entry: Mapping[str, Any], relative: str) -> bool:
    """Check source/search evidence for a concrete candidate file reference."""
    if entry.get("kind") not in _CONTEXT_EVIDENCE_KINDS:
        return False

    def visit(value: Any, depth: int = 0) -> bool:
        if depth > 8:
            return False
        if isinstance(value, str):
            return value.replace("\\", "/").casefold() == relative.casefold()
        if isinstance(value, Mapping):
            return any(visit(item, depth + 1) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(visit(item, depth + 1) for item in value)
        return False

    return visit(entry.get("detail"))


@dataclass
class Diagnosis:
    diagnosis_id: str
    task_id: str
    contract_id: str
    base_revision: str
    target_test_ids: list[str]
    failure_signatures: list[str]
    suspected_files: list[str]
    suspected_symbols: list[str]
    root_cause_hypothesis: str
    evidence_refs: list[str]
    created_at: str
    status: str
    test_report_evidence_id: str
    test_report_digest: str
    root_cause_is_hypothesis: bool = True
    degraded_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "diagnosis_id": self.diagnosis_id,
            "task_id": self.task_id,
            "contract_id": self.contract_id,
            "base_revision": self.base_revision,
            "target_test_ids": list(self.target_test_ids),
            "failure_signatures": list(self.failure_signatures),
            "suspected_files": list(self.suspected_files),
            "suspected_symbols": list(self.suspected_symbols),
            "root_cause_hypothesis": self.root_cause_hypothesis,
            "root_cause_is_hypothesis": self.root_cause_is_hypothesis,
            "evidence_refs": list(self.evidence_refs),
            "created_at": self.created_at,
            "status": self.status,
            "degraded_reasons": list(self.degraded_reasons),
            "test_report_evidence_id": self.test_report_evidence_id,
            "test_report_digest": self.test_report_digest,
        }


@dataclass
class RepairAttempt:
    attempt_id: str
    task_id: str
    contract_id: str
    base_revision: str
    diagnosis_id: str
    candidate_revision: str
    status: str
    started_at: str
    attempt_index: int = 1
    checkpoint_id: str = ""
    checkpoint_revision: str = ""
    patch_digest: str | None = None
    diff: str = ""
    test_run_ids: list[str] = field(default_factory=list)
    failure_signatures: list[str] = field(default_factory=list)
    covered_selectors: list[str] = field(default_factory=list)
    ended_at: str | None = None
    failure_reason: str | None = None
    edits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "task_id": self.task_id,
            "contract_id": self.contract_id,
            "base_revision": self.base_revision,
            "diagnosis_id": self.diagnosis_id,
            "candidate_revision": self.candidate_revision,
            "status": self.status,
            "started_at": self.started_at,
            "attempt_index": self.attempt_index,
            "checkpoint_id": self.checkpoint_id,
            "checkpoint_revision": self.checkpoint_revision,
            "patch_digest": self.patch_digest,
            "diff": self.diff,
            "test_run_ids": list(self.test_run_ids),
            "failure_signatures": list(self.failure_signatures),
            "covered_selectors": list(self.covered_selectors),
            "ended_at": self.ended_at,
            "failure_reason": self.failure_reason,
            "edits": list(self.edits),
        }


class RepairRunState:
    """Run-scoped diagnoses, attempts and deterministic write authorization."""

    def __init__(self, contract: RepairContract,
                 protected_test_paths: Iterable[str] = ()) -> None:
        if not isinstance(contract, RepairContract):
            raise RepairContractError("RepairRunState requires a RepairContract")
        self.contract = contract
        self.protected_test_paths = {
            normalize_relative_path(path) for path in protected_test_paths
        }
        self.diagnoses: list[Diagnosis] = []
        self.attempts: list[RepairAttempt] = []
        self.active_diagnosis_id: str | None = None
        self.active_attempt_id: str | None = None
        self.events: list[dict[str, Any]] = []
        self._baseline_failures: dict[str, str] | None = None
        self._baseline_report_digest: str | None = None

    # ------------------------------------------------------------------ helpers
    def event(self, name: str, **detail: Any) -> None:
        self.events.append({"event": name, "at": _now(), **detail})

    def active_diagnosis(self) -> Diagnosis | None:
        for diagnosis in self.diagnoses:
            if diagnosis.diagnosis_id == self.active_diagnosis_id:
                return diagnosis
        return None

    def active_attempt(self) -> RepairAttempt | None:
        for attempt in self.attempts:
            if attempt.attempt_id == self.active_attempt_id:
                return attempt
        return None

    def _deny(self, reason: str, message: str, **detail: Any) -> None:
        denied = {"contract_id": self.contract.contract_id, **detail}
        self.event("gate_denied", reason=reason, **denied)
        raise RepairGateError(reason, message, contract_id=self.contract.contract_id, **detail)

    def _close_active_attempt(self, status: str, reason: str | None = None) -> None:
        attempt = self.active_attempt()
        if attempt is None:
            self.active_attempt_id = None
            return
        attempt.status = status
        attempt.ended_at = _now()
        attempt.failure_reason = reason
        self.active_attempt_id = None

    def _supercede_active_diagnosis(self, status: str = "superseded") -> None:
        diagnosis = self.active_diagnosis()
        if diagnosis is not None:
            diagnosis.status = status
        self.active_diagnosis_id = None

    # -------------------------------------------------------------- diagnosis
    def submit_diagnosis(
        self,
        *,
        report: Any,
        test_ids: Iterable[str],
        failure_signatures: Iterable[str],
        suspected_files: Iterable[str],
        suspected_symbols: Iterable[str],
        root_cause_hypothesis: str,
        evidence_refs: Iterable[str],
        evidence_by_id: Mapping[str, Mapping[str, Any]],
        report_evidence_id: str,
        current_revision: str,
    ) -> Diagnosis:
        active = self.active_attempt()
        if active is not None and active.status not in _ATTEMPT_WRITABLE:
            self._deny(
                "attempt_resolution_required",
                "The current repair attempt must be rolled back or closed before a new diagnosis",
                attempt_id=active.attempt_id,
                attempt_status=active.status,
            )
        report_status = str(_report_value(report, "status", "unknown"))
        report_revision = _report_value(report, "revision")
        report_digest = str(_report_value(report, "output_digest", "") or "")
        if report_status not in _DIAGNOSABLE_REPORT_STATUSES:
            self._deny(
                "test_report_not_diagnosable",
                f"Test report status {report_status!r} cannot support a source diagnosis",
                report_status=report_status,
            )
        if report_revision != current_revision:
            self._deny(
                "stale_test_report",
                "The test report was produced for a different candidate revision",
                report_revision=report_revision,
                current_revision=current_revision,
            )
        if not self.diagnoses:
            if self.contract.baseline_revision is not None \
                    and current_revision != self.contract.baseline_revision:
                self._deny(
                    "contract_baseline_mismatch",
                    "The first diagnosis must be made on the trusted contract baseline",
                    contract_baseline=self.contract.baseline_revision,
                    current_revision=current_revision,
                )

        failures = _report_failures(report)
        failure_by_id: dict[str, dict[str, Any]] = {}
        for failure in failures:
            test_id = failure.get("test_id")
            if isinstance(test_id, str) and test_id.strip():
                failure_by_id[test_id] = failure
        if not failure_by_id:
            self._deny("no_failing_tests", "The report contains no identifiable failing tests")

        supplied_ids = self._unique_strings(test_ids, "target_test_ids")
        if not supplied_ids:
            self._deny(
                "target_tests_required",
                "A diagnosis must name at least one failing test",
                available_test_ids=sorted(failure_by_id)[:20],
            )
        ids, unknown, ambiguous = _resolve_report_test_ids(supplied_ids, failure_by_id)
        if unknown:
            self._deny(
                "unknown_test_ids",
                "Diagnosis cites tests that are not failing in the current report; "
                "copy an available_test_ids value exactly",
                unknown_test_ids=unknown,
                available_test_ids=sorted(failure_by_id)[:20],
                contract_target_selectors=list(self.contract.target_tests),
            )
        if ambiguous:
            self._deny(
                "ambiguous_test_ids",
                "Diagnosis cites a test selector that matches several failing test IDs; "
                "name the exact report IDs",
                ambiguous_test_ids=ambiguous,
                available_test_ids=sorted(failure_by_id)[:20],
            )
        outside_contract = [test_id for test_id in ids if not self.contract.matching_targets(test_id)]
        if outside_contract:
            self._deny(
                "test_outside_contract",
                "Diagnosis names failing tests that no contract target selector covers; "
                "use a test covered by contract_target_selectors",
                outside_contract=outside_contract,
                contract_target_selectors=list(self.contract.target_tests),
                available_test_ids=sorted(failure_by_id)[:20],
            )
        missing_targets = self.contract.target_tests_missing_from(failure_by_id)
        if missing_targets:
            self._deny(
                "contract_target_not_failing",
                "The contract names target tests that are not failing in this report",
                missing_targets=missing_targets,
            )

        expected_signatures = sorted({
            str(failure_by_id[test_id].get("failure_signature") or "") for test_id in ids
        })
        if "" in expected_signatures:
            self._deny("missing_failure_signature", "A selected failure has no signature")
        supplied_signatures = sorted(set(self._unique_strings(failure_signatures, "failure_signatures")))
        if supplied_signatures != expected_signatures:
            self._deny(
                "failure_signature_mismatch",
                "Failure signatures do not exactly match the selected failing tests",
                expected=expected_signatures,
                supplied=supplied_signatures,
            )
        if any(not _SIGNATURE_RE.fullmatch(value) for value in supplied_signatures):
            self._deny("invalid_failure_signature", "Failure signatures must be SHA-256 hex digests")

        refs = self._unique_strings(evidence_refs, "evidence_refs")
        if not refs:
            self._deny("evidence_required", "A diagnosis must cite observed evidence")
        if report_evidence_id not in refs:
            self._deny(
                "test_report_evidence_required",
                "A diagnosis must cite the evidence for the current test report",
                required_evidence_id=report_evidence_id,
            )
        unknown_evidence = [ref for ref in refs if ref not in evidence_by_id]
        if unknown_evidence:
            self._deny(
                "unknown_evidence_ids",
                "Diagnosis cites evidence IDs that were not produced by tools",
                unknown_evidence=unknown_evidence,
            )
        stale_evidence = [ref for ref in refs
                          if _evidence_revision(evidence_by_id[ref]) != current_revision]
        if stale_evidence:
            self._deny(
                "stale_evidence",
                "Diagnosis cites evidence from a different candidate revision",
                stale_evidence=stale_evidence,
            )
        context_refs = [ref for ref in refs
                        if evidence_by_id[ref].get("kind") in _CONTEXT_EVIDENCE_KINDS]
        if not context_refs:
            self._deny(
                "source_evidence_required",
                "A diagnosis must cite source, search or skill evidence, not only a test verdict",
            )

        files = [normalize_relative_path(path, "suspected_files")
                 for path in self._unique_strings(suspected_files, "suspected_files")]
        if not files:
            self._deny("suspected_files_required", "A diagnosis must name at least one suspected file")
        candidate_frame_files = {
            str(frame.get("file"))
            for failure in failures if failure.get("test_id") in ids
            for frame in failure.get("frames", []) if frame.get("in_candidate") and frame.get("file")
        }
        unsupported_files = [
            path for path in files
            if path not in candidate_frame_files
            and not any(_evidence_mentions_file(evidence_by_id[ref], path) for ref in context_refs)
        ]
        if unsupported_files:
            self._deny(
                "suspected_file_without_evidence",
                "Suspected files must appear in failure frames or cited source/search evidence",
                unsupported_files=unsupported_files,
            )

        symbols = self._unique_strings(suspected_symbols, "suspected_symbols")
        invalid_symbols = [symbol for symbol in symbols if not _SYMBOL_RE.fullmatch(symbol)]
        if invalid_symbols:
            self._deny("invalid_symbols", "Suspected symbols must be Python identifiers",
                       invalid_symbols=invalid_symbols)

        hypothesis = root_cause_hypothesis.strip() if isinstance(root_cause_hypothesis, str) else ""
        if not hypothesis:
            self._deny("hypothesis_required", "A diagnosis must state a root-cause hypothesis")
        if len(hypothesis) > 4000:
            self._deny("hypothesis_too_long", "Root-cause hypothesis exceeds 4000 characters")

        degraded = []
        selected_frames = [
            frame for test_id in ids for frame in failure_by_id[test_id].get("frames", [])
            if frame.get("in_candidate")
        ]
        if not selected_frames:
            degraded.append("no_candidate_traceback_frames")

        if self._baseline_failures is None:
            self._baseline_failures = {
                test_id: str(failure.get("failure_signature") or "")
                for test_id, failure in sorted(failure_by_id.items())
            }
            self._baseline_report_digest = report_digest
            self.event("baseline_failures_recorded", count=len(self._baseline_failures),
                       report_digest=report_digest)

        self._close_active_attempt("superseded", "A new diagnosis replaced this attempt")
        self._supercede_active_diagnosis("superseded")
        diagnosis = Diagnosis(
            diagnosis_id=f"d{len(self.diagnoses) + 1}",
            task_id=self.contract.task_id,
            contract_id=self.contract.contract_id,
            base_revision=current_revision,
            target_test_ids=ids,
            failure_signatures=supplied_signatures,
            suspected_files=files,
            suspected_symbols=symbols,
            root_cause_hypothesis=hypothesis,
            root_cause_is_hypothesis=True,
            evidence_refs=refs,
            created_at=_now(),
            status="validated_degraded" if degraded else "validated",
            degraded_reasons=degraded,
            test_report_evidence_id=report_evidence_id,
            test_report_digest=report_digest,
        )
        self.diagnoses.append(diagnosis)
        self.active_diagnosis_id = diagnosis.diagnosis_id
        self.event(
            "diagnosis_validated",
            diagnosis_id=diagnosis.diagnosis_id,
            base_revision=current_revision,
            target_test_ids=ids,
            failure_signatures=supplied_signatures,
            suspected_files=files,
            degraded=bool(degraded),
        )
        return diagnosis

    # --------------------------------------------------------------- attempts
    def start_attempt(self, *, current_revision: str, checkpoint_id: str = "",
                      checkpoint_revision: str | None = None) -> dict[str, Any]:
        """Create a new attempt and bind it to the checkpoint at its start."""
        if self.active_attempt() is not None:
            self._deny("attempt_already_active", "A repair attempt is already active")
        diagnosis = self.active_diagnosis()
        if diagnosis is None:
            self._deny("diagnosis_required", "No validated diagnosis can start a repair attempt")
        if diagnosis.status not in _VALIDATED_STATUSES:
            self._deny("diagnosis_not_valid", "The active diagnosis cannot start an attempt",
                       diagnosis_id=diagnosis.diagnosis_id)
        if diagnosis.task_id != self.contract.task_id \
                or diagnosis.contract_id != self.contract.contract_id:
            self._deny("diagnosis_task_mismatch", "Diagnosis belongs to a different task or contract",
                       diagnosis_id=diagnosis.diagnosis_id)
        if current_revision != diagnosis.base_revision:
            self._deny(
                "stale_diagnosis",
                "Candidate changed after diagnosis; re-run tests and submit a new diagnosis",
                diagnosis_base_revision=diagnosis.base_revision,
                current_revision=current_revision,
            )
        checkpoint_revision = checkpoint_revision or current_revision
        if checkpoint_revision != current_revision:
            self._deny(
                "checkpoint_revision_mismatch",
                "Attempt checkpoint was not created at the current candidate revision",
                checkpoint_revision=checkpoint_revision,
                current_revision=current_revision,
            )
        if len(self.attempts) >= self.contract.max_attempts:
            self._deny(
                "attempt_budget_exhausted",
                "Repair contract attempt budget is exhausted",
                max_attempts=self.contract.max_attempts,
            )
        attempt = RepairAttempt(
            attempt_id=f"a{len(self.attempts) + 1}",
            attempt_index=len(self.attempts) + 1,
            task_id=self.contract.task_id,
            contract_id=self.contract.contract_id,
            diagnosis_id=diagnosis.diagnosis_id,
            checkpoint_id=checkpoint_id,
            checkpoint_revision=checkpoint_revision,
            base_revision=current_revision,
            candidate_revision=current_revision,
            status="created",
            started_at=_now(),
        )
        self.attempts.append(attempt)
        self.active_attempt_id = attempt.attempt_id
        self.event(
            "attempt_started",
            attempt_id=attempt.attempt_id,
            attempt_index=attempt.attempt_index,
            diagnosis_id=diagnosis.diagnosis_id,
            checkpoint_id=checkpoint_id,
            checkpoint_revision=checkpoint_revision,
            base_revision=current_revision,
        )
        return attempt.to_dict()

    def begin_test(self, current_revision: str) -> dict[str, Any] | None:
        """Associate a real test run with the current attempt.

        A run by an independent reviewer after an attempt passed/failed is
        recorded against the same attempt but does not reopen it.  Any revision
        mismatch is rejected before tests execute.
        """
        attempt = self.active_attempt()
        if attempt is None:
            return None
        if current_revision != attempt.candidate_revision:
            self._deny(
                "attempt_revision_mismatch",
                "Candidate changed outside this repair attempt; re-run tests and submit a new diagnosis",
                attempt_candidate_revision=attempt.candidate_revision,
                current_revision=current_revision,
            )
        if attempt.status in _ATTEMPT_WRITABLE:
            attempt.status = "testing"
            self.event("attempt_testing", attempt_id=attempt.attempt_id,
                       candidate_revision=current_revision)
            return {"attempt_id": attempt.attempt_id, "status": attempt.status,
                    "independent": False}
        if attempt.status in {"passed", "failed"}:
            self.event("attempt_independent_test", attempt_id=attempt.attempt_id,
                       prior_status=attempt.status, candidate_revision=current_revision)
            return {"attempt_id": attempt.attempt_id, "status": attempt.status,
                    "independent": True}
        self._deny(
            "attempt_not_testable",
            f"Attempt status {attempt.status!r} cannot accept a test result",
            attempt_id=attempt.attempt_id,
            attempt_status=attempt.status,
        )

    def record_test_result(self, *, attempt_id: str | None, check: Mapping[str, Any],
                           current_revision: str, test_run_id: str | None = None,
                           patch_digest: str | None = None,
                           diff: str | None = None) -> dict[str, Any] | None:
        """Record a real run_check result and enforce the next status."""
        attempt = self.active_attempt()
        if attempt is None:
            return None
        if attempt_id is not None and attempt_id != attempt.attempt_id:
            self._deny("attempt_mismatch", "Test result belongs to a different attempt",
                       attempt_id=attempt.attempt_id, supplied_attempt_id=attempt_id)
        check_revision = check.get("revision")
        report = check.get("test_report") if isinstance(check, Mapping) else None
        report = report if isinstance(report, Mapping) else {}
        report_status = str(report.get("status", "unknown"))
        signatures = sorted({
            str(failure.get("failure_signature"))
            for failure in _report_failures(report)
            if failure.get("failure_signature")
        })
        if test_run_id and test_run_id not in attempt.test_run_ids:
            attempt.test_run_ids.append(test_run_id)
        if patch_digest is not None:
            attempt.patch_digest = patch_digest
        if diff is not None:
            attempt.diff = diff

        if check_revision != attempt.candidate_revision or current_revision != attempt.candidate_revision:
            attempt.status = "failed"
            attempt.failure_reason = "Test result revision does not match the attempt candidate"
            attempt.failure_signatures = signatures
            self.event("attempt_test_failed", attempt_id=attempt.attempt_id,
                       reason="attempt_revision_mismatch", check_revision=check_revision,
                       candidate_revision=attempt.candidate_revision,
                       current_revision=current_revision)
            return attempt.to_dict()

        passed = (bool(check.get("success"))
                  and report_status == "passed"
                  and not check.get("workspace_changed_during_check")
                  and not check.get("timed_out"))
        report_tests = report.get("tests") if isinstance(report.get("tests"), list) else []
        passed_test_ids = {
            str(item.get("test_id")) for item in report_tests
            if isinstance(item, Mapping) and item.get("outcome") == "passed"
            and isinstance(item.get("test_id"), str)
        }
        attempt.covered_selectors = [
            selector for selector in
            (*self.contract.target_tests, *self.contract.regression_tests)
            if any(test_matches(selector, test_id) for test_id in passed_test_ids)
        ]
        if attempt.status == "failed":
            # A failed attempt is not silently revived by a later green run.
            attempt.failure_signatures = signatures or attempt.failure_signatures
            self.event("attempt_test_observed", attempt_id=attempt.attempt_id,
                       report_status=report_status, passed=passed, prior_status="failed")
            return attempt.to_dict()
        if attempt.status not in {"created", "editing", "testing", "passed"}:
            self._deny("attempt_not_testable",
                       f"Attempt status {attempt.status!r} cannot accept a test result",
                       attempt_id=attempt.attempt_id, attempt_status=attempt.status)
        if passed:
            attempt.status = "passed"
            attempt.failure_signatures = []
            attempt.failure_reason = None
            self.event("attempt_test_passed", attempt_id=attempt.attempt_id,
                       report_status=report_status, test_run_id=test_run_id)
        else:
            attempt.status = "failed"
            attempt.failure_signatures = signatures
            attempt.failure_reason = f"Test result: {report_status}"
            self.event("attempt_test_failed", attempt_id=attempt.attempt_id,
                       report_status=report_status, failure_signatures=signatures,
                       test_run_id=test_run_id)
        return attempt.to_dict()

    def prepare_rollback(self, current_revision: str) -> dict[str, Any]:
        """Validate an attempt rollback before the workspace is touched."""
        attempt = self.active_attempt()
        if attempt is None:
            self._deny("no_active_attempt", "There is no active repair attempt to roll back")
        if attempt.status not in _ATTEMPT_ROLLBACKABLE:
            self._deny(
                "attempt_not_rollbackable",
                f"Attempt status {attempt.status!r} cannot be rolled back",
                attempt_id=attempt.attempt_id, attempt_status=attempt.status,
            )
        if current_revision != attempt.candidate_revision:
            self._deny(
                "attempt_revision_mismatch",
                "Candidate changed outside this repair attempt; refusing to overwrite it",
                attempt_id=attempt.attempt_id,
                attempt_candidate_revision=attempt.candidate_revision,
                current_revision=current_revision,
            )
        if not attempt.checkpoint_id:
            self._deny("checkpoint_missing", "The attempt has no checkpoint to restore",
                       attempt_id=attempt.attempt_id)
        return {"attempt": attempt.to_dict(),
                "checkpoint_id": attempt.checkpoint_id,
                "checkpoint_revision": attempt.checkpoint_revision}

    def record_rollback(self, *, attempt_id: str, restored_revision: str,
                        reason: str, patch_digest: str | None = None,
                        diff: str | None = None,
                        invalidate_diagnosis: bool = True) -> dict[str, Any]:
        attempt = self.active_attempt()
        if attempt is None or attempt.attempt_id != attempt_id:
            self._deny("no_active_attempt", "The attempt is no longer active",
                       attempt_id=attempt_id)
        if attempt.status not in _ATTEMPT_ROLLBACKABLE:
            self._deny("attempt_not_rollbackable",
                       f"Attempt status {attempt.status!r} cannot be rolled back",
                       attempt_id=attempt.attempt_id)
        if attempt.checkpoint_revision and restored_revision != attempt.checkpoint_revision:
            self._deny(
                "rollback_verification_failed",
                "Restored candidate revision does not match the attempt checkpoint",
                checkpoint_revision=attempt.checkpoint_revision,
                restored_revision=restored_revision,
            )
        attempt.candidate_revision = restored_revision
        attempt.status = "rolled_back"
        attempt.ended_at = _now()
        attempt.failure_reason = reason
        if patch_digest is not None:
            attempt.patch_digest = patch_digest
        if diff is not None:
            attempt.diff = diff
        self.active_attempt_id = None
        self.event("attempt_rolled_back", attempt_id=attempt.attempt_id,
                   checkpoint_id=attempt.checkpoint_id, restored_revision=restored_revision,
                   reason=reason)
        if invalidate_diagnosis:
            diagnosis = self.active_diagnosis()
            if diagnosis is not None:
                diagnosis.status = "invalidated"
            self.active_diagnosis_id = None
            self.event("diagnosis_invalidated", reason="attempt_rolled_back",
                       attempt_id=attempt.attempt_id)
        return attempt.to_dict()

    def record_rollback_failure(self, *, actual_revision: str | None,
                                reason: str) -> dict[str, Any] | None:
        attempt = self.active_attempt()
        if attempt is None:
            return None
        attempt.status = "failed"
        attempt.failure_reason = (
            f"Rollback failed: {reason}"
            + (f" (actual revision: {actual_revision})" if actual_revision else "")
        )
        # Do not adopt the unexpected revision as the attempt candidate.  Doing
        # so would make a second rollback look safe and silently overwrite an
        # external writer.  The actual revision is reported to the caller.
        self.event("attempt_rollback_failed", attempt_id=attempt.attempt_id,
                   reason=reason, actual_revision=actual_revision,
                   attempt_candidate_revision=attempt.candidate_revision)
        return attempt.to_dict()

    def last_attempt(self) -> RepairAttempt | None:
        return self.attempts[-1] if self.attempts else None

    # ---------------------------------------------------------------- gating
    def acceptance_status(self, checks: Iterable[Mapping[str, Any]],
                          current_revision: str) -> dict[str, Any]:
        """Whether one current test report covers every contracted selector.

        This is the single coverage gate used by reviewer approval and finish.
        A report with a non-passing status, missing test entries, skipped target
        tests, failing matching tests or a subset that omits a contracted
        selector does not authorize completion.
        """
        target_selectors = list(self.contract.target_tests)
        regression_selectors = list(self.contract.regression_tests)
        required = [*target_selectors, *regression_selectors]
        last_missing = list(required)
        observed: set[str] = set()
        last_target = selector_coverage(target_selectors, [])
        last_regression = selector_coverage(regression_selectors, [])
        for check in checks:
            if (check.get("revision") != current_revision
                    or check.get("kind") not in {"pytest", "unittest"}
                    or not check.get("success")):
                continue
            report = check.get("test_report")
            if not isinstance(report, Mapping) or report.get("status") != "passed":
                continue
            tests = [item for item in report.get("tests", [])
                     if isinstance(item, Mapping) and isinstance(item.get("test_id"), str)]
            if not tests:
                continue
            observed.update(str(item["test_id"]) for item in tests)
            target_coverage = selector_coverage(target_selectors, tests)
            regression_coverage = selector_coverage(regression_selectors, tests)
            last_target, last_regression = target_coverage, regression_coverage
            last_missing = [*target_coverage["missing"], *regression_coverage["missing"]]
            if target_coverage["complete"] and regression_coverage["complete"]:
                return {"satisfied": True, "reason": None,
                        "report_digest": report.get("output_digest"),
                        "check_evidence_id": check.get("evidence_id"),
                        "covered_selectors": required,
                        "target_coverage": target_coverage,
                        "regression_coverage": regression_coverage,
                        "missing_selectors": [],
                        "failed_selectors": [],
                        "observed_test_ids": sorted(observed)[:20]}
        failed = list(dict.fromkeys([*last_target["failing"], *last_regression["failing"]]))
        return {
            "satisfied": False,
            "reason": "no successful current-revision test report covers every target and regression selector",
            "required_selectors": required,
            "missing_selectors": last_missing,
            "failed_selectors": failed,
            "target_coverage": last_target,
            "regression_coverage": last_regression,
            "observed_test_ids": sorted(observed)[:20],
        }

    def validate_write(self, path: str,
                       protected_paths: Iterable[str] = ()) -> str:
        """Validate path and diagnosis before an attempt/checkpoint is created.

        Keeping this separate lets the runtime create the checkpoint only after
        a write is known to be legal, so probing a forbidden path cannot consume
        an attempt or leave an orphan attempt without a checkpoint.
        """
        try:
            relative = normalize_relative_path(path)
        except RepairContractError as exc:
            self._deny("unsafe_path", str(exc), path=path)
        protected = self.protected_test_paths | {
            normalize_relative_path(item) for item in protected_paths
        }
        if relative in protected or is_test_or_config_path(relative):
            self._deny(
                "protected_test_or_config",
                "Tests, test configuration and baseline test files are read-only",
                path=relative,
            )
        if self.contract.is_forbidden_path(relative):
            self._deny("forbidden_path", "Path is forbidden by the repair contract", path=relative)
        if not self.contract.is_allowed_edit_path(relative):
            self._deny(
                "outside_allowed_paths",
                "Path is outside the repair contract's allowed edit paths",
                path=relative,
            )
        diagnosis = self.active_diagnosis()
        if diagnosis is None:
            self._deny("diagnosis_required", "No validated diagnosis authorizes code changes")
        if diagnosis.status not in _VALIDATED_STATUSES:
            self._deny(
                "diagnosis_not_valid",
                f"Active diagnosis status {diagnosis.status!r} does not authorize writes",
                diagnosis_id=diagnosis.diagnosis_id,
            )
        if diagnosis.task_id != self.contract.task_id \
                or diagnosis.contract_id != self.contract.contract_id:
            self._deny(
                "diagnosis_task_mismatch",
                "Diagnosis belongs to a different task or contract",
                diagnosis_id=diagnosis.diagnosis_id,
            )
        return relative

    def authorize_write(self, path: str, current_revision: str,
                        protected_paths: Iterable[str] = ()) -> dict[str, Any]:
        relative = self.validate_write(path, protected_paths)
        diagnosis = self.active_diagnosis()
        attempt = self.active_attempt()
        if attempt is None:
            if current_revision != diagnosis.base_revision:
                self._deny(
                    "stale_diagnosis",
                    "Candidate changed after diagnosis; re-run tests and submit a new diagnosis",
                    diagnosis_base_revision=diagnosis.base_revision,
                    current_revision=current_revision,
                )
            # Low-level callers (direct state tests) may still open an attempt
            # lazily.  The runtime path creates the checkpoint and calls
            # start_attempt explicitly before any write is authorized.
            self.start_attempt(current_revision=current_revision)
            attempt = self.active_attempt()
        if attempt.status not in _ATTEMPT_EDITABLE:
            self._deny(
                "attempt_not_writable",
                "The active repair attempt is not writable",
                attempt_id=attempt.attempt_id,
                attempt_status=attempt.status,
            )
        if attempt.diagnosis_id != diagnosis.diagnosis_id \
                or attempt.task_id != self.contract.task_id \
                or attempt.contract_id != self.contract.contract_id:
            self._deny(
                "attempt_diagnosis_mismatch",
                "Attempt and diagnosis versions do not match",
                attempt_id=attempt.attempt_id,
                diagnosis_id=diagnosis.diagnosis_id,
            )
        if current_revision != attempt.candidate_revision:
            self._deny(
                "attempt_revision_mismatch",
                "Candidate changed outside this repair attempt; re-run tests and submit a new diagnosis",
                attempt_id=attempt.attempt_id,
                attempt_candidate_revision=attempt.candidate_revision,
                current_revision=current_revision,
            )
        if attempt.status in _ATTEMPT_WRITABLE:
            attempt.status = "editing"
        elif attempt.status == "passed":
            attempt.status = "editing"
            self.event("attempt_reopened_for_edit", attempt_id=attempt.attempt_id,
                       candidate_revision=current_revision)
        authorization = {
            "decision": "allowed",
            "reason": None,
            "contract_id": self.contract.contract_id,
            "task_id": self.contract.task_id,
            "diagnosis_id": diagnosis.diagnosis_id,
            "attempt_id": attempt.attempt_id,
            "base_revision": attempt.base_revision,
            "candidate_revision": attempt.candidate_revision,
            "path": relative,
        }
        self.event("write_authorized", **{key: authorization[key] for key in
                                          ("attempt_id", "diagnosis_id", "path")})
        return authorization

    def record_write(self, path: str, revision: str,
                     patch_digest: str | None = None,
                     diff: str | None = None) -> dict[str, Any] | None:
        attempt = self.active_attempt()
        if attempt is None:
            return None
        if attempt.status not in _ATTEMPT_EDITABLE | {"testing"}:
            self._deny("attempt_not_writable",
                       "The active repair attempt cannot record another edit",
                       attempt_id=attempt.attempt_id, attempt_status=attempt.status)
        relative = normalize_relative_path(path)
        if relative not in attempt.edits:
            attempt.edits.append(relative)
        attempt.candidate_revision = revision
        if patch_digest is not None:
            attempt.patch_digest = patch_digest
        if diff is not None:
            attempt.diff = diff
        if attempt.status in _ATTEMPT_WRITABLE or attempt.status == "passed":
            attempt.status = "editing"
        self.event("write_recorded", attempt_id=attempt.attempt_id, path=relative,
                   candidate_revision=revision, patch_digest=patch_digest)
        return attempt.to_dict()

    def close_attempt(self, status: str, reason: str,
                      invalidate_diagnosis: bool = True) -> dict[str, Any]:
        if status not in _ATTEMPT_CLOSE_STATUSES:
            raise ValueError("Invalid repair attempt status")
        attempt = self.active_attempt()
        if attempt is None:
            raise ValueError("No active repair attempt")
        if attempt.status in _ATTEMPT_TERMINAL and attempt.status != "failed":
            raise RepairGateError(
                "invalid_attempt_transition",
                f"Attempt status {attempt.status!r} cannot transition to {status!r}",
                attempt_id=attempt.attempt_id, attempt_status=attempt.status,
                requested_status=status,
            )
        if status == "completed" and attempt.status != "passed":
            raise RepairGateError(
                "attempt_tests_not_passed",
                "Only a passing attempt can be completed",
                attempt_id=attempt.attempt_id, attempt_status=attempt.status,
            )
        if status == "failed" and attempt.status in {"passed", "completed"}:
            raise RepairGateError(
                "invalid_attempt_transition",
                f"Attempt status {attempt.status!r} cannot transition to 'failed'",
                attempt_id=attempt.attempt_id, attempt_status=attempt.status,
            )
        self._close_active_attempt(status, reason)
        if invalidate_diagnosis:
            diagnosis = self.active_diagnosis()
            if diagnosis is not None:
                diagnosis.status = "invalidated"
            self.active_diagnosis_id = None
        self.event("attempt_closed", attempt_id=attempt.attempt_id, status=status, reason=reason,
                   diagnosis_invalidated=invalidate_diagnosis)
        return attempt.to_dict()

    def gate_status(self, current_revision: str) -> dict[str, Any]:
        diagnosis = self.active_diagnosis()
        attempt = self.active_attempt()
        if diagnosis is None:
            return {"write_allowed": False, "reason": "diagnosis_required"}
        if diagnosis.status not in _VALIDATED_STATUSES:
            return {"write_allowed": False, "reason": "diagnosis_not_valid",
                    "diagnosis_status": diagnosis.status}
        if attempt is not None and attempt.status not in _ATTEMPT_EDITABLE:
            return {"write_allowed": False, "reason": "attempt_not_writable",
                    "attempt_id": attempt.attempt_id,
                    "attempt_status": attempt.status}
        if attempt is not None and current_revision != attempt.candidate_revision:
            return {"write_allowed": False, "reason": "attempt_revision_mismatch",
                    "attempt_id": attempt.attempt_id}
        if attempt is None and current_revision != diagnosis.base_revision:
            return {"write_allowed": False, "reason": "stale_diagnosis"}
        if len(self.attempts) >= self.contract.max_attempts and attempt is None:
            return {"write_allowed": False, "reason": "attempt_budget_exhausted"}
        return {"write_allowed": True, "reason": None,
                "attempt_id": attempt.attempt_id if attempt else None,
                "attempt_status": attempt.status if attempt else None}

    # ---------------------------------------------------------------- reporting
    def summary(self) -> dict[str, Any]:
        diagnosis = self.active_diagnosis()
        attempt = self.active_attempt()
        return {
            "contract": self.contract.to_dict(),
            "active_diagnosis": diagnosis.to_dict() if diagnosis else None,
            "active_attempt": attempt.to_dict() if attempt else None,
            "diagnoses": [item.to_dict() for item in self.diagnoses],
            "attempts": [item.to_dict() for item in self.attempts],
            "events": list(self.events),
            "baseline_failure_count": len(self._baseline_failures or {}),
            "baseline_report_digest": self._baseline_report_digest,
        }

    @staticmethod
    def _unique_strings(value: Any, label: str) -> list[str]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            raise RepairGateError("invalid_diagnosis", f"{label} must be a list of strings")
        result = []
        seen = set()
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise RepairGateError("invalid_diagnosis", f"{label} entries must be nonempty strings")
            cleaned = item.strip()
            if cleaned in seen:
                raise RepairGateError("invalid_diagnosis", f"{label} contains a duplicate")
            seen.add(cleaned)
            result.append(cleaned)
        return result
