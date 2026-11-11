"""Transactional SQLite repository for asynchronous repair tasks.

Only this layer writes the database.  It never receives model credentials and
redacts credential-like fields before storing task payloads or trace events.
The single-worker claim is an atomic conditional UPDATE on ``status='queued'``;
SQLite's write lock plus the rowcount check prevents two workers from owning the
same task.  SQLite is configured with WAL, foreign keys and a busy timeout.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Mapping
import uuid

from sqlalchemy import create_engine, event as sa_event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .models import Approval, Attempt, Base, Event, Run, Task, utcnow
from .redaction import redact_sensitive


class PersistenceError(RuntimeError):
    """Base error for task persistence."""


class TaskNotFound(PersistenceError):
    pass


class TaskConflict(PersistenceError):
    pass


class TaskInconsistent(PersistenceError):
    pass


class ProjectPathError(ValueError):
    """A project path is outside the configured controlled root."""


TASK_STATUSES = {
    "queued", "running", "cancelling", "cancelled", "completed", "needs_review",
    "blocked", "budget_exhausted", "failed", "timed_out", "interrupted",
    "inconsistent", "rejected", "approved", "applied",
}
TERMINAL_STATUSES = {
    "cancelled", "completed", "needs_review", "blocked", "budget_exhausted",
    "failed", "timed_out", "rejected", "applied",
}
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
REVISION_RE = re.compile(r"^[0-9a-f]{64}$")
PATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")

_MAX_EVENT_CHARS = 16_000
_MAX_RESULT_CHARS = 1_000_000


def _json(value: Any) -> str:
    return json.dumps(redact_sensitive(value), ensure_ascii=False, sort_keys=True,
                      default=str)


def _json_raw(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _bounded_json(value: Any, limit: int, *, redact: bool = True) -> str:
    text = _json(value) if redact else _json_raw(value)
    if len(text) <= limit:
        return text
    payload = {"truncated": True, "note": "payload exceeded persistence limit",
               "preview": text[: max(0, limit - 200)]}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> str:
    return utcnow()


def _validate_revision(value: Any, label: str = "revision") -> str:
    if not isinstance(value, str) or not REVISION_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-character lowercase SHA-256")
    return value


def _validate_task_id(value: Any) -> str:
    if not isinstance(value, str) or not TASK_ID_RE.fullmatch(value):
        raise ValueError("task_id must be a short filesystem-safe identifier")
    return value


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def project_id_for(path: str) -> str:
    return hashlib.sha256(str(Path(path).resolve()).encode("utf-8")).hexdigest()[:24]


class TaskRepository:
    """File-backed SQLite repository shared by the API and worker processes."""

    def __init__(self, db_path: str | Path) -> None:
        raw = str(db_path)
        if raw == ":memory:":
            url = "sqlite:///:memory:"
            self.db_path = raw
        else:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = (Path.cwd() / path).resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(path)
            url = "sqlite:///" + path.as_posix()
        self.engine = create_engine(
            url, future=True,
            connect_args={"check_same_thread": False, "timeout": 30})
        sa_event.listen(self.engine, "connect", self._configure_connection)
        Base.metadata.create_all(self.engine)
        self._migrate()
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

    def _migrate(self) -> None:
        """Add the event counter to databases created before Round 7.1.

        The project intentionally has no migration framework.  This additive
        change is safe to run on every startup and never rewrites existing rows
        except to initialize the counter from the current event maximum.
        """
        with self.engine.begin() as connection:
            columns = {
                row[1] for row in connection.exec_driver_sql(
                    "PRAGMA table_info(tasks)").fetchall()
            }
            if "next_event_sequence" in columns:
                return
            connection.exec_driver_sql(
                "ALTER TABLE tasks ADD COLUMN next_event_sequence INTEGER NOT NULL DEFAULT 0")
            connection.exec_driver_sql(
                "UPDATE tasks SET next_event_sequence = COALESCE("
                "(SELECT MAX(events.sequence) FROM events WHERE events.task_id = tasks.id), 0)")

    @staticmethod
    def _configure_connection(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()

    def close(self) -> None:
        self.engine.dispose()

    # ------------------------------------------------------------- serializers
    @staticmethod
    def _task_dict(task: Task, *, include_contract: bool = True) -> dict[str, Any]:
        result = {
            "task_id": task.id, "project_id": task.project_id,
            "project_path": task.project_path, "objective": task.objective,
            "engine": task.engine, "status": task.status,
            "recovery_state": task.recovery_state, "error": task.error,
            "timeout_seconds": task.timeout_seconds,
            "cancel_requested": bool(task.cancel_requested),
            "worker_id": task.worker_id, "lease_until": task.lease_until,
            "project_revision": task.project_revision,
            "current_run_id": task.current_run_id,
            "recovery_attempts": task.recovery_attempts,
            "progress": _loads(task.progress_json, {}),
            "created_at": task.created_at, "updated_at": task.updated_at,
        }
        if include_contract:
            result["contract"] = _loads(task.contract_json, None)
        return result

    @staticmethod
    def _run_dict(run: Run) -> dict[str, Any]:
        return {
            "run_id": run.id, "task_id": run.task_id, "status": run.status,
            "termination_reason": run.termination_reason, "error": run.error,
            "metrics": _loads(run.metrics_json, {}),
            "result": _loads(run.result_json, {}),
            "verification": _loads(run.verification_json, {}),
            "candidate_revision": run.candidate_revision,
            "project_revision": run.project_revision, "worker_id": run.worker_id,
            "started_at": run.started_at, "finished_at": run.finished_at,
        }

    @staticmethod
    def _attempt_dict(attempt: Attempt) -> dict[str, Any]:
        return {
            "attempt_id": attempt.attempt_key, "task_id": attempt.task_id,
            "run_id": attempt.run_id, "diagnosis_id": attempt.diagnosis_id,
            "candidate_revision": attempt.candidate_revision,
            "status": attempt.status, "edits": _loads(attempt.edits_json, []),
            "test_result": _loads(attempt.test_result_json, {}),
            "failure_reason": attempt.failure_reason,
            "checkpoint_id": attempt.checkpoint_id,
            "checkpoint_revision": attempt.checkpoint_revision,
            "patch_digest": attempt.patch_digest, "diff": attempt.diff,
            "started_at": attempt.started_at, "ended_at": attempt.ended_at,
        }

    @staticmethod
    def _approval_dict(approval: Approval) -> dict[str, Any]:
        patch = _loads(approval.patch_json, {})
        return {
            "approval_id": approval.id, "task_id": approval.task_id,
            "run_id": approval.run_id, "patch_id": approval.patch_id,
            "status": approval.status,
            "reviewer_verdict": approval.reviewer_verdict,
            "verification": _loads(approval.verification_json, {}),
            "candidate_revision": approval.candidate_revision,
            "source_fingerprints": _loads(approval.source_fingerprints_json, {}),
            "patch_digest": approval.patch_digest, "reason": approval.reason,
            "files": [item.get("file") for item in patch.get("changes", [])
                      if isinstance(item, Mapping)],
            "diff": patch.get("diff", ""),
            "patch": patch,
            "created_at": approval.created_at, "updated_at": approval.updated_at,
            "decided_at": approval.decided_at, "applied_at": approval.applied_at,
            "apply_result": _loads(approval.apply_result_json, {}),
        }

    @staticmethod
    def _event_dict(item: Event) -> dict[str, Any]:
        return {
            "sequence": item.sequence, "task_id": item.task_id,
            "run_id": item.run_id, "kind": item.kind, "role": item.role,
            "payload": _loads(item.payload_json, {}), "revision": item.revision,
            "created_at": item.created_at,
        }

    # --------------------------------------------------------------- tasks
    def create_task(self, *, task_id: str, project_id: str, project_path: str,
                    objective: str, engine: str, contract_json: str | None,
                    timeout_seconds: int, project_revision: str,
                    client_request_id: str | None = None) -> tuple[dict[str, Any], bool]:
        task_id = _validate_task_id(task_id)
        project_revision = _validate_revision(project_revision, "project_revision")
        try:
            with self.Session() as session, session.begin():
                if client_request_id:
                    existing = session.scalar(select(Task).where(
                        Task.client_request_id == client_request_id))
                    if existing is not None:
                        return self._task_dict(existing), True
                if session.get(Task, task_id) is not None:
                    raise TaskConflict(f"Task already exists: {task_id}")
                now = _now()
                task = Task(
                    id=task_id, project_id=project_id, project_path=project_path,
                    objective=objective, engine=engine, contract_json=contract_json,
                    status="queued", recovery_state="none", timeout_seconds=timeout_seconds,
                    client_request_id=client_request_id, project_revision=project_revision,
                    progress_json=json.dumps({"stage": "queued", "queued_at": now}),
                    created_at=now, updated_at=now)
                session.add(task)
                self._add_event(
                    session, task_id, None, "task_submitted", None,
                    {"objective": objective, "engine": engine,
                     "project_id": project_id, "timeout_seconds": timeout_seconds}, None)
                session.flush()
                return self._task_dict(task), False
        except IntegrityError as exc:
            # A concurrent request with the same idempotency key won the insert.
            with self.Session() as session:
                if client_request_id:
                    existing = session.scalar(select(Task).where(
                        Task.client_request_id == client_request_id))
                    if existing is not None:
                        return self._task_dict(existing), True
            raise TaskConflict(f"Task already exists: {task_id}") from exc

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self.Session() as session:
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            return self._task_dict(task)

    def task_exists(self, task_id: str) -> bool:
        with self.Session() as session:
            return session.get(Task, task_id) is not None

    def list_tasks(self, *, status: str | None = None, limit: int = 50,
                   offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        with self.Session() as session:
            condition = [Task.status == status] if status else []
            total = session.scalar(select(func.count()).select_from(Task)
                                   .where(*condition)) or 0
            rows = session.scalars(
                select(Task).where(*condition).order_by(Task.created_at.desc())
                .limit(limit).offset(offset)).all()
            return [self._task_dict(item, include_contract=False) for item in rows], int(total)

    def update_task(self, task_id: str, **values: Any) -> dict[str, Any]:
        allowed = {"status", "recovery_state", "error", "progress_json",
                   "cancel_requested", "worker_id", "lease_until",
                   "current_run_id", "recovery_attempts"}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"Unsupported task fields: {sorted(unknown)}")
        with self.Session() as session, session.begin():
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            for key, value in values.items():
                setattr(task, key, value)
            task.updated_at = _now()
            session.flush()
            return self._task_dict(task)

    # --------------------------------------------------------------- worker
    def claim_next(self, worker_id: str, lease_seconds: int = 60) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be nonempty")
        now = _now()
        lease = datetime.fromtimestamp(
            datetime.now(timezone.utc).timestamp() + lease_seconds,
            tz=timezone.utc).isoformat()
        with self.Session() as session, session.begin():
            candidate = session.scalar(
                select(Task.id).where(Task.status == "queued",
                                      Task.cancel_requested.is_(False))
                .order_by(Task.created_at.asc()).limit(1))
            if candidate is None:
                return None
            result = session.execute(
                update(Task).where(Task.id == candidate, Task.status == "queued")
                .values(status="running", worker_id=worker_id, lease_until=lease,
                        updated_at=now))
            if result.rowcount != 1:
                return None
            task = session.get(Task, candidate)
            run_id = f"run_{uuid.uuid4().hex}"
            run = Run(id=run_id, task_id=task.id, status="running",
                      project_revision=task.project_revision, worker_id=worker_id,
                      started_at=now)
            session.add(run)
            task.current_run_id = run_id
            task.error = None
            task.progress_json = json.dumps({
                "stage": "running", "started_at": now, "run_id": run_id,
                "timeout_seconds": task.timeout_seconds})
            self._add_event(session, task.id, run_id, "run_started", None,
                            {"worker_id": worker_id, "timeout_seconds": task.timeout_seconds},
                            None)
            session.flush()
            return self._task_dict(task), self._run_dict(run)

    def renew_lease(self, task_id: str, worker_id: str, lease_seconds: int = 60) -> bool:
        lease = datetime.fromtimestamp(
            datetime.now(timezone.utc).timestamp() + lease_seconds,
            tz=timezone.utc).isoformat()
        with self.Session() as session, session.begin():
            result = session.execute(
                update(Task).where(Task.id == task_id, Task.worker_id == worker_id,
                                   Task.status.in_(("running", "cancelling")))
                .values(lease_until=lease, updated_at=_now()))
            return result.rowcount == 1

    def finish_run(self, task_id: str, run_id: str, result: Mapping[str, Any], *,
                   status: str | None = None, error: str | None = None,
                   timed_out: bool = False) -> dict[str, Any]:
        result = dict(result or {})
        final_status = status or str(result.get("status") or "failed")
        if final_status not in TASK_STATUSES:
            final_status = "failed"
            error = error or f"Unsupported executor status: {result.get('status')!r}"
        if timed_out:
            final_status = "timed_out"
        now = _now()
        with self.Session() as session, session.begin():
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            run = session.get(Run, run_id)
            if run is None or run.task_id != task_id:
                raise TaskConflict("Run does not belong to this task")
            if run.status != "running":
                raise TaskConflict(f"Run {run_id} is already finished with status {run.status!r}")
            verification = result.get("verification")
            verification = dict(verification) if isinstance(verification, Mapping) else {}
            patch = result.get("pending_patch")
            patch = dict(patch) if isinstance(patch, Mapping) else None
            candidate_revision = (
                verification.get("revision")
                or (patch or {}).get("candidate_revision"))
            if isinstance(candidate_revision, str) and not REVISION_RE.fullmatch(candidate_revision):
                candidate_revision = None
            stored_result = self._compact_result(result)
            metrics = result.get("metrics")
            metrics = dict(metrics) if isinstance(metrics, Mapping) else {}
            run.status = final_status
            run.termination_reason = (str(metrics.get("termination_reason"))
                                      if metrics.get("termination_reason") else None)
            run.error = error
            run.metrics_json = _bounded_json(metrics, 200_000)
            run.result_json = _bounded_json(stored_result, _MAX_RESULT_CHARS)
            run.verification_json = _bounded_json(verification, 500_000)
            run.candidate_revision = candidate_revision
            run.finished_at = now
            task.status = final_status
            task.error = error
            task.worker_id = None
            task.lease_until = None
            task.recovery_state = "none"
            task.updated_at = now
            started = _parse_time(run.started_at)
            elapsed = (datetime.now(timezone.utc) - started).total_seconds() if started else None
            await_review = (patch is not None and final_status in {"completed", "needs_review"}
                            and patch.get("applicable", True) is not False)
            task.progress_json = json.dumps({
                "stage": "awaiting_review" if await_review else "finished",
                "finished_at": now, "elapsed_seconds": elapsed,
                "status": final_status})
            if patch is not None:
                self._record_patch(session, task, run, patch, verification,
                                   final_status)
            self._record_attempts(session, task_id, run_id, verification)
            repair_events = (verification.get("repair") or {}).get("events") \
                if isinstance(verification.get("repair"), Mapping) else None
            if isinstance(repair_events, list):
                self._append_events(session, task_id, run_id, "repair_event",
                                    repair_events, limit=1000)
            trace = result.get("agent_trace")
            if isinstance(trace, list):
                self._append_trace(session, task_id, run_id, trace, limit=2000)
            self._add_event(session, task_id, run_id, "run_finished", None,
                            {"status": final_status, "error": error,
                             "candidate_revision": candidate_revision,
                             "pending_patch_id": (patch or {}).get("patch_id")}, candidate_revision)
            session.flush()
            return self._task_dict(task)

    @staticmethod
    def _compact_result(result: Mapping[str, Any]) -> dict[str, Any]:
        stored = dict(result)
        patch = stored.pop("pending_patch", None)
        if isinstance(patch, Mapping):
            stored["pending_patch_id"] = patch.get("patch_id")
        stored.pop("agent_trace", None)
        verification = stored.get("verification")
        if isinstance(verification, Mapping):
            verification = dict(verification)
            verification.pop("checks", None)
            current = verification.get("current_checks")
            if isinstance(current, list):
                verification["current_checks"] = [
                    {key: item.get(key) for key in
                     ("kind", "target", "success", "behavioral", "evidence_id",
                      "revision", "tests_run", "test_report")
                     if key in item}
                    for item in current if isinstance(item, Mapping)]
            repair = verification.get("repair")
            if isinstance(repair, Mapping):
                repair = dict(repair)
                repair.pop("events", None)
                verification["repair"] = repair
            stored["verification"] = verification
        evidence = stored.get("evidence")
        if isinstance(evidence, list) and len(evidence) > 200:
            stored["evidence"] = evidence[:200]
            stored["evidence_truncated"] = True
        return stored

    def _record_attempts(self, session: Session, task_id: str, run_id: str,
                         verification: Mapping[str, Any]) -> None:
        repair = verification.get("repair")
        if not isinstance(repair, Mapping):
            return
        attempts = repair.get("attempts")
        if not isinstance(attempts, list):
            return
        for item in attempts:
            if not isinstance(item, Mapping):
                continue
            key = item.get("attempt_id")
            if not isinstance(key, str) or not key:
                continue
            row = session.scalar(select(Attempt).where(
                Attempt.run_id == run_id, Attempt.attempt_key == key))
            if row is None:
                row = Attempt(task_id=task_id, run_id=run_id, attempt_key=key)
                session.add(row)
            row.diagnosis_id = item.get("diagnosis_id")
            row.candidate_revision = item.get("candidate_revision")
            row.status = str(item.get("status") or "unknown")
            row.edits_json = _bounded_json(item.get("edits", []), 100_000)
            row.test_result_json = _bounded_json({
                "test_run_ids": item.get("test_run_ids", []),
                "failure_signatures": item.get("failure_signatures", []),
                "covered_selectors": item.get("covered_selectors", []),
            }, 100_000)
            row.failure_reason = item.get("failure_reason")
            row.checkpoint_id = item.get("checkpoint_id")
            row.checkpoint_revision = item.get("checkpoint_revision")
            row.patch_digest = item.get("patch_digest")
            row.diff = str(item.get("diff") or "")[:200_000]
            row.started_at = item.get("started_at")
            row.ended_at = item.get("ended_at")

    def _record_patch(self, session: Session, task: Task, run: Run,
                      patch: Mapping[str, Any],
                      verification: Mapping[str, Any],
                      final_status: str) -> None:
        patch_id = patch.get("patch_id")
        if not isinstance(patch_id, str) or not PATCH_ID_RE.fullmatch(patch_id):
            raise TaskConflict("Executor returned a pending patch without a valid patch_id")
        candidate = patch.get("candidate_revision")
        if not isinstance(candidate, str) or not REVISION_RE.fullmatch(candidate):
            raise TaskConflict("Pending patch has no valid candidate revision")
        source = patch.get("source_fingerprints")
        if not isinstance(source, Mapping):
            raise TaskConflict("Pending patch has no source fingerprints")
        verified_revision = verification.get("revision")
        if (isinstance(verified_revision, str) and REVISION_RE.fullmatch(verified_revision)
                and verified_revision != candidate):
            raise TaskConflict(
                "Verification revision does not match the candidate patch revision")
        raw_patch = json.dumps(patch, ensure_ascii=False, sort_keys=True)
        existing = session.scalar(select(Approval).where(Approval.patch_id == patch_id))
        if existing is not None and existing.task_id != task.id:
            raise TaskConflict("Patch ID belongs to another task")
        verification_payload = {
            "independent_review": verification.get("independent_review"),
            "candidate_scope": verification.get("candidate_scope"),
            "protected_tests_changed": verification.get("protected_tests_changed"),
            "test_execution_backend": verification.get("test_execution_backend"),
            "os_sandbox": verification.get("os_sandbox"),
        }
        applicable = (final_status in {"completed", "needs_review"}
                      and patch.get("applicable", True) is not False)
        approval_status = "pending" if applicable else "not_applicable"
        if existing is None:
            approval = Approval(
                task_id=task.id, run_id=run.id, patch_id=patch_id,
                status=approval_status,
                reviewer_verdict=("approved" if verification.get("independent_review") else "none"),
                verification_json=_bounded_json(verification_payload, 200_000),
                patch_json=raw_patch, candidate_revision=candidate,
                source_fingerprints_json=_json_raw(source),
                patch_digest=_sha256_text(raw_patch),
                created_at=_now(), updated_at=_now())
            session.add(approval)
        elif existing.status in {"pending", "approved", "not_applicable"}:
            if existing.status != "approved":
                existing.status = approval_status
            existing.run_id = run.id
            existing.candidate_revision = candidate
            existing.source_fingerprints_json = _json_raw(source)
            existing.patch_digest = _sha256_text(raw_patch)
            existing.verification_json = _bounded_json(verification_payload, 200_000)
            existing.patch_json = raw_patch
            existing.updated_at = _now()

    # --------------------------------------------------------------- events
    def _reserve_sequences(self, session: Session, task_id: str, count: int) -> int:
        """Reserve a contiguous event range with one atomic row update.

        SQLite serializes the UPDATE, so concurrent cancel/trace appends cannot
        read the same maximum and collide on ``(task_id, sequence)``.
        """
        result = session.execute(
            update(Task).where(Task.id == task_id)
            .values(next_event_sequence=Task.next_event_sequence + count))
        if result.rowcount != 1:
            raise TaskNotFound(f"Task not found: {task_id}")
        value = session.scalar(select(Task.next_event_sequence)
                               .where(Task.id == task_id))
        return int(value or count) - count + 1

    def _add_event(self, session: Session, task_id: str, run_id: str | None,
                   kind: str, role: str | None, payload: Mapping[str, Any] | None,
                   revision: str | None) -> None:
        session.add(Event(
            task_id=task_id, run_id=run_id,
            sequence=self._reserve_sequences(session, task_id, 1),
            kind=str(kind)[:64], role=(str(role)[:32] if role else None),
            payload_json=_bounded_json(payload or {}, _MAX_EVENT_CHARS)[: _MAX_EVENT_CHARS],
            revision=revision, created_at=_now()))

    def _append_events(self, session: Session, task_id: str, run_id: str | None,
                       default_kind: str, events: Iterable[Any], *,
                       limit: int = 2000) -> None:
        items = list(events)[:limit]
        if not items:
            return
        sequence = self._reserve_sequences(session, task_id, len(items))
        for item in items:
            if isinstance(item, Mapping):
                kind = item.get("step") or item.get("event") or default_kind
                detail = item.get("detail")
                if not isinstance(detail, Mapping):
                    detail = {key: value for key, value in item.items()
                              if key not in {"step", "event", "detail"}}
                role = detail.get("role") if isinstance(detail, Mapping) else None
                revision = detail.get("revision") if isinstance(detail, Mapping) else None
            else:
                kind, detail, role, revision = default_kind, {"value": item}, None, None
            session.add(Event(
                task_id=task_id, run_id=run_id, sequence=sequence,
                kind=str(kind)[:64], role=(str(role)[:32] if role else None),
                payload_json=_bounded_json(detail, _MAX_EVENT_CHARS)[: _MAX_EVENT_CHARS],
                revision=(revision if isinstance(revision, str) else None),
                created_at=_now()))
            sequence += 1

    def _append_trace(self, session: Session, task_id: str, run_id: str,
                      trace: Iterable[Any], *, limit: int = 2000) -> None:
        items = list(trace)[:limit]
        if not items:
            return
        sequence = self._reserve_sequences(session, task_id, len(items))
        for item in items:
            if not isinstance(item, Mapping):
                kind, detail = "agent_trace", {"value": item}
            else:
                kind = str(item.get("step") or "agent_trace")
                detail = item.get("detail")
                if not isinstance(detail, Mapping):
                    detail = {}
            role = detail.get("role") if isinstance(detail, Mapping) else None
            revision = detail.get("revision") if isinstance(detail, Mapping) else None
            session.add(Event(
                task_id=task_id, run_id=run_id, sequence=sequence,
                kind=kind[:64], role=(str(role)[:32] if role else None),
                payload_json=_bounded_json(detail, _MAX_EVENT_CHARS)[: _MAX_EVENT_CHARS],
                revision=(revision if isinstance(revision, str) else None),
                created_at=_now()))
            sequence += 1

    def append_lifecycle_event(self, task_id: str, run_id: str | None,
                               kind: str, payload: Mapping[str, Any] | None = None,
                               *, role: str | None = None) -> None:
        with self.Session() as session, session.begin():
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            self._add_event(session, task_id, run_id, kind, role, payload, None)

    def list_events(self, task_id: str, *, after: int = 0, limit: int = 200,
                    before: int | None = None) -> list[dict[str, Any]]:
        """Read a bounded event window in ascending sequence order.

        ``after`` is the SSE/incremental cursor.  ``before`` selects the newest
        events below a sequence and is intended for paginating a long stored
        trace backwards; returned events are still ordered ascending.
        """
        limit = max(1, min(int(limit), 1000))
        after = max(0, int(after))
        with self.Session() as session:
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            statement = select(Event).where(Event.task_id == task_id,
                                            Event.sequence > after)
            if before is not None:
                statement = statement.where(Event.sequence < int(before))
                rows = session.scalars(
                    statement.order_by(Event.sequence.desc()).limit(limit)).all()
                rows = list(reversed(rows))
            else:
                rows = session.scalars(
                    statement.order_by(Event.sequence.asc()).limit(limit)).all()
            return [self._event_dict(item) for item in rows]

    def latest_event_sequence(self, task_id: str) -> int:
        """Return the newest persisted event sequence for a task.

        ``list_events(limit=1)`` is chronological and would return the oldest
        row.  The Web UI needs the true high-water mark so it can load the latest
        page from SQLite and open SSE *after* history instead of replaying the
        whole trace as live events.
        """
        with self.Session() as session:
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            value = session.scalar(select(func.max(Event.sequence)).where(
                Event.task_id == task_id))
            return int(value or 0)

    # --------------------------------------------------------------- queries
    def get_run(self, run_id: str) -> dict[str, Any]:
        with self.Session() as session:
            run = session.get(Run, run_id)
            if run is None:
                raise TaskNotFound(f"Run not found: {run_id}")
            return self._run_dict(run)

    def latest_run(self, task_id: str) -> dict[str, Any] | None:
        with self.Session() as session:
            run = session.scalar(
                select(Run).where(Run.task_id == task_id)
                .order_by(Run.started_at.desc()).limit(1))
            if run is None:
                return None
            return self._run_dict(run)

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        with self.Session() as session:
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            rows = session.scalars(
                select(Attempt).where(Attempt.task_id == task_id)
                .order_by(Attempt.id.asc())).all()
            return [self._attempt_dict(item) for item in rows]

    def get_approval(self, task_id: str, patch_id: str | None = None) -> dict[str, Any] | None:
        with self.Session() as session:
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            condition = [Approval.task_id == task_id]
            if patch_id:
                condition.append(Approval.patch_id == patch_id)
            approval = session.scalar(
                select(Approval).where(*condition).order_by(Approval.id.desc()).limit(1))
            return self._approval_dict(approval) if approval else None

    def list_approvals(self, task_id: str) -> list[dict[str, Any]]:
        with self.Session() as session:
            if session.get(Task, task_id) is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            rows = session.scalars(select(Approval).where(Approval.task_id == task_id)
                                   .order_by(Approval.id.asc())).all()
            return [self._approval_dict(item) for item in rows]

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        with self.Session() as session:
            rows = session.scalars(select(Approval).where(
                Approval.status.in_(("pending", "approved")))
                .order_by(Approval.id.asc())).all()
            return [self._approval_dict(item) for item in rows]

    def get_approval_by_patch(self, patch_id: str) -> dict[str, Any] | None:
        with self.Session() as session:
            approval = session.scalar(select(Approval).where(
                Approval.patch_id == patch_id))
            return self._approval_dict(approval) if approval else None

    # --------------------------------------------------------------- recovery
    def list_running_tasks(self) -> list[dict[str, Any]]:
        with self.Session() as session:
            rows = session.scalars(select(Task).where(
                Task.status.in_(("running", "cancelling")))).all()
            return [self._task_dict(item) for item in rows]

    def mark_recovered(self, task_id: str, *, status: str, recovery_state: str,
                       error: str | None = None, run_status: str | None = None,
                       reason: str | None = None) -> dict[str, Any]:
        now = _now()
        with self.Session() as session, session.begin():
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            task.status = status
            task.recovery_state = recovery_state
            task.error = error
            task.worker_id = None
            task.lease_until = None
            task.updated_at = now
            task.progress_json = json.dumps({
                "stage": "finished" if status in TERMINAL_STATUSES else "interrupted",
                "recovered_at": now, "recovery_state": recovery_state,
                "status": status})
            if task.current_run_id:
                run = session.get(Run, task.current_run_id)
                if run is not None:
                    run.status = run_status or status
                    run.error = error
                    run.finished_at = now
                    run.termination_reason = reason or run.termination_reason
            self._add_event(session, task_id, task.current_run_id, "task_recovered",
                            None, {"status": status, "recovery_state": recovery_state,
                                   "reason": reason or error}, None)
            session.flush()
            return self._task_dict(task)

    def requeue(self, task_id: str, *, reason: str) -> dict[str, Any]:
        now = _now()
        with self.Session() as session, session.begin():
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            task.status = "queued"
            task.recovery_state = "retry"
            task.error = None
            task.cancel_requested = False
            task.worker_id = None
            task.lease_until = None
            task.recovery_attempts = int(task.recovery_attempts or 0) + 1
            task.updated_at = now
            task.progress_json = json.dumps({
                "stage": "queued", "queued_at": now, "resumed": True,
                "reason": reason})
            self._add_event(session, task_id, None, "task_resumed", None,
                            {"reason": reason,
                             "recovery_attempts": task.recovery_attempts}, None)
            session.flush()
            return self._task_dict(task)

    # --------------------------------------------------------------- cancel
    def request_cancel(self, task_id: str) -> tuple[dict[str, Any], str]:
        with self.Session() as session, session.begin():
            task = session.get(Task, task_id)
            if task is None:
                raise TaskNotFound(f"Task not found: {task_id}")
            if task.status == "queued":
                task.status = "cancelled"
                task.cancel_requested = True
                task.updated_at = _now()
                task.progress_json = json.dumps({
                    "stage": "finished", "status": "cancelled",
                    "finished_at": _now()})
                self._add_event(session, task_id, None, "task_cancelled", None,
                                {"mode": "queued"}, None)
                session.flush()
                return self._task_dict(task), "cancelled"
            if task.status in {"running", "cancelling"}:
                task.status = "cancelling"
                task.cancel_requested = True
                task.updated_at = _now()
                self._add_event(session, task_id, task.current_run_id,
                                "cancel_requested", None, {}, None)
                session.flush()
                return self._task_dict(task), "requested"
            if task.status == "cancelled":
                return self._task_dict(task), "cancelled"
            raise TaskConflict(f"Task is already finished with status {task.status!r}")

    def is_cancel_requested(self, task_id: str) -> bool:
        with self.Session() as session:
            task = session.get(Task, task_id)
            return bool(task and task.cancel_requested)

    # --------------------------------------------------------------- approval
    def set_approval(self, task_id: str, patch_id: str, *, status: str,
                     reason: str | None = None,
                     apply_result: Mapping[str, Any] | None = None,
                     task_status: str | None = None,
                     recovery_state: str | None = None) -> dict[str, Any]:
        if status not in {"pending", "approved", "applied", "rejected",
                          "stale", "inconsistent", "not_applicable"}:
            raise ValueError("Unsupported approval status")
        now = _now()
        with self.Session() as session, session.begin():
            approval = session.scalar(select(Approval).where(
                Approval.task_id == task_id, Approval.patch_id == patch_id))
            if approval is None:
                raise TaskNotFound(f"Approval not found: {patch_id}")
            approval.status = status
            approval.reason = reason
            approval.updated_at = now
            if status in {"approved", "rejected", "applied", "stale", "inconsistent"}:
                approval.decided_at = approval.decided_at or now
            if status == "applied":
                approval.applied_at = now
            if apply_result is not None:
                approval.apply_result_json = _bounded_json(apply_result, 200_000)
            task = session.get(Task, task_id)
            if task is not None:
                if task_status:
                    task.status = task_status
                if recovery_state is not None:
                    task.recovery_state = recovery_state
                task.updated_at = now
                if status == "applied":
                    task.progress_json = json.dumps({
                        "stage": "finished", "status": "applied",
                        "applied_at": now})
            self._add_event(session, task_id, approval.run_id,
                            f"approval_{status}", None,
                            {"patch_id": patch_id, "reason": reason}, None)
            session.flush()
            return self._approval_dict(approval)

    def mark_approval_inconsistent(self, task_id: str, patch_id: str,
                                   reason: str) -> dict[str, Any]:
        return self.set_approval(task_id, patch_id, status="inconsistent",
                                 reason=reason, task_status="inconsistent",
                                 recovery_state="inconsistent")

    # --------------------------------------------------------------- stats
    def stats(self) -> dict[str, int]:
        with self.Session() as session:
            rows = session.execute(
                select(Task.status, func.count()).group_by(Task.status)).all()
            return {str(status): int(count) for status, count in rows}
