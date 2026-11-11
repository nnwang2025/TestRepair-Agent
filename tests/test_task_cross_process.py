from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from src.persistence.repository import TaskRepository
from src.runtime.task_manager import TaskManager
from src.runtime.workspace import Workspace


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def patch_executor():
    def executor(task, run, cancel_check, max_seconds):
        with Workspace(task["project_path"], run_id=run["run_id"]) as workspace:
            (workspace.root / "app.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            patch = workspace.export_patch("fix addition")
            revision = patch["candidate_revision"]
        return {
            "status": "completed", "answer": "fixed",
            "verification": {"revision": revision,
                             "independent_review": {"verdict": "approved"},
                             "candidate_scope": {"clean": True}},
            "metrics": {}, "pending_patch": patch,
        }

    return executor


def run_in_child(code: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=str(REPOSITORY_ROOT), capture_output=True, text=True,
        timeout=timeout, env={**os.environ, "PYTHONPATH": str(REPOSITORY_ROOT)})


class CrossProcessRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-task-proc-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)
        self.manager = TaskManager(
            self.repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(self.manager.stop)

    def test_cross_process_claim_is_recovered_as_interrupted_not_completed(self):
        task = self.manager.submit_task(
            project_path=".", objective="fix", engine="multiagent")
        child = run_in_child(f"""
            from src.persistence import TaskRepository
            repository = TaskRepository({str(self.db)!r})
            claimed = repository.claim_next('dead-process-worker', lease_seconds=60)
            if claimed is None:
                raise SystemExit('no task claimed')
            print(claimed[0]['task_id'])
            print(claimed[1]['run_id'])
            repository.close()
        """)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn(task["task_id"], child.stdout)

        # A real new process opens the same file database and performs startup
        # recovery.  The old running task must not become completed.
        self.repository.close()
        restarted_repository = TaskRepository(self.db)
        self.addCleanup(restarted_repository.close)
        restarted = TaskManager(
            restarted_repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "interrupted")
        self.assertEqual(detail["recovery_state"], "retryable")
        self.assertEqual(detail["latest_run"]["status"], "interrupted")
        self.assertNotEqual(detail["status"], "completed")
        self.assertEqual(restarted.resume_task(task["task_id"])["status"], "queued")
        self.assertEqual(restarted.run_once()["status"], "completed")
        self.assertEqual(restarted.task_detail(task["task_id"])["status"], "completed")

    def test_cross_process_crash_after_apply_is_flagged_inconsistent(self):
        task = self.manager.submit_task(
            project_path=".", objective="fix", engine="multiagent")
        self.assertEqual(self.manager.run_once()["status"], "completed")
        approval = self.manager.get_approval(task["task_id"])
        self.assertEqual(approval["status"], "pending")

        child = run_in_child(f"""
            import json
            from src.persistence import TaskRepository
            from src.runtime.workspace import Workspace
            repository = TaskRepository({str(self.db)!r})
            approval = repository.get_approval({task['task_id']!r}, {approval['patch_id']!r})
            result = Workspace.apply({str(self.root)!r}, approval['patch'])
            print(json.dumps(result))
            repository.close()
        """)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn("a + b", (self.root / "app.py").read_text())

        self.repository.close()
        restarted_repository = TaskRepository(self.db)
        self.addCleanup(restarted_repository.close)
        restarted = TaskManager(
            restarted_repository, project_root=self.root,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(restarted.stop)
        restarted.start()
        detail = restarted.task_detail(task["task_id"])
        self.assertEqual(detail["status"], "inconsistent")
        self.assertEqual(detail["recovery_state"], "manual_review")
        self.assertEqual(detail["approvals"][0]["status"], "inconsistent")
        self.assertIn("manual review", detail["approvals"][0]["reason"].lower())


if __name__ == "__main__":
    unittest.main()
