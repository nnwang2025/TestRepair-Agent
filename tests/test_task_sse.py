from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
import time
import unittest

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.sse import (
    classify_event, encode_sse, parse_last_event_id, task_event_stream,
)
from src.persistence.repository import TaskRepository
from src.runtime.task_manager import TaskManager
from src.runtime.workspace import Workspace


def candidate_executor(*, status: str = "completed", answer: str = "fixed"):
    def executor(task, run, cancel_check, max_seconds):
        with Workspace(task["project_path"], run_id=run["run_id"]) as workspace:
            (workspace.root / "app.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            patch = workspace.export_patch("fix addition")
            revision = patch["candidate_revision"]
        return {
            "status": status, "answer": answer,
            "verification": {"revision": revision,
                             "independent_review": {"verdict": "approved"},
                             "candidate_scope": {"clean": True}},
            "metrics": {},
            "pending_patch": patch if status == "completed" else None,
            "agent_trace": [{"step": "tool", "detail": {"role": "engineer"}}],
        }

    return executor


def parse_sse(lines: list[str]) -> list[dict]:
    """Parse wire frames, preserving the event id and comment heartbeats."""
    frames: list[dict] = []
    current: dict = {}
    for raw in lines:
        if raw == "":
            if current:
                frames.append(current)
                current = {}
            continue
        if raw.startswith(":"):
            current.setdefault("comments", []).append(raw)
            continue
        field, _, value = raw.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "id":
            current["id"] = int(value)
        elif field == "event":
            current["event"] = value
        elif field == "data":
            import json
            current["data"] = json.loads(value)
    if current:
        frames.append(current)
    return frames


class _ConnectedRequest:
    async def is_disconnected(self) -> bool:
        return False


class _ImmediatelyDisconnectedRequest:
    async def is_disconnected(self) -> bool:
        return True


class TaskSseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-task-sse-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.repository = TaskRepository(Path(self.temp.name) / "tasks.sqlite3")
        self.addCleanup(self.repository.close)

    def _manager(self, executor=None, *, start_worker: bool = False) -> TaskManager:
        manager = TaskManager(
            self.repository, project_root=self.root,
            executor=executor or candidate_executor(), start_worker=start_worker)
        self.addCleanup(manager.stop)
        return manager

    def _client(self, manager: TaskManager) -> TestClient:
        return TestClient(create_app(task_manager=manager))

    @staticmethod
    def _consume(client: TestClient, task_id: str, *, after: int = 0,
                 headers: dict[str, str] | None = None):
        url = f"/tasks/{task_id}/events/stream?after={after}"
        with client.stream("GET", url, headers=headers or {}) as response:
            frames = parse_sse(list(response.iter_lines()))
        return response, frames

    def _completed_with_approval(self, manager: TaskManager) -> str:
        task = manager.submit_task(
            project_path=".", objective="修复加法错误", engine="multiagent")
        self.assertEqual(manager.run_once()["status"], "completed")
        approval = self.repository.get_approval(task["task_id"])
        self.assertIsNotNone(approval)
        manager.approve_task(task["task_id"], approval["patch_id"])
        return task["task_id"]

    def test_terminal_stream_order_types_and_close(self):
        manager = self._manager()
        task_id = self._completed_with_approval(manager)
        with self._client(manager) as client:
            response, frames = self._consume(client, task_id)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        self.assertTrue(frames)
        self.assertEqual(frames[-1]["event"], "end")
        self.assertNotIn("id", frames[-1])
        self.assertEqual(frames[-1]["data"]["status"], "needs_review")
        self.assertTrue(frames[-1]["data"]["stream_end"])

        data_frames = frames[:-1]
        sequences = [frame["id"] for frame in data_frames]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(len(sequences), len(set(sequences)))
        event_types = {frame["event"] for frame in data_frames}
        self.assertTrue({"status", "trace", "approval"}.issubset(event_types))
        kinds = {frame["data"]["kind"] for frame in data_frames}
        self.assertIn("task_submitted", kinds)
        self.assertIn("run_started", kinds)
        self.assertIn("run_finished", kinds)
        approval = [frame for frame in data_frames if frame["event"] == "approval"]
        self.assertEqual(approval[0]["data"]["kind"], "approval_approved")
        self.assertEqual(data_frames[-1]["id"], frames[-1]["data"]["latest_sequence"])

    def test_last_event_id_replays_without_loss_or_duplication(self):
        manager = self._manager()
        task_id = self._completed_with_approval(manager)
        with self._client(manager) as client:
            _, full = self._consume(client, task_id)
            data_frames = [frame for frame in full if "id" in frame]
            self.assertGreaterEqual(len(data_frames), 4)
            cursor = data_frames[2]["id"]
            expected = [frame["id"] for frame in data_frames if frame["id"] > cursor]
            # The header must win over the preliminary query cursor.
            response, replay = self._consume(
                client, task_id, after=data_frames[-1]["id"],
                headers={"Last-Event-ID": str(cursor)})

        self.assertEqual(response.status_code, 200)
        replayed = [frame["id"] for frame in replay if "id" in frame]
        self.assertEqual(replayed, expected)
        self.assertEqual(len(replayed), len(set(replayed)))
        self.assertEqual(replay[-1]["event"], "end")

    def test_invalid_last_event_id_is_rejected(self):
        manager = self._manager()
        task_id = self._completed_with_approval(manager)
        with self._client(manager) as client:
            for value in ("abc", "-1", "1.5", ""):
                response = client.get(
                    f"/tasks/{task_id}/events/stream",
                    headers={"Last-Event-ID": value})
                self.assertEqual(response.status_code, 400, (value, response.text))
                self.assertEqual(response.json()["detail"],
                                 "Last-Event-ID must be a non-negative integer")

    def test_sse_consumption_does_not_mutate_task_or_events(self):
        manager = self._manager()
        task_id = self._completed_with_approval(manager)
        before_task = self.repository.get_task(task_id)
        before_events = self.repository.list_events(task_id, limit=1000)
        with self._client(manager) as client:
            _, frames = self._consume(client, task_id)
        self.assertEqual(frames[-1]["event"], "end")
        self.assertEqual(self.repository.get_task(task_id), before_task)
        self.assertEqual(self.repository.list_events(task_id, limit=1000),
                         before_events)

    def test_failed_run_emits_error_event(self):
        manager = self._manager(candidate_executor(status="failed", answer="boom"))
        task = manager.submit_task(
            project_path=".", objective="触发失败", engine="multiagent")
        self.assertEqual(manager.run_once()["status"], "failed")
        with self._client(manager) as client:
            _, frames = self._consume(client, task["task_id"])

        error_frames = [frame for frame in frames if frame["event"] == "error"]
        self.assertTrue(error_frames)
        self.assertEqual(error_frames[-1]["data"]["kind"], "run_finished")
        self.assertEqual(error_frames[-1]["data"]["payload"]["status"], "failed")
        self.assertEqual(frames[-1]["event"], "end")
        self.assertEqual(frames[-1]["data"]["status"], "failed")

    def test_stream_redacts_secrets_at_the_transport_boundary(self):
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="敏感信息", engine="multiagent")
        self.repository.request_cancel(task["task_id"])
        self.repository.append_lifecycle_event(
            task["task_id"], None, "tool",
            {"api_key": "fixture-api-key-not-a-secret",
             "password": "fixture-password-not-a-secret",
             "note": "Authorization: Bearer fixture-bearer-not-a-secret"})
        with self._client(manager) as client:
            url = f"/tasks/{task['task_id']}/events/stream"
            with client.stream("GET", url) as response:
                wire = "\n".join(response.iter_lines())
        self.assertNotIn("fixture-api-key-not-a-secret", wire)
        self.assertNotIn("fixture-password-not-a-secret", wire)
        self.assertNotIn("fixture-bearer-not-a-secret", wire)
        self.assertIn('"***"', wire)
        self.assertIn("event: end", wire)

    def test_heartbeat_and_disconnect_are_read_only(self):
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="运行中", engine="multiagent")
        claimed = self.repository.claim_next("test-worker", lease_seconds=60)
        self.assertIsNotNone(claimed)
        latest = self.repository.list_events(task["task_id"])[-1]["sequence"]
        before = self.repository.get_task(task["task_id"])

        async def heartbeat_probe():
            stream = task_event_stream(
                request=_ConnectedRequest(), repository=self.repository,
                task_id=task["task_id"], after=latest,
                poll_seconds=0.01, heartbeat_seconds=0.01)
            try:
                return await anext(stream)
            finally:
                await stream.aclose()

        frame = asyncio.run(heartbeat_probe())
        self.assertEqual(frame, ": keep-alive\n\n")
        self.assertEqual(self.repository.get_task(task["task_id"]), before)

        async def disconnect_probe():
            stream = task_event_stream(
                request=_ImmediatelyDisconnectedRequest(),
                repository=self.repository, task_id=task["task_id"],
                after=latest, poll_seconds=0.01, heartbeat_seconds=0.01)
            return [item async for item in stream]

        self.assertEqual(asyncio.run(disconnect_probe()), [])
        self.assertEqual(self.repository.get_task(task["task_id"]), before)

    def test_sse_disconnect_does_not_stop_background_worker(self):
        entered, release = threading.Event(), threading.Event()

        def executor(task, run, cancel_check, max_seconds):
            entered.set()
            if not release.wait(30):
                return {"status": "failed", "answer": "release timeout",
                        "verification": {}, "metrics": {}}
            with Workspace(task["project_path"], run_id=run["run_id"]) as workspace:
                (workspace.root / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n", encoding="utf-8")
                patch = workspace.export_patch("fix addition")
                revision = patch["candidate_revision"]
            return {"status": "completed", "answer": "fixed",
                    "verification": {"revision": revision,
                                     "independent_review": {"verdict": "approved"},
                                     "candidate_scope": {"clean": True}},
                    "metrics": {}, "pending_patch": patch}

        manager = self._manager(executor, start_worker=True)
        try:
            with self._client(manager) as client:
                response = client.post("/tasks", json={
                    "project_path": ".", "objective": "后台执行",
                    "engine": "multiagent"})
                self.assertEqual(response.status_code, 202, response.text)
                task_id = response.json()["task_id"]
                self.assertTrue(entered.wait(5), "worker did not start")

                # Exercise the ASGI generator's disconnect branch directly:
                # closing a client stream must not touch the worker control.
                async def disconnected_stream():
                    stream = task_event_stream(
                        request=_ImmediatelyDisconnectedRequest(),
                        repository=self.repository, task_id=task_id,
                        after=0, poll_seconds=0.01, heartbeat_seconds=0.01)
                    return [item async for item in stream]

                self.assertEqual(asyncio.run(disconnected_stream()), [])
                progress = client.get(
                    f"/tasks/{task_id}/progress").json()
                self.assertEqual(progress["status"], "running")
                self.assertFalse(progress["error"])

                release.set()
                deadline = time.time() + 15
                while time.time() < deadline:
                    progress = client.get(
                        f"/tasks/{task_id}/progress").json()
                    if progress["status"] == "completed":
                        break
                    time.sleep(0.05)
                # A transport disconnect must not cancel or corrupt the task.
                self.assertEqual(progress.get("status"), "completed")
                self.assertFalse(progress.get("cancel_requested"))
        finally:
            release.set()

    def test_concurrent_event_appends_are_unique_and_monotonic(self):
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="并发事件", engine="multiagent")
        task_id = task["task_id"]
        barrier = threading.Barrier(8)
        errors: list[BaseException] = []

        def writer(worker: int):
            try:
                barrier.wait(5)
                for index in range(5):
                    self.repository.append_lifecycle_event(
                        task_id, None, "tool",
                        {"worker": worker, "index": index})
            except BaseException as exc:  # pragma: no cover - surfaced by assert
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(index,))
                   for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertFalse(errors, errors)
        events = self.repository.list_events(task_id, limit=1000)
        sequences = [event["sequence"] for event in events]
        self.assertEqual(sequences, list(range(1, 42)))
        self.assertEqual(len(sequences), len(set(sequences)))

    def test_classifier_and_encoder_contract(self):
        self.assertEqual(classify_event({"kind": "approval_pending"}), "approval")
        self.assertEqual(classify_event({"kind": "approval_inconsistent"}), "approval")
        self.assertEqual(classify_event({"kind": "model_error"}), "error")
        self.assertEqual(classify_event({
            "kind": "run_finished", "payload": {"status": "failed"}}), "error")
        self.assertEqual(classify_event({
            "kind": "run_finished", "payload": {"status": "completed"}}), "status")
        self.assertEqual(classify_event({"kind": "task_submitted"}), "status")
        self.assertEqual(classify_event({"kind": "tool"}), "trace")
        self.assertIsNone(parse_last_event_id(None))
        self.assertEqual(parse_last_event_id(" 42 "), 42)
        with self.assertRaises(ValueError):
            parse_last_event_id("2e3")
        with self.assertRaises(ValueError):
            encode_sse("bogus", {})


if __name__ == "__main__":
    unittest.main()
