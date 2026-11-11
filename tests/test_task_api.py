from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.persistence.repository import TaskRepository
from src.runtime.repair_contract import RepairContract
from src.runtime.task_manager import HarnessTaskExecutor, TaskManager
from src.runtime.workspace import Workspace


def candidate_executor(*, entered: threading.Event | None = None,
                       release: threading.Event | None = None):
    def executor(task, run, cancel_check, max_seconds):
        if entered is not None:
            entered.set()
        if release is not None and not release.wait(10):
            return {"status": "failed", "answer": "test release timeout",
                    "verification": {}, "metrics": {}}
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
            "agent_trace": [{"step": "tool", "detail": {"role": "engineer"}}],
        }

    return executor


class TaskApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-task-api-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.db = Path(self.temp.name) / "tasks.sqlite3"
        self.repository = TaskRepository(self.db)
        self.addCleanup(self.repository.close)

    def _manager(self, executor=None, *, start_worker=False):
        manager = TaskManager(
            self.repository, project_root=self.root,
            executor=executor or candidate_executor(), start_worker=start_worker)
        self.addCleanup(manager.stop)
        return manager

    def _client(self, manager):
        return TestClient(create_app(task_manager=manager))

    def _submit(self, client, **overrides):
        payload = {"project_path": ".", "objective": "修复加法错误",
                   "engine": "multiagent"}
        payload.update(overrides)
        return client.post("/tasks", json=payload)

    def test_submission_is_async_and_worker_updates_progress(self):
        entered, release = threading.Event(), threading.Event()
        manager = self._manager(candidate_executor(entered=entered, release=release),
                                start_worker=True)
        with self._client(manager) as client:
            response = self._submit(client, client_request_id="api-request-1")
            self.assertEqual(response.status_code, 202, response.text)
            body = response.json()
            self.assertEqual(body["status"], "queued")
            self.assertFalse(body["reused"])
            self.assertTrue(entered.wait(5), "worker did not start")
            progress = client.get(f"/tasks/{body['task_id']}/progress").json()
            self.assertEqual(progress["status"], "running")
            self.assertIsNotNone(progress["run"])
            release.set()
            deadline = time.time() + 10
            while time.time() < deadline:
                progress = client.get(f"/tasks/{body['task_id']}/progress").json()
                if progress["status"] == "completed":
                    break
                time.sleep(0.05)
            self.assertEqual(progress["status"], "completed")
            trace = client.get(f"/tasks/{body['task_id']}/trace").json()
            kinds = [event["kind"] for event in trace["events"]]
            self.assertIn("run_started", kinds)
            self.assertIn("tool", kinds)
            self.assertEqual(kinds[-1], "run_finished")

    def test_idempotent_submit_and_status_listing(self):
        manager = self._manager()
        with self._client(manager) as client:
            first = self._submit(client, client_request_id="same-request")
            second = self._submit(client, client_request_id="same-request")
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.status_code, 202)
            self.assertEqual(first.json()["task_id"], second.json()["task_id"])
            self.assertTrue(second.json()["reused"])
            listing = client.get("/tasks").json()
            self.assertEqual(listing["total"], 1)
            self.assertEqual(listing["items"][0]["task_id"], first.json()["task_id"])
            detail = client.get(f"/tasks/{first.json()['task_id']}").json()
            self.assertEqual(detail["status"], "queued")
            self.assertEqual(detail["needs_attention"], None)

    def test_detail_attempts_diff_approve_and_apply_flow(self):
        manager = self._manager()
        with self._client(manager) as client:
            task_id = self._submit(client).json()["task_id"]
            result = manager.run_once()
            self.assertEqual(result["status"], "completed")
            detail = client.get(f"/tasks/{task_id}").json()
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(len(detail["approvals"]), 1)
            patch_id = detail["approvals"][0]["patch_id"]
            self.assertEqual(detail["approvals"][0]["status"], "pending")
            self.assertEqual(detail["needs_attention"], "patch_decision")
            attempts = client.get(f"/tasks/{task_id}/attempts").json()
            self.assertEqual(attempts["attempts"], [])
            diff = client.get(f"/tasks/{task_id}/diff").json()
            self.assertIn("app.py", diff["diff"])
            approved = client.post(
                f"/tasks/{task_id}/approval/approve", json={"patch_id": patch_id})
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["status"], "approved")
            applied = client.post(
                f"/tasks/{task_id}/approval/apply", json={"patch_id": patch_id})
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertTrue(applied.json()["already_applied"] is False)
            self.assertIn("a + b", (self.root / "app.py").read_text())
            repeat = client.post(
                f"/tasks/{task_id}/approval/apply", json={"patch_id": patch_id})
            self.assertEqual(repeat.status_code, 409)

    def test_reject_patch(self):
        manager = self._manager()
        with self._client(manager) as client:
            task_id = self._submit(client).json()["task_id"]
            manager.run_once()
            patch_id = client.get(f"/tasks/{task_id}/approval").json()["patch_id"]
            response = client.post(f"/tasks/{task_id}/approval/reject",
                                   json={"patch_id": patch_id, "reason": "not wanted"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "rejected")
            self.assertEqual(client.get(f"/tasks/{task_id}").json()["status"], "rejected")

    def test_cancel_queued_task(self):
        manager = self._manager()
        with self._client(manager) as client:
            task_id = self._submit(client).json()["task_id"]
            response = client.post(f"/tasks/{task_id}/cancel")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["task"]["status"], "cancelled")
            self.assertEqual(client.get(f"/tasks/{task_id}").json()["status"], "cancelled")

    def test_resume_interrupted_task(self):
        manager = self._manager()
        task = manager.submit_task(project_path=".", objective="修复", engine="multiagent")
        claimed = self.repository.claim_next("crashed-worker", lease_seconds=60)
        self.assertIsNotNone(claimed)
        with self._client(manager) as client:
            detail = client.get(f"/tasks/{task['task_id']}").json()
            self.assertEqual(detail["status"], "interrupted")
            self.assertEqual(detail["needs_attention"], "safe_retry_available")
            response = client.post(f"/tasks/{task['task_id']}/resume")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["task"]["status"], "queued")
            self.assertEqual(manager.run_once()["status"], "completed")
            self.assertEqual(client.get(f"/tasks/{task['task_id']}").json()["status"],
                             "completed")

    def test_repair_contract_round_trips_through_persistence_and_executor(self):
        contract = RepairContract.from_mapping({
            "task_id": "contract-task",
            "project_id": "project",
            "target_tests": ["test_app"],
            "regression_tests": ["test_app"],
            "allowed_edit_paths": ["app.py"],
            "max_attempts": 2,
            "execution_budget": {"max_test_runs": 4, "max_seconds": 120},
        })
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="修复", engine="multiagent",
            repair_contract=contract.to_dict(), task_id="contract-task")
        stored = manager.repository.get_task(task["task_id"])["contract"]
        self.assertNotIn("contract_id", stored)
        self.assertEqual(RepairContract.from_mapping(stored).contract_id,
                         contract.contract_id)

        captured = []

        class _Harness:
            def create_session(self, root, session_id):
                captured.append(("create", root, session_id))

            def ask(self, session_id, objective, **kwargs):
                captured.append(("ask", kwargs["repair_contract"]))
                return {"status": "completed", "answer": "ok",
                        "verification": {}, "metrics": {}}

            def close_session(self, session_id):
                captured.append(("close", session_id))

        executor = HarnessTaskExecutor(_Harness())
        run = {"run_id": "run-contract"}
        executor(task, run, lambda: False, 60)
        loaded = next(item[1] for item in captured if item[0] == "ask")
        self.assertEqual(loaded.contract_id, contract.contract_id)

        # A legacy row may contain the derived id; it is accepted only when it
        # exactly matches the resealed contract.
        legacy = {**task, "contract": {**stored, "contract_id": contract.contract_id}}
        captured.clear()
        executor(legacy, run, lambda: False, 60)
        self.assertTrue(any(item[0] == "ask" for item in captured))
        corrupt = {**task, "contract": {**stored, "contract_id": "f" * 64}}
        with self.assertRaises(ValueError):
            executor(corrupt, run, lambda: False, 60)

    def test_project_path_must_stay_inside_configured_root(self):
        manager = self._manager()
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        with self._client(manager) as client:
            response = self._submit(client, project_path=str(outside))
            self.assertEqual(response.status_code, 400, response.text)
            response = self._submit(client, project_path="../outside")
            self.assertEqual(response.status_code, 400, response.text)
            response = self._submit(client, project_path="C:\\Windows")
            self.assertEqual(response.status_code, 400, response.text)

    def test_validation_and_unknown_ids(self):
        manager = self._manager()
        with self._client(manager) as client:
            self.assertEqual(client.post("/tasks", json={"project_path": "."}).status_code,
                             422)
            self.assertEqual(client.get("/tasks/missing").status_code, 404)
            self.assertEqual(client.post("/tasks/missing/cancel").status_code, 404)
            self.assertEqual(
                client.post("/tasks/missing/approval/apply",
                            json={"patch_id": "nope"}).status_code, 404)
            task_id = self._submit(client).json()["task_id"]
            self.assertEqual(
                client.post(f"/tasks/{task_id}/approval/apply",
                            json={"patch_id": "nope"}).status_code, 404)

    def test_routes_report_503_when_task_service_is_missing(self):
        app = create_app(task_manager=self._manager())
        with TestClient(app) as client:
            app.state.task_manager = None
            response = client.get("/tasks")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json()["detail"],
                             "Task service is not initialized")
            self.assertEqual(client.get("/tasks/projects").status_code, 503)
            self.assertEqual(client.post("/tasks/missing/cancel").status_code, 503)
            submitted = self._submit(client)
            self.assertEqual(submitted.status_code, 503, submitted.text)


if __name__ == "__main__":
    unittest.main()
