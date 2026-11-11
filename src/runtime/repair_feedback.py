"""Structured repair feedback, deterministic progress checks and strategy records.

The feedback controller does not execute repairs.  It turns real test reports,
attempt state and checkpoint diffs into a bounded observation that an LLM can act
on, and validates the strategy records the LLM submits.  Test reports and budget
facts are runtime-owned; no model-provided status is trusted.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .repair_contract import RepairContract, selector_coverage


STRATEGY_DECISIONS = (
    "explore",
    "inspect_traceback",
    "update_hypothesis",
    "update_plan",
    "rollback_and_retry",
    "revise_patch",
    "terminate",
)
_READ_ONLY_DECISIONS = {"explore", "inspect_traceback", "update_hypothesis", "update_plan"}
_ROLLBACKABLE = {"created", "editing", "testing", "passed", "failed"}
_SYNTAX_OR_IMPORT = {
    "SyntaxError", "IndentationError", "TabError", "ImportError",
    "ModuleNotFoundError", "NameError",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _report_tests(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    tests = report.get("tests") if isinstance(report.get("tests"), list) else []
    return [dict(item) for item in tests if isinstance(item, Mapping)]


def _report_failures(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    failures = report.get("failures") if isinstance(report.get("failures"), list) else []
    return [dict(item) for item in failures if isinstance(item, Mapping)]


def _compact_failure(failure: Mapping[str, Any]) -> dict[str, Any]:
    frames = failure.get("frames") if isinstance(failure.get("frames"), list) else []
    candidate_frame = next(
        (frame for frame in frames if isinstance(frame, Mapping) and frame.get("in_candidate")),
        frames[0] if frames and isinstance(frames[0], Mapping) else {},
    )
    return {
        "test_id": failure.get("test_id"),
        "failure_signature": failure.get("failure_signature"),
        "outcome": failure.get("outcome"),
        "kind": failure.get("kind"),
        "exception_type": failure.get("exception_type"),
        "message": (str(failure.get("message") or ""))[:800],
        "file": failure.get("file") or candidate_frame.get("file"),
        "line": failure.get("line") or candidate_frame.get("line"),
    }


def _coverage(selectors: Iterable[str], tests: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    return selector_coverage(selectors, tests)


def _anomalies(check: Mapping[str, Any], report: Mapping[str, Any],
               failures: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    if check.get("timed_out") or report.get("timed_out"):
        result.append("timeout")
    if report.get("collection_error"):
        result.append("collection_failure")
    if check.get("workspace_changed_during_check"):
        result.append("candidate_changed_during_check")
    if check.get("protected_tests_changed"):
        result.append("protected_tests_changed")
    if check.get("test_report_parse_ok") is False:
        result.append("report_unparseable")
    if check.get("behavioral") is False and check.get("kind") != "syntax":
        result.append("no_behavioral_tests")
    exception_types = {str(item.get("exception_type") or "") for item in failures}
    if any(name.endswith(("SyntaxError", "IndentationError", "TabError")) for name in exception_types):
        result.append("syntax_error")
    if any(name.endswith(("ImportError", "ModuleNotFoundError")) for name in exception_types):
        result.append("import_error")
    if not report.get("tests") and not failures and not report.get("collection_error") \
            and check.get("kind") != "syntax":
        result.append("no_structured_test_evidence")
    return result


def _categories(report: Mapping[str, Any], failures: list[dict[str, Any]],
                anomalies: list[str], new_signatures: list[str],
                resolved_signatures: list[str], persistent_signatures: list[str],
                target: Mapping[str, Any], regression: Mapping[str, Any],
                has_previous: bool) -> list[str]:
    status = str(report.get("status") or "unknown")
    result: list[str] = []
    if status == "passed":
        return (["passed"] if target.get("complete") and regression.get("complete")
                else ["coverage_incomplete"])
    if "timeout" in anomalies:
        result.append("execution_timeout")
    if "collection_failure" in anomalies or "report_unparseable" in anomalies:
        result.append("collection_or_tool_failure")
    if "syntax_error" in anomalies or "import_error" in anomalies:
        result.append("syntax_or_import_error")
    if regression.get("failing") and new_signatures and target.get("passed_count"):
        result.append("new_regression")
    if resolved_signatures and failures and has_previous:
        result.append("partial_target_progress")
    if target.get("complete") and regression.get("failing"):
        result.append("target_passed_regression_failed")
    if persistent_signatures:
        result.append("unresolved_failures")
    elif failures and not resolved_signatures:
        result.append("unresolved_failures")
    if failures and new_signatures and has_previous and "new_regression" not in result:
        result.append("new_failures")
    if not result and status not in {"passed", "failed", "error"}:
        result.append("insufficient_evidence")
    return list(dict.fromkeys(result))


@dataclass
class RepairFeedback:
    """A bounded, runtime-generated view of one real test observation."""

    feedback_id: str
    attempt_id: str | None
    attempt_status: str | None
    diagnosis_id: str | None
    candidate_revision: str
    base_revision: str | None
    test_run_id: str | None
    report_status: str
    report_digest: str | None
    failure_test_ids: list[str]
    failure_signatures: list[str]
    failures: list[dict[str, Any]]
    new_failure_signatures: list[str]
    resolved_failure_signatures: list[str]
    persistent_failure_signatures: list[str]
    new_failure_test_ids: list[str]
    resolved_failure_test_ids: list[str]
    target_coverage: dict[str, Any]
    regression_coverage: dict[str, Any]
    anomalies: list[str]
    categories: list[str]
    diff: str
    patch_digest: str | None
    changed_files: list[str]
    checkpoint_id: str | None
    budget: dict[str, Any]
    progress: dict[str, Any]
    termination: dict[str, Any]
    created_at: str
    no_progress_streak: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "feedback_id": self.feedback_id,
            "attempt_id": self.attempt_id,
            "attempt_status": self.attempt_status,
            "diagnosis_id": self.diagnosis_id,
            "candidate_revision": self.candidate_revision,
            "base_revision": self.base_revision,
            "test_run_id": self.test_run_id,
            "report_status": self.report_status,
            "report_digest": self.report_digest,
            "failure_test_ids": list(self.failure_test_ids),
            "failure_signatures": list(self.failure_signatures),
            "failures": [dict(item) for item in self.failures],
            "new_failure_signatures": list(self.new_failure_signatures),
            "resolved_failure_signatures": list(self.resolved_failure_signatures),
            "persistent_failure_signatures": list(self.persistent_failure_signatures),
            "new_failure_test_ids": list(self.new_failure_test_ids),
            "resolved_failure_test_ids": list(self.resolved_failure_test_ids),
            "target_coverage": dict(self.target_coverage),
            "regression_coverage": dict(self.regression_coverage),
            "anomalies": list(self.anomalies),
            "categories": list(self.categories),
            "diff": self.diff,
            "patch_digest": self.patch_digest,
            "changed_files": list(self.changed_files),
            "checkpoint_id": self.checkpoint_id,
            "budget": dict(self.budget),
            "progress": dict(self.progress),
            "termination": dict(self.termination),
            "created_at": self.created_at,
            "no_progress_streak": self.no_progress_streak,
        }

    def compact(self) -> dict[str, Any]:
        """Small enough for every agent context without dropping decisions."""
        def compact_coverage(value: dict[str, Any]) -> dict[str, Any]:
            return {key: value[key] for key in
                    ("passed", "failing", "missing", "covered_count", "passed_count", "complete")}
        return {
            "feedback_id": self.feedback_id,
            "attempt_id": self.attempt_id,
            "attempt_status": self.attempt_status,
            "candidate_revision": self.candidate_revision,
            "test_run_id": self.test_run_id,
            "report_status": self.report_status,
            "failure_test_ids": list(self.failure_test_ids),
            "failure_signatures": list(self.failure_signatures),
            "new_failure_signatures": list(self.new_failure_signatures),
            "resolved_failure_signatures": list(self.resolved_failure_signatures),
            "persistent_failure_signatures": list(self.persistent_failure_signatures),
            "target_coverage": compact_coverage(self.target_coverage),
            "regression_coverage": compact_coverage(self.regression_coverage),
            "anomalies": list(self.anomalies),
            "categories": list(self.categories),
            "changed_files": list(self.changed_files),
            "patch_digest": self.patch_digest,
            "checkpoint_id": self.checkpoint_id,
            "budget": dict(self.budget),
            "progress": dict(self.progress),
            "termination": dict(self.termination),
            "no_progress_streak": self.no_progress_streak,
        }


@dataclass
class RepairStrategyDecision:
    decision_id: str
    attempt_id: str | None
    candidate_revision: str
    decision: str
    reason: str
    evidence_ids: list[str]
    plan_version: int | None
    failure_categories: list[str]
    failure_signatures: list[str]
    status: str
    created_at: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "attempt_id": self.attempt_id,
            "candidate_revision": self.candidate_revision,
            "decision": self.decision,
            "reason": self.reason,
            "evidence_ids": list(self.evidence_ids),
            "plan_version": self.plan_version,
            "failure_categories": list(self.failure_categories),
            "failure_signatures": list(self.failure_signatures),
            "status": self.status,
            "created_at": self.created_at,
            "detail": dict(self.detail),
        }


class RepairFeedbackController:
    """Run-scoped feedback history, progress detection and strategy validation."""

    def __init__(self, contract: RepairContract, *,
                 max_no_progress: int = 2) -> None:
        if not isinstance(contract, RepairContract):
            raise ValueError("RepairFeedbackController requires a RepairContract")
        if not isinstance(max_no_progress, int) or max_no_progress < 1:
            raise ValueError("max_no_progress must be a positive integer")
        self.contract = contract
        self.max_no_progress = max_no_progress
        self.feedback: list[RepairFeedback] = []
        self.decisions: list[RepairStrategyDecision] = []
        self.termination: dict[str, Any] | None = None
        self._feedback_counter = 0
        self._decision_counter = 0
        # Repeated-failure detection is attempt-scoped: re-running the restored
        # baseline after rollback is an observation, not a new repair attempt.
        self._failed_attempt_signatures: list[frozenset[str]] = []
        self._attempt_streak = 0

    # --------------------------------------------------------------- feedback
    def latest(self) -> RepairFeedback | None:
        return self.feedback[-1] if self.feedback else None

    def observe_test_result(self, *,
                            attempt: Mapping[str, Any] | None,
                            check: Mapping[str, Any],
                            checkpoint: Mapping[str, Any] | None,
                            diff: Mapping[str, Any] | None,
                            budget: Mapping[str, Any]) -> RepairFeedback:
        """Build feedback only from a real run_check result and workspace state."""
        report = check.get("test_report") if isinstance(check.get("test_report"), Mapping) else {}
        failures = [_compact_failure(item) for item in _report_failures(report)]
        tests = _report_tests(report)
        signatures = sorted({str(item.get("failure_signature"))
                             for item in failures if item.get("failure_signature")})
        test_ids = sorted({str(item.get("test_id")) for item in failures if item.get("test_id")})
        previous = self.latest()
        previous_signatures = set(previous.failure_signatures) if previous else set()
        previous_tests = set(previous.failure_test_ids) if previous else set()
        current_signatures = set(signatures)
        new_signatures = sorted(current_signatures - previous_signatures)
        resolved_signatures = sorted(previous_signatures - current_signatures)
        persistent_signatures = sorted(current_signatures & previous_signatures)
        new_tests = sorted(set(test_ids) - previous_tests)
        resolved_tests = sorted(previous_tests - set(test_ids))
        anomalies = _anomalies(check, report, failures)
        target = _coverage(self.contract.target_tests, tests)
        regression = _coverage(self.contract.regression_tests, tests)
        categories = _categories(report, failures, anomalies, new_signatures,
                                 resolved_signatures, persistent_signatures, target, regression,
                                 has_previous=previous is not None)
        revision = str(check.get("revision_after") or check.get("revision")
                       or (attempt or {}).get("candidate_revision") or "")
        attempt_data = dict(attempt) if attempt else {}
        prior_covered = 0
        if previous:
            prior_covered = (previous.target_coverage.get("covered_count", 0)
                             + previous.regression_coverage.get("covered_count", 0))
        current_covered = target["covered_count"] + regression["covered_count"]
        coverage_improved = bool(previous) and current_covered > prior_covered
        failure_count_decreased = bool(previous) and len(failures) < len(previous.failures)
        # A revision change alone is not progress.  At least one failure must
        # resolve, disappear, or be replaced by more covered selectors.
        progressed = bool(previous) and (
            bool(resolved_signatures) or bool(resolved_tests)
            or failure_count_decreased or coverage_improved
        )
        if report.get("status") == "passed":
            no_progress_streak = 0
            self._attempt_streak = 0
        elif (attempt_data.get("attempt_id")
              and attempt_data.get("status") == "failed"):
            current = frozenset(signatures)
            if any(previous_set == current
                   for previous_set in self._failed_attempt_signatures):
                self._attempt_streak += 1
            else:
                self._attempt_streak = 1
            self._failed_attempt_signatures.append(current)
            no_progress_streak = self._attempt_streak
        else:
            # Baseline observations and post-rollback re-runs are not attempts.
            no_progress_streak = 0
        termination = self._termination(report, budget, no_progress_streak)
        if termination.get("required") and self.termination is None:
            self.termination = termination
        self._feedback_counter += 1
        feedback = RepairFeedback(
            feedback_id=f"rf{self._feedback_counter}",
            attempt_id=attempt_data.get("attempt_id"),
            attempt_status=attempt_data.get("status"),
            diagnosis_id=attempt_data.get("diagnosis_id"),
            candidate_revision=revision,
            base_revision=attempt_data.get("base_revision"),
            test_run_id=check.get("evidence_id"),
            report_status=str(report.get("status") or "unknown"),
            report_digest=report.get("output_digest"),
            failure_test_ids=test_ids,
            failure_signatures=signatures,
            failures=failures,
            new_failure_signatures=new_signatures,
            resolved_failure_signatures=resolved_signatures,
            persistent_failure_signatures=persistent_signatures,
            new_failure_test_ids=new_tests,
            resolved_failure_test_ids=resolved_tests,
            target_coverage=target,
            regression_coverage=regression,
            anomalies=anomalies,
            categories=categories,
            diff=str((diff or {}).get("diff") or "")[:6000],
            patch_digest=(diff or {}).get("patch_digest"),
            changed_files=list((diff or {}).get("files") or []),
            checkpoint_id=(checkpoint or {}).get("checkpoint_id") or attempt_data.get("checkpoint_id"),
            budget=dict(budget),
            progress={
                "progressed": progressed,
                "reason": ("test report passed" if report.get("status") == "passed" else
                           "resolved failures or increased selector coverage" if progressed else
                           "no resolved failure and no increased selector coverage"),
                "revision_changed": bool(previous) and previous.candidate_revision != revision,
                "resolved_failure_count": len(resolved_signatures),
                "new_failure_count": len(new_signatures),
                "persistent_failure_count": len(persistent_signatures),
                "failure_count_before": len(previous.failures) if previous else None,
                "failure_count_after": len(failures),
                "coverage_before": prior_covered if previous else None,
                "coverage_after": current_covered,
            },
            termination=termination,
            created_at=_now(),
            no_progress_streak=no_progress_streak,
        )
        self.feedback.append(feedback)
        return feedback

    def _termination(self, report: Mapping[str, Any],
                     budget: Mapping[str, Any], streak: int) -> dict[str, Any]:
        if report.get("status") == "passed":
            return {"required": False, "reason": None, "detail": None}
        if streak >= self.max_no_progress:
            return {
                "required": True,
                "reason": "repeated_failure_no_progress",
                "detail": {
                    "no_progress_streak": streak,
                    "max_no_progress": self.max_no_progress,
                    "message": "The same failure signatures persisted without resolved failures or selector coverage progress",
                },
            }
        attempts_used = int(budget.get("attempts_used") or 0)
        max_attempts = int(budget.get("max_attempts") or self.contract.max_attempts)
        if attempts_used >= max_attempts:
            return {
                "required": True,
                "reason": "max_attempts_exhausted",
                "detail": {"attempts_used": attempts_used, "max_attempts": max_attempts},
            }
        max_runs = budget.get("max_test_runs")
        runs = int(budget.get("test_runs_used") or 0)
        if isinstance(max_runs, int) and runs >= max_runs:
            return {
                "required": True,
                "reason": "test_budget_exhausted",
                "detail": {"test_runs_used": runs, "max_test_runs": max_runs},
            }
        max_seconds = budget.get("max_test_seconds")
        used_seconds = float(budget.get("test_seconds_used") or 0)
        if isinstance(max_seconds, (int, float)) and used_seconds >= max_seconds:
            return {
                "required": True,
                "reason": "time_budget_exhausted",
                "detail": {"test_seconds_used": round(used_seconds, 3),
                           "max_test_seconds": max_seconds},
            }
        return {"required": False, "reason": None, "detail": None}

    # --------------------------------------------------------------- strategy
    def record_strategy(self, *, decision: str, reason: str,
                        evidence_ids: Iterable[str],
                        plan_version: int | None,
                        attempt: Mapping[str, Any] | None,
                        diagnosis: Mapping[str, Any] | None,
                        current_revision: str,
                        budget: Mapping[str, Any]) -> RepairStrategyDecision:
        """Validate a model-selected strategy against runtime state."""
        reason = reason.strip()
        if decision not in STRATEGY_DECISIONS:
            self._deny("invalid_repair_strategy", f"Unknown repair strategy: {decision}")
        if not reason:
            self._deny("strategy_reason_required", "A repair strategy needs a concrete reason")
        if self.termination and decision != "terminate":
            self._deny(
                str(self.termination.get("reason") or "repair_stopped"),
                "The repair loop has reached a deterministic stop condition; terminate or report blocked",
                termination=self.termination,
            )
        latest = self.latest()
        attempt_data = dict(attempt) if attempt else {}
        decision_key = (decision, reason, attempt_data.get("attempt_id"), current_revision,
                        plan_version)
        if any((item.decision, item.reason, item.attempt_id, item.candidate_revision,
                item.plan_version) == decision_key for item in self.decisions):
            self._deny("duplicate_repair_strategy",
                       "The same strategy has already been recorded for this attempt and revision")
        if decision == "rollback_and_retry":
            if not attempt_data:
                self._deny("no_active_attempt", "Rollback strategy requires an active attempt")
            if attempt_data.get("status") not in _ROLLBACKABLE:
                self._deny("attempt_not_rollbackable",
                           "The active attempt cannot be rolled back",
                           attempt_status=attempt_data.get("status"))
            if not attempt_data.get("checkpoint_id"):
                self._deny("checkpoint_missing", "The attempt has no checkpoint")
            if int(budget.get("attempts_used") or 0) >= int(
                    budget.get("max_attempts") or self.contract.max_attempts):
                self._deny("attempt_budget_exhausted",
                           "No attempt remains for rollback and retry",
                           budget=dict(budget))
            if int(budget.get("test_runs_used") or 0) >= int(
                    budget.get("max_test_runs") or 2 ** 31):
                self._deny("test_budget_exhausted",
                           "No test run remains for a retry", budget=dict(budget))
        elif decision == "revise_patch":
            if not attempt_data:
                self._deny("no_active_attempt", "Revise strategy requires an active attempt")
            if attempt_data.get("status") not in {"created", "editing"}:
                self._deny("attempt_not_writable",
                           "A failed or rolled-back attempt cannot be revised in place; roll it back",
                           attempt_status=attempt_data.get("status"))
            if not diagnosis or diagnosis.get("status") not in {"validated", "validated_degraded"}:
                self._deny("diagnosis_not_valid", "Revise strategy requires a validated diagnosis")
        elif decision == "update_plan" and plan_version is None:
            self._deny("plan_version_required", "update_plan strategy needs the current plan version")
        decision_record = RepairStrategyDecision(
            decision_id=f"s{len(self.decisions) + 1}",
            attempt_id=attempt_data.get("attempt_id"),
            candidate_revision=current_revision,
            decision=decision,
            reason=reason,
            evidence_ids=[str(item) for item in evidence_ids],
            plan_version=plan_version,
            failure_categories=list(latest.categories) if latest else [],
            failure_signatures=list(latest.failure_signatures) if latest else [],
            status="accepted",
            created_at=_now(),
            detail={"budget": dict(budget)},
        )
        self.decisions.append(decision_record)
        if decision == "terminate":
            self.termination = {
                "required": True,
                "reason": "agent_terminated",
                "detail": {"decision_id": decision_record.decision_id, "reason": reason},
            }
        return decision_record

    def _deny(self, reason: str, message: str, **detail: Any) -> None:
        raise RepairFeedbackError(reason, message, **detail)

    # ------------------------------------------------------------- summaries
    def continuation_blocked(self) -> dict[str, Any] | None:
        """Why a new attempt or continued repair is no longer legal."""
        latest = self.latest()
        if latest is None or latest.report_status == "passed":
            return None
        if self.termination and self.termination.get("required"):
            return dict(self.termination)
        if latest.no_progress_streak >= self.max_no_progress:
            return {
                "required": True,
                "reason": "repeated_failure_no_progress",
                "detail": {"no_progress_streak": latest.no_progress_streak},
            }
        return None

    def write_blocked(self) -> dict[str, Any] | None:
        """Stop new attempts without preventing an attempt that budget gates verify."""
        latest = self.latest()
        if latest is None or latest.report_status == "passed":
            return None
        reason = str((self.termination or {}).get("reason") or "")
        if reason in {"repeated_failure_no_progress", "max_attempts_exhausted",
                      "agent_terminated"}:
            return dict(self.termination)
        if latest.no_progress_streak >= self.max_no_progress:
            return {
                "required": True,
                "reason": "repeated_failure_no_progress",
                "detail": {"no_progress_streak": latest.no_progress_streak},
            }
        return None

    def coverage_complete(self) -> bool:
        latest = self.latest()
        if latest is None:
            return False
        return bool(latest.target_coverage.get("complete")
                    and latest.regression_coverage.get("complete"))

    def iteration_required(self) -> bool:
        """Whether the runtime still needs work before completion.

        A green report is not completion when the report does not cover every
        contracted target/regression selector.  ``finish`` rejects that state,
        so feedback must report it consistently instead of claiming no
        iteration is required.
        """
        latest = self.latest()
        if latest is None:
            return False
        if latest.report_status == "passed":
            return not self.coverage_complete()
        return self.continuation_blocked() is None

    def summary(self) -> dict[str, Any]:
        latest = self.latest()
        return {
            "latest": latest.to_dict() if latest else None,
            "latest_compact": latest.compact() if latest else None,
            "feedback_count": len(self.feedback),
            "decisions": [item.to_dict() for item in self.decisions],
            "termination": dict(self.termination) if self.termination else None,
            "iteration_required": self.iteration_required(),
            "continuation_blocked": self.continuation_blocked(),
            "write_blocked": self.write_blocked(),
            "max_no_progress": self.max_no_progress,
        }


class RepairFeedbackError(ValueError):
    """A strategy record was rejected by deterministic runtime checks."""

    def __init__(self, reason: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.detail = {"decision": "denied", "reason": reason, "message": message, **detail}
