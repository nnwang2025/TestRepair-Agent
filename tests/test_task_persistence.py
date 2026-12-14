from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from src.persistence.repository import (
    TaskConflict, TaskNotFound, TaskRepository, project_id_for,
)
from src.runtime.task_manager import TaskManager, WorkerLockError
from src.runtime.workspace import Workspace, project_revision


def patch_executor(status: str = "completed", *, extra_verification: dict | None = None):
    def executor(task, run, cancel_check, max_seconds):
        with Workspace(task["project_path"], run_id=run["run_id"]) as workspace:
            (workspace.root / "app.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            patch = workspace.export_patch("fix addition")
            revision = patch["candidate_revision"]
        verification = {
            "revision": revision, "candidate_revision": revision,
            "independent_review": {"verdict": "approved", "revision": revision},
            "candidate_scope": {"clean": True},
            "test_execution_backend": "local-trusted", "os_sandbox": False,
            "current_checks": [{"kind": "run_check", "target": "pytest",
                                "success": True, "behavioral": True,
                                "revision": revision, "tests_run": 1}],
            "repair": {
                "attempts": [{
                    "attempt_id": "attempt-1", "diagnosis_id": "diag-1",
                    "candidate_revision": revision, "status": "passed",
                    "edits": [{"tool": "replace_text", "file": "app.py"}],
                    "test_run_ids": ["run-1"], "failure_signatures": [],
                    "covered_selectors": ["tests/test_app.py"], "diff": "--- a/app.py",
                    "checkpoint_id": "cp-1", "checkpoint_revision": revision,
                    "patch_digest": "a" * 64, "failure_reason": None,
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "ended_at": "2026-01-01T00:00:01+00:00",
                }],
                "events": [{"step": "repair_attempt", "detail": {"role": "engineer"}}],
            },
        }
        if extra_verification:
            verification.update(extra_verification)
        return {
            "status": status, "answer": "candidate ready",
            "verification": verification,
            "metrics": {"termination_reason": "done", "model_calls": 3},
            "pending_patch": patch,
            "agent_trace": [{"step": "tool", "detail": {"role": "engineer", "tool": "read_file"}}],
            "evidence": [{"id": "e1", "kind": "source", "detail": "app.py"}],
        }

    return executor


class TaskPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-task-db-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_app.py").write_text(
            "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8")
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        self.manager = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(self.manager.stop)

    def _submit(self, **overrides):
        values = {"project_path": ".", "objective": "修复加法错误",
                  "engine": "multiagent"}
        values.update(overrides)
        return self.manager.submit_task(**values)

    def test_real_sqlite_lifecycle_and_unique_idempotency(self):
        task = self._submit(client_request_id="request-1")
        self.assertEqual(task["status"], "queued")
        same = self._submit(client_request_id="request-1")
        self.assertEqual(same["task_id"], task["task_id"])
        self.assertTrue(same["reused"])
        self.assertTrue(self.db.exists())
        with self.assertRaises(TaskConflict):
            self.manager.submit_task(
                project_path=".", objective="other", engine="multiagent",
                task_id=task["task_id"])
        result = self.manager.run_once()
        self.assertEqual(result["status"], "completed")
        detail = self.manager.task_detail(task["task_id"])
        self.assertEqual(detail["latest_run"]["status"], "completed")
        self.assertEqual(detail["approvals"][0]["status"], "pending")
        self.assertEqual(len(detail["attempts"]), 1)
        kinds = [event["kind"] for event in self.manager.trace(task["task_id"])["events"]]
        self.assertEqual(kinds[0], "task_submitted")
        self.assertIn("run_started", kinds)
        self.assertIn("tool", kinds)
        self.assertEqual(kinds[-1], "run_finished")

    def test_atomic_claim_allows_only_one_worker(self):
        task = self._submit()
        barrier = threading.Barrier(2)
        outcomes: list[object] = []
        lock = threading.Lock()

        def claim(worker):
            barrier.wait()
            value = self.repository.claim_next(worker, lease_seconds=30)
            with lock:
                outcomes.append(value)

        threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(item is not None for item in outcomes), 1)
        stored = self.repository.get_task(task["task_id"])
        self.assertEqual(stored["status"], "running")
        self.assertIn(stored["worker_id"], {"w0", "w1"})

    def test_credentials_are_redacted_in_trace_and_task_payloads(self):
        task = self._submit()
        self.repository.append_lifecycle_event(
            task["task_id"], None, "tool_result", {
                "api_key": "fixture-api-key-not-a-secret",
                "headers": {"Authorization": "Bearer fixture-bearer-not-a-secret"},
                "note": "password=fixture-password-not-a-secret should be hidden",
                "safe": "app.py",
            })
        events = self.repository.list_events(task["task_id"])
        serialized = json.dumps(events)
        self.assertNotIn("fixture-api-key-not-a-secret", serialized)
        self.assertNotIn("fixture-bearer-not-a-secret", serialized)
        self.assertNotIn("fixture-password-not-a-secret", serialized)
        self.assertIn("app.py", serialized)

    def test_concurrent_event_appends_get_unique_monotonic_sequences(self):
        task = self._submit()
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def append(role):
            try:
                barrier.wait()
                for index in range(20):
                    self.repository.append_lifecycle_event(
                        task["task_id"], None, "tool_result",
                        {"role": role, "index": index})
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=append, args=(f"r{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        sequences = [event["sequence"]
                     for event in self.repository.list_events(task["task_id"], limit=100)]
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        self.assertEqual(len(sequences), 41)  # task_submitted + 40 appends

    def test_candidate_patch_and_attempt_persist_across_manager_restart(self):
        task = self._submit()
        self.manager.run_once()
        patch_id = self.manager.get_approval(task["task_id"])["patch_id"]
        self.repository.close()
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        restarted = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "completed")
        approval = detail["approvals"][0]
        self.assertEqual(approval["patch_id"], patch_id)
        self.assertEqual(approval["status"], "pending")
        self.assertTrue(approval["source_fingerprints"])
        self.assertEqual(approval["patch"]["candidate_revision"],
                         approval["candidate_revision"])
        self.assertEqual(approval["verification"]["independent_review"]["verdict"],
                         "approved")
        self.assertEqual(approval["reviewer_verdict"], "approved")
        self.assertEqual(len(restarted.repository.list_attempts(task["task_id"])), 1)
        self.assertIn("app.py", restarted.patch_diff(task["task_id"])["diff"])

    def test_patch_apply_is_idempotent_and_never_rewrites(self):
        task = self._submit()
        self.manager.run_once()
        patch_id = self.manager.get_approval(task["task_id"])["patch_id"]
        with self.assertRaises(TaskConflict):
            self.manager.apply_task(task["task_id"], patch_id)
        self.manager.approve_task(task["task_id"], patch_id)
        first = self.manager.apply_task(task["task_id"], patch_id)
        self.assertEqual(first["status"], "applied")
        self.assertFalse(first["already_applied"])
        before = (self.root / "app.py").read_bytes()
        mtime = (self.root / "app.py").stat().st_mtime_ns
        with self.assertRaises(TaskConflict):
            self.manager.apply_task(task["task_id"], patch_id)
        self.assertEqual((self.root / "app.py").read_bytes(), before)
        self.assertEqual((self.root / "app.py").stat().st_mtime_ns, mtime)

    def test_crash_after_file_write_is_explicitly_inconsistent(self):
        task = self._submit()
        self.manager.run_once()
        approval = self.manager.get_approval(task["task_id"])
        # Simulate a process crashing after Workspace.apply wrote the files but
        # before the approval row changed from pending to applied.
        Workspace.apply(str(self.root), approval["patch"])
        self.repository.close()
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        restarted = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "inconsistent")
        self.assertEqual(detail["recovery_state"], "manual_review")
        self.assertEqual(detail["approvals"][0]["status"], "inconsistent")

    def test_recovery_never_turns_running_into_completed(self):
        task = self._submit()
        claimed = self.repository.claim_next("crashed-worker", lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.repository.close()
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        restarted = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "interrupted")
        self.assertEqual(detail["recovery_state"], "retryable")
        self.assertEqual(detail["latest_run"]["status"], "interrupted")
        self.assertNotEqual(detail["latest_run"]["status"], "completed")
        self.assertNotIn("answer", detail["latest_run"]["result"])
        restarted.resume_task(task["task_id"])
        result = restarted.run_once()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(restarted.task_detail(task["task_id"])["status"], "completed")

    def test_cancel_requested_before_restart_becomes_cancelled(self):
        task = self._submit()
        self.repository.claim_next("crashed-worker", lease_seconds=60)
        requested, mode = self.repository.request_cancel(task["task_id"])
        self.assertEqual(mode, "requested")
        self.assertEqual(requested["status"], "cancelling")
        self.repository.close()
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        restarted = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "cancelled")
        self.assertEqual(detail["latest_run"]["status"], "cancelled")

    def test_recovery_marks_changed_project_inconsistent(self):
        task = self._submit()
        self.repository.claim_next("crashed-worker", lease_seconds=60)
        (self.root / "app.py").write_text("user changed this\n", encoding="utf-8")
        restarted = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "inconsistent")
        self.assertEqual(detail["recovery_state"], "manual_review")
        with self.assertRaises(TaskConflict):
            restarted.resume_task(task["task_id"])

    def test_queued_cancel_and_project_path_boundary(self):
        task = self._submit()
        cancelled = self.manager.cancel_task(task["task_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        from src.persistence.repository import ProjectPathError
        with self.assertRaises(ProjectPathError):
            self.manager.submit_task(
                project_path=str(outside), objective="x", engine="multiagent")
        with self.assertRaises(ProjectPathError):
            self.manager.submit_task(
                project_path="../outside", objective="x", engine="multiagent")

    def test_running_cancel_and_timeout_are_recorded(self):
        entered = threading.Event()

        def cancellable(task, run, cancel_check, max_seconds):
            entered.set()
            for _ in range(500):
                if cancel_check():
                    return {"status": "cancelled", "answer": "stopped",
                            "verification": {}, "metrics": {}}
                time.sleep(0.01)
            return {"status": "failed", "answer": "not stopped",
                    "verification": {}, "metrics": {}}

        self.manager.executor = cancellable
        task = self._submit()
        thread = threading.Thread(target=self.manager.run_once)
        thread.start()
        self.assertTrue(entered.wait(5))
        self.manager.cancel_task(task["task_id"])
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.repository.get_task(task["task_id"])["status"], "cancelled")

        def slow(task, run, cancel_check, max_seconds):
            for _ in range(500):
                if cancel_check():
                    return {"status": "cancelled", "answer": "timeout check",
                            "verification": {}, "metrics": {}}
                time.sleep(0.01)
            return {"status": "failed", "answer": "not stopped",
                    "verification": {}, "metrics": {}}

        self.manager.executor = slow
        timed = self.manager.submit_task(
            project_path=".", objective="timeout", engine="multiagent",
            timeout_seconds=1)
        self.manager.run_once()
        self.assertEqual(self.repository.get_task(timed["task_id"])["status"], "timed_out")

    def test_worker_lock_prevents_two_active_workers(self):
        first = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        first.start()
        self.addCleanup(first.stop)
        second_repository = TaskRepository(self.db)
        self.addCleanup(second_repository.close)
        second = TaskManager(
            second_repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(second.stop)
        with self.assertRaises(WorkerLockError):
            second.start()
        first.stop()
        second.start()
        second.stop()

    def test_stale_approval_is_rejected_before_apply(self):
        task = self._submit()
        self.manager.run_once()
        patch_id = self.manager.get_approval(task["task_id"])["patch_id"]
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a * b\n", encoding="utf-8")
        with self.assertRaises(TaskConflict):
            self.manager.approve_task(task["task_id"], patch_id)
        approval = self.manager.get_approval(task["task_id"])
        self.assertEqual(approval["status"], "stale")
        self.assertEqual(self.repository.get_task(task["task_id"])["status"],
                         "needs_review")


if __name__ == "__main__":
    unittest.main()
