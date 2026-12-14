"""Single-worker execution and recovery for persisted repair tasks.

Task-level recovery is deliberately honest: an interrupted run is *not*
resumed at a model/tool checkpoint.  The candidate workspace is temporary and
has no durable provider conversation, so recovery either:
  * re-queues a task for a safe re-execution from the original project state
    when the project fingerprint is unchanged, or
  * marks the task ``inconsistent`` for manual handling when project/candidate
    state no longer matches its recorded evidence.
A crashed patch application is never treated as completed: if the project
already has the candidate bytes but the database has no applied record, the
approval enters ``inconsistent`` and requires manual review.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Callable, Mapping
import uuid

from ..config import Settings, load_settings
from ..persistence.repository import (
    ProjectPathError, TaskConflict, TaskInconsistent, TaskNotFound,
    TaskRepository, project_id_for,
)
from ..persistence.redaction import redact_sensitive
from .workspace import (
    StalePatchError, Workspace, WorkspaceError, _is_link, _revision,
    project_fingerprints, project_revision,
)


RETRYABLE_STATUSES = {"interrupted", "timed_out"}
APPLICABLE_APPROVAL_STATUSES = {"pending", "approved"}
SEALED_APPROVAL_STATUSES = {"applied", "rejected", "stale", "inconsistent"}

_PROJECT_MARKERS = (
    "pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
    "requirements.txt", "conftest.py", "manage.py",
)
_IGNORED_PROJECT_DIRECTORIES = {
    ".git", ".venv", "venv", "env", "__pycache__", "node_modules", "build",
    "dist", "site-packages", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".minidevagent", "docs", "evals", "eval-results", "scripts", "tests",
    "test", "config",
}
_TEST_DIRECTORY_NAMES = {"tests", "test", "testing", "__tests__"}


class TaskManagerError(RuntimeError):
    pass


class WorkerLockError(TaskManagerError):
    pass


class _WorkerLock:
    """One exclusive worker per task database, across processes.

    Recovery marks every ``running`` task as interrupted only after this lock
    is held, so a second live worker can never be mistaken for a crashed one.
    """

    def __init__(self, db_path: str) -> None:
        base = Path(db_path)
        self.path = base.with_name(base.name + ".worker.lock")
        self._handle = None
        self._locked = False

    def acquire(self, timeout: float = 10.0) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._locked = True
                self._handle = handle
                return
            except OSError as exc:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise WorkerLockError(
                        "Another task worker holds this database; run one worker per DB."
                    ) from exc
                time.sleep(0.05)

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if self._locked:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._locked = False
            handle.close()


class _Control:
    def __init__(self, timeout_seconds: int) -> None:
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.timed_out = False
        self.timeout_seconds = timeout_seconds
        self.deadline = time.monotonic() + timeout_seconds

    def timeout(self) -> None:
        with self.lock:
            self.timed_out = True
        self.cancel_event.set()

    def cancel(self) -> None:
        self.cancel_event.set()

    def is_timed_out(self) -> bool:
        with self.lock:
            return self.timed_out


TaskExecutor = Callable[[dict[str, Any], dict[str, Any], Callable[[], bool], float],
                        Mapping[str, Any]]


class HarnessTaskExecutor:
    """Adapt a :class:`HarnessRuntime` session to the durable task contract."""

    def __init__(self, harness: Any) -> None:
        self.harness = harness

    def __call__(self, task: dict[str, Any], run: dict[str, Any],
                 cancel_check: Callable[[], bool],
                 max_seconds: float) -> Mapping[str, Any]:
        from .repair_contract import RepairContract

        session_id = f"task-{task['task_id']}"
        contract = None
        if task.get("contract") is not None:
            # Older rows persisted the runtime-derived contract_id.  It is not
            # a client field, so strip it and verify it against the resealed
            # contract instead of accepting a stored value on trust.
            raw = dict(task["contract"])
            stored_id = raw.pop("contract_id", None)
            contract = RepairContract.from_mapping(raw)
            if stored_id is not None and stored_id != contract.contract_id:
                raise ValueError("Stored repair contract failed its integrity check")
        root = task["project_path"]
        self.harness.create_session(root, session_id)
        try:
            return self.harness.ask(
                session_id, task["objective"], engine=task["engine"],
                repair_contract=contract, max_seconds=max_seconds,
                cancel_check=cancel_check)
        finally:
            try:
                self.harness.close_session(session_id)
            except Exception:
                pass


def _contract_json(contract: Any) -> str | None:
    if contract is None:
        return None
    if hasattr(contract, "to_dict"):
        mapping = contract.to_dict()
    elif isinstance(contract, Mapping):
        mapping = dict(contract)
    else:
        raise ValueError("repair_contract must be a RepairContract or mapping")
    from .repair_contract import RepairContract
    provided_id = mapping.pop("contract_id", None)
    sealed = RepairContract.from_mapping(mapping)
    if provided_id is not None and provided_id != sealed.contract_id:
        raise ValueError("Repair contract failed its integrity check")
    stored = sealed.to_dict()
    # contract_id is derived at seal time, never a caller/persisted input.
    stored.pop("contract_id", None)
    return json.dumps(stored, ensure_ascii=False, sort_keys=True)


class TaskManager:
    """Persist, claim, execute, cancel, recover and deliver repair tasks."""

    def __init__(self, repository: TaskRepository, *, project_root: str | Path | None = None,
                 executor: TaskExecutor | None = None, harness: Any | None = None,
                 settings: Settings | None = None, poll_seconds: float | None = None,
                 lease_seconds: int | None = None, auto_resume: bool | None = None,
                 worker_id: str | None = None, start_worker: bool = True) -> None:
        self.repository = repository
        self.settings = settings or load_settings()
        root = project_root or self.settings.agent_project_root or str(Path.cwd())
        self.project_root = Path(root).expanduser().absolute().resolve(strict=True)
        if not self.project_root.is_dir():
            raise ValueError("AGENT_PROJECT_ROOT must be a directory")
        if executor is None:
            if harness is None:
                from .harness import HarnessRuntime
                harness = HarnessRuntime()
            executor = HarnessTaskExecutor(harness)
        self.executor = executor
        self.poll_seconds = (poll_seconds if poll_seconds is not None
                             else self.settings.agent_task_poll_seconds)
        self.lease_seconds = (lease_seconds if lease_seconds is not None
                              else self.settings.agent_task_lease_seconds)
        self.auto_resume = (self.settings.agent_task_auto_resume
                            if auto_resume is None else auto_resume)
        self.worker_id = worker_id or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}")
        self.start_worker = start_worker
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock: _WorkerLock | None = None
        self._controls: dict[str, _Control] = {}
        self._controls_guard = threading.Lock()
        self._started = False

    # --------------------------------------------------------------- paths
    def resolve_project_path(self, project_path: str) -> Path:
        if not isinstance(project_path, str) or not project_path.strip():
            raise ProjectPathError("project_path must be a nonempty relative or absolute path")
        if "\x00" in project_path:
            raise ProjectPathError("project_path contains a null byte")
        candidate = Path(project_path).expanduser()
        if not candidate.is_absolute():
            candidate = self.project_root / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ProjectPathError(f"Project path does not exist: {project_path}") from exc
        if _is_link(candidate.absolute()):
            raise ProjectPathError("Project root cannot be a symbolic link or junction")
        if not resolved.is_dir():
            raise ProjectPathError("Project path must be a directory")
        if not resolved.is_relative_to(self.project_root):
            raise ProjectPathError(
                f"Project path is outside AGENT_PROJECT_ROOT ({self.project_root})")
        return resolved

    # ------------------------------------------------------------- catalog
    @staticmethod
    def _directory_python_summary(directory: Path, *, entry_limit: int = 2000) -> dict[str, Any]:
        """Describe one project candidate without following links.

        The Web UI only chooses from this bounded catalog; it never receives a
        general host-filesystem browser.  Only direct Python-looking entries
        (plus one level inside common source/test folders) are counted.
        """
        markers = [name for name in _PROJECT_MARKERS if (directory / name).is_file()]
        python_files = 0
        test_files = 0
        seen = 0
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    seen += 1
                    if seen > entry_limit:
                        break
                    name = entry.name
                    try:
                        if entry.is_file(follow_symlinks=False) and name.endswith(".py"):
                            python_files += 1
                            if name.startswith("test_") or name.endswith("_test.py"):
                                test_files += 1
                        elif entry.is_dir(follow_symlinks=False) and name in {"src", *_TEST_DIRECTORY_NAMES}:
                            with os.scandir(entry.path) as children:
                                for child in children:
                                    if not child.name.endswith(".py"):
                                        continue
                                    if child.is_file(follow_symlinks=False):
                                        python_files += 1
                                        if (child.name.startswith("test_")
                                                or child.name.endswith("_test.py")):
                                            test_files += 1
                                    if python_files > entry_limit:
                                        break
                    except OSError:
                        continue
        except OSError:
            return {"python_files": 0, "test_files": 0, "markers": markers}
        return {"python_files": python_files, "test_files": test_files,
                "markers": markers}

    def list_projects(self, *, limit: int = 200) -> dict[str, Any]:
        """List controlled project candidates under AGENT_PROJECT_ROOT.

        Paths are relative to the controlled root.  The catalog is intentionally
        one level deep (plus the root itself), rejects symlink/junction entries,
        and never returns a general filesystem listing.
        """
        limit = max(1, min(int(limit), 500))
        candidates: list[tuple[str, Path]] = []
        root_summary = self._directory_python_summary(self.project_root)
        if (root_summary["python_files"] or root_summary["markers"]
                or root_summary["test_files"]):
            candidates.append((".", self.project_root))
        try:
            with os.scandir(self.project_root) as scan:
                entries = sorted(scan, key=lambda item: item.name.casefold())
        except OSError:
            entries = []
        for entry in entries:
            name = entry.name
            if (name.startswith(".") or name.casefold() in _IGNORED_PROJECT_DIRECTORIES
                    or name.casefold().endswith((".egg-info", ".dist-info"))):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                path = Path(entry.path)
                if _is_link(path):
                    continue
            except OSError:
                continue
            summary = self._directory_python_summary(path)
            if not (summary["python_files"] or summary["markers"]
                    or summary["test_files"]):
                continue
            candidates.append((name, path))
        # Keep the root first, then a stable alphabetical list.
        candidates.sort(key=lambda item: (item[0] != ".", item[0].casefold()))
        selected = candidates[:limit]
        items = []
        for relative, path in selected:
            try:
                summary = self._directory_python_summary(path)
            except OSError:
                continue
            items.append({
                "path": relative,
                "name": self.project_root.name if relative == "." else path.name,
                "project_id": project_id_for(path),
                "python_file_count": summary["python_files"],
                "test_file_count": summary["test_files"],
                "has_tests": bool(summary["test_files"]),
                "markers": summary["markers"],
            })
        return {
            "root_name": self.project_root.name,
            "items": items,
            "total": len(items),
            "truncated": len(candidates) > len(selected),
        }

    # --------------------------------------------------------------- submit
    def submit_task(self, *, project_path: str, objective: str,
                    engine: str | None = None, repair_contract: Any | None = None,
                    timeout_seconds: int | None = None, task_id: str | None = None,
                    client_request_id: str | None = None) -> dict[str, Any]:
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 30000:
            raise ValueError("objective must contain 1–30000 characters")
        # The task database is not a credential store.  Model credentials are
        # never accepted here; mask token-like text before it can be persisted
        # in Task, Run or Trace records.
        objective = redact_sensitive(objective).strip()
        selected = engine or self.settings.agent_engine
        if selected not in {"auto", "multiagent", "autonomous", "legacy"}:
            raise ValueError("engine must be auto, multiagent, autonomous or legacy")
        if repair_contract is not None and selected in {"autonomous", "legacy"}:
            raise ValueError("A RepairContract requires the multiagent TestRepair mode")
        timeout = int(timeout_seconds or self.settings.agent_task_timeout)
        if not 1 <= timeout <= 3600:
            raise ValueError("timeout_seconds must be between 1 and 3600")
        root = self.resolve_project_path(project_path)
        revision = project_revision(root)
        contract_json = _contract_json(repair_contract)
        identifier = task_id or f"task_{uuid.uuid4().hex}"
        task, reused = self.repository.create_task(
            task_id=identifier, project_id=project_id_for(root),
            project_path=str(root), objective=objective.strip(), engine=selected,
            contract_json=contract_json, timeout_seconds=timeout,
            project_revision=revision, client_request_id=client_request_id)
        return {**task, "reused": reused}

    # --------------------------------------------------------------- worker
    def start(self) -> "TaskManager":
        if self._started:
            return self
        lock = _WorkerLock(self.repository.db_path)
        lock.acquire()
        self._lock = lock
        self._started = True
        try:
            recovered = self.recover_interrupted()
        except BaseException:
            lock.release()
            self._lock = None
            self._started = False
            raise
        if self.start_worker:
            self._stop.clear()
            self._thread = threading.Thread(target=self._worker_loop,
                                            name="minidevagent-task-worker",
                                            daemon=True)
            self._thread.start()
        self._recovered = recovered
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        if thread is None or not thread.is_alive():
            if self._lock is not None:
                self._lock.release()
                self._lock = None
            self._started = False
            self._thread = None
        # If a long model call is still running, keep the worker lock and the
        # thread reference.  It will be classified as interrupted only after
        # this process actually exits and a new process acquires the lock.

    @property
    def recovered_tasks(self) -> list[dict[str, Any]]:
        return list(getattr(self, "_recovered", []))

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                claimed = self.repository.claim_next(
                    self.worker_id, lease_seconds=self.lease_seconds)
            except Exception:
                self._stop.wait(max(self.poll_seconds, 1.0))
                continue
            if claimed is None:
                self._stop.wait(self.poll_seconds)
                continue
            task, run = claimed
            try:
                self._execute(task, run)
            except Exception:
                # Database-level failure: leave the task running for startup
                # recovery rather than killing the single worker thread.
                self._stop.wait(max(self.poll_seconds, 1.0))

    def run_once(self) -> dict[str, Any] | None:
        """Claim and execute at most one task synchronously (tests/CLI)."""
        claimed = self.repository.claim_next(
            self.worker_id, lease_seconds=self.lease_seconds)
        if claimed is None:
            return None
        task, run = claimed
        return self._execute(task, run)

    def _cancel_check(self, task_id: str, control: _Control) -> Callable[[], bool]:
        last = [0.0]

        def cancelled() -> bool:
            if control.cancel_event.is_set():
                return True
            now = time.monotonic()
            if now - last[0] >= 0.2:
                last[0] = now
                try:
                    if self.repository.is_cancel_requested(task_id):
                        control.cancel()
                        return True
                except Exception:
                    pass
            return control.cancel_event.is_set()

        return cancelled

    def _execute(self, task: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
        task_id, run_id = task["task_id"], run["run_id"]
        control = _Control(int(task["timeout_seconds"]))
        with self._controls_guard:
            self._controls[task_id] = control
        timer = threading.Timer(max(0.05, control.deadline - time.monotonic()),
                                control.timeout)
        timer.daemon = True
        timer.start()
        result: Mapping[str, Any] = {}
        forced_status: str | None = None
        error: str | None = None
        try:
            root = self.resolve_project_path(task["project_path"])
            if project_revision(root) != task["project_revision"]:
                forced_status = "inconsistent"
                error = ("Project source changed after task submission; "
                         "refusing to replay model edits on a different revision")
                result = {"status": forced_status, "answer": error,
                          "verification": {}, "metrics": {}}
            else:
                result = self.executor(
                    task, run, self._cancel_check(task_id, control),
                    max(1.0, min(float(task["timeout_seconds"]),
                                 control.deadline - time.monotonic())))
                if not isinstance(result, Mapping):
                    raise TaskInconsistent("Executor returned a non-mapping result")
                result = dict(result)
                if project_revision(root) != task["project_revision"]:
                    forced_status = "inconsistent"
                    error = "Project source changed during execution; candidate cannot be trusted"
                elif control.is_timed_out():
                    forced_status, error = "timed_out", (
                        f"Task exceeded its {task['timeout_seconds']}s timeout")
                elif control.cancel_event.is_set() or self.repository.is_cancel_requested(task_id):
                    forced_status, error = "cancelled", "Task cancellation requested"
                patch = result.get("pending_patch")
                if isinstance(patch, Mapping):
                    patch = dict(patch)
                    if forced_status is None and result.get("status") in {"completed", "needs_review"}:
                        try:
                            Workspace._validate_patch(root, patch)
                        except Exception as exc:
                            forced_status = "inconsistent"
                            error = (f"Candidate patch failed integrity validation: "
                                     f"{type(exc).__name__}: {exc}")
                            result["candidate_integrity"] = {
                                "ok": False, "error": error}
                    if forced_status is not None:
                        patch["applicable"] = False
                    result["pending_patch"] = patch
        except Exception as exc:
            forced_status = forced_status or "failed"
            error = f"{type(exc).__name__}: {exc}"
            result = {"status": forced_status, "answer": error,
                      "verification": {}, "metrics": {}}
        finally:
            timer.cancel()
        try:
            try:
                return self.repository.finish_run(
                    task_id, run_id, result, status=forced_status, error=error,
                    timed_out=forced_status == "timed_out")
            except Exception as exc:
                current_run = self.repository.get_run(run_id)
                if current_run["status"] != "running":
                    # Another transaction already finalized this run.
                    return self.repository.get_task(task_id)
                # A malformed candidate must not leave the task looking live.
                fallback = {
                    "status": "inconsistent",
                    "answer": f"Result persistence failed: {type(exc).__name__}: {exc}",
                    "verification": {}, "metrics": {}}
                return self.repository.finish_run(
                    task_id, run_id, fallback, status="inconsistent",
                    error=f"Result persistence failed: {type(exc).__name__}: {exc}")
        finally:
            with self._controls_guard:
                self._controls.pop(task_id, None)

    # --------------------------------------------------------------- cancel
    def cancel_task(self, task_id: str) -> dict[str, Any]:
        task, mode = self.repository.request_cancel(task_id)
        if mode in {"requested", "cancelling"}:
            with self._controls_guard:
                control = self._controls.get(task_id)
            if control is not None:
                control.cancel()
        return task

    # --------------------------------------------------------------- recovery
    def recover_interrupted(self) -> list[dict[str, Any]]:
        """Classify tasks left running by a previous process.

        Must be called while the exclusive worker lock is held.  No task is
        marked completed and no model write is replayed.
        """
        recovered: list[dict[str, Any]] = []
        for task in self.repository.list_running_tasks():
            task_id = task["task_id"]
            try:
                if task["cancel_requested"]:
                    recovered.append(self.repository.mark_recovered(
                        task_id, status="cancelled", recovery_state="none",
                        run_status="cancelled",
                        reason="Cancellation was requested before the worker stopped"))
                    continue
                root = self.resolve_project_path(task["project_path"])
                if project_revision(root) != task["project_revision"]:
                    recovered.append(self.repository.mark_recovered(
                        task_id, status="inconsistent",
                        recovery_state="manual_review",
                        error="Interrupted run's project revision no longer matches its submission",
                        run_status="inconsistent",
                        reason="Project changed while the task was interrupted; manual handling required"))
                    continue
                recovered_task = self.repository.mark_recovered(
                    task_id, status="interrupted", recovery_state="retryable",
                    error="Worker process stopped before recording a result",
                    run_status="interrupted",
                    reason="Safe task-level retry available; precise model checkpoint is not durable")
                if self.auto_resume:
                    recovered_task = self.repository.requeue(
                        task_id, reason="AGENT_TASK_AUTO_RESUME=true after interrupted run")
                recovered.append(recovered_task)
            except Exception as exc:
                try:
                    recovered.append(self.repository.mark_recovered(
                        task_id, status="inconsistent",
                        recovery_state="manual_review",
                        error=f"Recovery check failed: {type(exc).__name__}: {exc}",
                        run_status="inconsistent",
                        reason="Cannot verify project state for recovery"))
                except Exception:
                    pass
        self._recheck_pending_approvals()
        return recovered

    def _recheck_pending_approvals(self) -> None:
        """Invalidate old evidence/approval after a restart or external edit."""
        for approval in self.repository.list_pending_approvals():
            task_id, patch_id = approval["task_id"], approval["patch_id"]
            try:
                task = self.repository.get_task(task_id)
                root = self.resolve_project_path(task["project_path"])
                current = project_fingerprints(root)
                source = approval.get("source_fingerprints") or {}
                if current == source:
                    continue
                if _revision(current) == approval.get("candidate_revision"):
                    self.repository.set_approval(
                        task_id, patch_id, status="inconsistent",
                        reason=("Project already contains the candidate bytes but no "
                                "applied record exists; manual review required"),
                        task_status="inconsistent", recovery_state="manual_review")
                else:
                    self.repository.set_approval(
                        task_id, patch_id, status="stale",
                        reason="Project source changed after approval; old verification is stale",
                        task_status="needs_review", recovery_state="manual_review")
            except Exception:
                try:
                    self.repository.set_approval(
                        task_id, patch_id, status="inconsistent",
                        reason="Cannot verify approval against the project workspace",
                        task_status="inconsistent", recovery_state="manual_review")
                except Exception:
                    pass

    def resume_task(self, task_id: str) -> dict[str, Any]:
        task = self.repository.get_task(task_id)
        if task["status"] not in RETRYABLE_STATUSES:
            raise TaskConflict(
                f"Task status {task['status']!r} is not a safe-retry status "
                f"({sorted(RETRYABLE_STATUSES)})")
        if task["cancel_requested"]:
            raise TaskConflict("Cancelled tasks cannot be resumed; submit a new task")
        approval = self.repository.get_approval(task_id)
        if approval is not None and approval["status"] in APPLICABLE_APPROVAL_STATUSES:
            raise TaskConflict("Task has a pending patch decision; resolve it before resuming")
        root = self.resolve_project_path(task["project_path"])
        if project_revision(root) != task["project_revision"]:
            self.repository.mark_recovered(
                task_id, status="inconsistent", recovery_state="manual_review",
                error="Project source changed; resume would replay edits on a different revision",
                run_status="inconsistent", reason="Manual handling required")
            raise TaskConflict("Project source changed; task is now inconsistent")
        return self.repository.requeue(task_id, reason="Explicit safe retry by operator")

    # --------------------------------------------------------------- approval
    def _approval(self, task_id: str, patch_id: str) -> dict[str, Any]:
        approval = self.repository.get_approval(task_id, patch_id)
        if approval is None:
            raise TaskNotFound(f"Patch approval not found: {patch_id}")
        return approval

    def get_approval(self, task_id: str, patch_id: str | None = None) -> dict[str, Any] | None:
        if patch_id is not None:
            return self._approval(task_id, patch_id)
        return self.repository.get_approval(task_id)

    def approve_task(self, task_id: str, patch_id: str) -> dict[str, Any]:
        approval = self._approval(task_id, patch_id)
        if approval["status"] != "pending":
            raise TaskConflict(f"Approval status {approval['status']!r} cannot be approved")
        task = self.repository.get_task(task_id)
        if task["status"] in {"inconsistent", "cancelled", "failed", "timed_out"}:
            raise TaskConflict(f"Task status {task['status']!r} cannot be approved")
        root = self.resolve_project_path(task["project_path"])
        current = project_fingerprints(root)
        if current != approval["source_fingerprints"]:
            self.repository.set_approval(
                task_id, patch_id, status="stale",
                reason="Project source no longer matches this patch's preimage",
                task_status="needs_review", recovery_state="manual_review")
            raise TaskConflict("Patch is stale; project source changed")
        return self.repository.set_approval(
            task_id, patch_id, status="approved",
            reason="Approved by operator; not yet applied",
            task_status="needs_review")

    def reject_task(self, task_id: str, patch_id: str, reason: str | None = None) -> dict[str, Any]:
        approval = self._approval(task_id, patch_id)
        if approval["status"] not in APPLICABLE_APPROVAL_STATUSES:
            raise TaskConflict(f"Approval status {approval['status']!r} cannot be rejected")
        return self.repository.set_approval(
            task_id, patch_id, status="rejected",
            reason=reason or "Rejected by operator",
            task_status="rejected", recovery_state="manual_review")

    def apply_task(self, task_id: str, patch_id: str) -> dict[str, Any]:
        approval = self._approval(task_id, patch_id)
        if approval["status"] == "applied":
            raise TaskConflict("This patch has already been applied")
        # The documented human workflow is approve -> apply.  Approval changes
        # only the decision; applying is the separate, explicit write step.
        # Refuse a pending (or rejected/stale/inconsistent) patch so the API
        # cannot skip the recorded approval gate that the Web UI enforces.
        if approval["status"] != "approved":
            raise TaskConflict(
                f"Approval status {approval['status']!r} cannot be applied; "
                "approve the patch before applying it")
        task = self.repository.get_task(task_id)
        if task["status"] == "inconsistent":
            raise TaskConflict("Task is inconsistent; manual review is required before applying")
        root = self.resolve_project_path(task["project_path"])
        patch = approval["patch"]
        current = project_fingerprints(root)
        source = approval["source_fingerprints"]
        if current == source:
            try:
                applied = Workspace.apply(str(root), patch)
            except StalePatchError as exc:
                self.repository.set_approval(
                    task_id, patch_id, status="stale", reason=str(exc),
                    task_status="needs_review", recovery_state="manual_review")
                raise TaskConflict(f"Patch is stale: {exc}") from exc
            except WorkspaceError as exc:
                self.repository.set_approval(
                    task_id, patch_id, status="inconsistent", reason=str(exc),
                    task_status="inconsistent", recovery_state="manual_review")
                raise TaskConflict(f"Patch application failed: {exc}") from exc
            record = self.repository.set_approval(
                task_id, patch_id, status="applied",
                reason="Applied by operator", apply_result=applied,
                task_status="applied", recovery_state="none")
            return {**record, "already_applied": False}
        if _revision(current) == approval["candidate_revision"]:
            # The files already match the patch result.  This is either an
            # idempotent retry or a crash after writing files and before the DB
            # commit.  Never rewrite, and never silently claim a clean apply.
            record = self.repository.set_approval(
                task_id, patch_id, status="applied",
                reason=("Project already matches candidate revision; no files rewritten"),
                apply_result={"applied": False, "already_applied": True,
                              "candidate_revision": approval["candidate_revision"]},
                task_status="applied", recovery_state="none")
            return {**record, "already_applied": True}
        self.repository.set_approval(
            task_id, patch_id, status="stale",
            reason="Project source no longer matches this patch's preimage",
            task_status="needs_review", recovery_state="manual_review")
        raise TaskConflict("Patch is stale; project source changed")

    def patch_diff(self, task_id: str, patch_id: str | None = None) -> dict[str, Any]:
        if patch_id is None:
            approval = self.repository.get_approval(task_id)
        else:
            approval = self._approval(task_id, patch_id)
        if approval is None:
            raise TaskNotFound("Task has no candidate patch")
        return {
            "task_id": task_id, "patch_id": approval["patch_id"],
            "status": approval["status"], "files": approval["files"],
            "diff": approval["diff"],
            "candidate_revision": approval["candidate_revision"],
            "patch_digest": approval["patch_digest"],
            "source_fingerprints": approval["source_fingerprints"],
            "verification": approval["verification"],
        }

    # --------------------------------------------------------------- views
    def progress(self, task_id: str) -> dict[str, Any]:
        task = self.repository.get_task(task_id)
        run = self.repository.latest_run(task_id)
        attempts = self.repository.list_attempts(task_id)
        return {
            "task_id": task_id, "status": task["status"],
            "recovery_state": task["recovery_state"], "error": task["error"],
            "progress": task["progress"], "run": run,
            "attempt_count": len(attempts),
            "latest_attempt": attempts[-1] if attempts else None,
            "latest_event_sequence": self.repository.latest_event_sequence(task_id),
            "updated_at": task["updated_at"],
        }

    def task_detail(self, task_id: str) -> dict[str, Any]:
        task = self.repository.get_task(task_id)
        run = self.repository.latest_run(task_id)
        approvals = self.repository.list_approvals(task_id)
        attempts = self.repository.list_attempts(task_id)
        attention = None
        if task["status"] == "inconsistent":
            attention = "manual_review"
        elif approvals and approvals[-1]["status"] in APPLICABLE_APPROVAL_STATUSES:
            attention = "patch_decision"
        elif task["status"] in RETRYABLE_STATUSES:
            attention = "safe_retry_available"
        return {
            **task, "latest_run": run, "approvals": approvals,
            "attempts": attempts, "needs_attention": attention,
        }

    def list_tasks(self, *, status: str | None = None, limit: int = 50,
                   offset: int = 0) -> dict[str, Any]:
        items, total = self.repository.list_tasks(
            status=status, limit=limit, offset=offset)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def trace(self, task_id: str, *, after: int = 0, limit: int = 200,
              before: int | None = None) -> dict[str, Any]:
        events = self.repository.list_events(
            task_id, after=after, limit=limit, before=before)
        return {
            "task_id": task_id,
            "events": events,
            "next_after": events[-1]["sequence"] if events else max(0, after),
            "next_before": events[0]["sequence"] if events else None,
        }
