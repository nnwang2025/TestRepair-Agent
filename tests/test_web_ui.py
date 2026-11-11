from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.persistence.repository import TaskRepository
from src.runtime.task_manager import TaskManager
from src.runtime.workspace import Workspace


def patch_executor():
    def executor(task, run, cancel_check, max_seconds):
        with Workspace(task["project_path"], run_id=run["run_id"]) as workspace:
            (workspace.root / "app.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            patch = workspace.export_patch("fix addition")
            revision = patch["candidate_revision"]
        return {
            "status": "completed", "answer": "fixed answer <b>not markup</b>",
            "verification": {
                "revision": revision,
                "independent_review": {"verdict": "approved"},
                "candidate_scope": {"clean": True},
                "current_checks": [
                    {"kind": "behavioral", "target": "tests/test_app.py",
                     "success": True, "tests_run": 2},
                ],
            },
            "metrics": {"model_calls": 1, "tool_calls": 2},
            "pending_patch": patch,
            "agent_trace": [{"step": "tool", "detail": {"role": "engineer"}}],
        }

    return executor


class WebUiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-web-ui-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("not python\n", encoding="utf-8")

        self.demo = self.root / "demo"
        (self.demo / "src").mkdir(parents=True)
        (self.demo / "tests").mkdir()
        (self.demo / "pyproject.toml").write_text(
            "[project]\nname='demo'\n", encoding="utf-8")
        (self.demo / "src" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.demo / "tests" / "test_main.py").write_text(
            "def test_value():\n    assert True\n", encoding="utf-8")

        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_root.py").write_text(
            "def test_root():\n    assert True\n", encoding="utf-8")
        (self.root / ".hidden").mkdir()
        (self.root / ".hidden" / "secret.py").write_text("SECRET = 1\n")
        (self.root / "venv").mkdir()
        (self.root / "venv" / "installed.py").write_text("INSTALLED = 1\n")

        self.repository = TaskRepository(Path(self.temp.name) / "tasks.sqlite3")
        self.addCleanup(self.repository.close)

    def _manager(self, executor=None) -> TaskManager:
        manager = TaskManager(
            self.repository, project_root=self.root,
            executor=executor or patch_executor(), start_worker=False)
        self.addCleanup(manager.stop)
        return manager

    def _client(self, manager: TaskManager) -> TestClient:
        return TestClient(create_app(task_manager=manager))

    def test_ui_pages_assets_and_security_headers(self):
        manager = self._manager()
        payload = "<img src=x onerror=alert(1)><script>alert(2)</script>"
        manager.submit_task(project_path=".", objective=payload,
                            engine="multiagent")
        with self._client(manager) as client:
            redirect = client.get("/ui", follow_redirects=False)
            self.assertEqual(redirect.status_code, 307)
            self.assertEqual(redirect.headers["location"], "/ui/")

            page = client.get("/ui/")
            self.assertEqual(page.status_code, 200)
            self.assertTrue(page.headers["content-type"].startswith("text/html"))
            csp = page.headers["content-security-policy"]
            self.assertIn("default-src 'self'", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertEqual(page.headers["x-content-type-options"], "nosniff")
            self.assertIn('<script src="/ui/assets/app.js" defer>', page.text)
            self.assertNotIn(payload, page.text)
            self.assertNotIn("onerror=", page.text)
            self.assertNotIn("<script>", page.text)

            script = client.get("/ui/assets/app.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("javascript", script.headers["content-type"])
            self.assertNotIn("innerHTML", script.text)
            self.assertNotIn("insertAdjacentHTML", script.text)
            self.assertNotIn("outerHTML", script.text)
            self.assertNotIn("document.write", script.text)
            self.assertIn("textContent", script.text)
            self.assertIn("/events/stream", script.text)
            self.assertIn("/approval/apply", script.text)
            self.assertIn("trace?before=", script.text)
            self.assertIn("new EventSource", script.text)
            self.assertIn("trust-confirm", script.text)
            self.assertIn("local-trusted", page.text)
            self.assertIn("安全重试", script.text)
            self.assertIn("不是断点续跑", script.text)
            self.assertIn("inconsistent", script.text)

            styles = client.get("/ui/assets/app.css")
            self.assertEqual(styles.status_code, 200)
            self.assertIn("text/css", styles.headers["content-type"])

            traversal = client.get("/ui/assets/%2e%2e/index.html")
            self.assertNotEqual(traversal.status_code, 200)

    def test_project_catalog_uses_relative_controlled_paths(self):
        manager = self._manager()
        with self._client(manager) as client:
            response = client.get("/tasks/projects")
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            paths = [item["path"] for item in body["items"]]
            self.assertEqual(set(paths), {".", "demo"})
            self.assertNotIn("tests", paths)
            self.assertNotIn("venv", paths)
            self.assertNotIn(".hidden", paths)
            self.assertFalse(body["truncated"])
            self.assertEqual(body["total"], 2)
            for item in body["items"]:
                self.assertFalse(Path(item["path"]).is_absolute())
                self.assertNotIn(str(self.root), item["path"])
                self.assertRegex(item["project_id"], r"^[0-9a-f]{24}$")

            demo = next(item for item in body["items"] if item["path"] == "demo")
            self.assertEqual(demo["name"], "demo")
            self.assertEqual(demo["python_file_count"], 2)
            self.assertEqual(demo["test_file_count"], 1)
            self.assertTrue(demo["has_tests"])
            self.assertEqual(demo["markers"], ["pyproject.toml"])

            limited = client.get("/tasks/projects?limit=1").json()
            self.assertEqual(limited["total"], 1)
            self.assertTrue(limited["truncated"])
            self.assertEqual(limited["items"][0]["path"], ".")

    def test_project_catalog_empty_root_has_no_host_listing(self):
        empty = Path(self.temp.name) / "empty"
        empty.mkdir()
        manager = TaskManager(
            self.repository, project_root=empty,
            executor=patch_executor(), start_worker=False)
        self.addCleanup(manager.stop)
        body = manager.list_projects()
        self.assertEqual(body["items"], [])
        self.assertEqual(body["total"], 0)
        self.assertFalse(body["truncated"])

    def test_task_submission_and_status_query_from_ui_payload(self):
        manager = self._manager()
        objective = "修复 demo 项目 <script>alert('x')</script>"
        with self._client(manager) as client:
            response = client.post("/tasks", json={
                "project_path": "demo",
                "objective": objective,
                "engine": "multiagent",
                "timeout_seconds": 120,
                "client_request_id": "web-ui-0123456789abcdef",
            })
            self.assertEqual(response.status_code, 202, response.text)
            task_id = response.json()["task_id"]
            detail = client.get(f"/tasks/{task_id}")
            self.assertEqual(detail.status_code, 200)
            self.assertTrue(detail.headers["content-type"].startswith(
                "application/json"))
            self.assertEqual(detail.json()["objective"], objective)
            self.assertEqual(detail.json()["project_path"], str(self.demo.resolve()))
            self.assertEqual(detail.json()["status"], "queued")
            listing = client.get("/tasks?limit=10&offset=0").json()
            self.assertEqual(listing["total"], 1)
            self.assertEqual(listing["items"][0]["task_id"], task_id)

    def test_diff_approval_and_stale_version_rejection(self):
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="修复加法错误", engine="multiagent")
        self.assertEqual(manager.run_once()["status"], "completed")
        with self._client(manager) as client:
            detail = client.get(f"/tasks/{task['task_id']}").json()
            patch_id = detail["approvals"][0]["patch_id"]
            diff = client.get(f"/tasks/{task['task_id']}/diff").json()
            self.assertIn("app.py", diff["diff"])
            self.assertIn("return a + b", diff["diff"])

            approved = client.post(
                f"/tasks/{task['task_id']}/approval/approve",
                json={"patch_id": patch_id})
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["status"], "approved")

            # A source edit between approval and apply must invalidate evidence.
            (self.root / "app.py").write_text(
                "def add(a, b):\n    return a * b\n", encoding="utf-8")
            applied = client.post(
                f"/tasks/{task['task_id']}/approval/apply",
                json={"patch_id": patch_id})
            self.assertEqual(applied.status_code, 409, applied.text)
            self.assertIn("stale", applied.json()["detail"].lower())

            after = client.get(f"/tasks/{task['task_id']}").json()
            self.assertEqual(after["approvals"][0]["status"], "stale")
            self.assertEqual(after["status"], "needs_review")
            self.assertEqual(after["needs_attention"], None)
            self.assertIn("return a * b", (self.root / "app.py").read_text())

    def test_trace_before_pagination_does_not_duplicate_events(self):
        manager = self._manager()
        task = manager.submit_task(
            project_path=".", objective="长 Trace", engine="multiagent")
        for index in range(12):
            self.repository.append_lifecycle_event(
                task["task_id"], None, "tool", {"index": index})
        with self._client(manager) as client:
            progress = client.get(f"/tasks/{task['task_id']}/progress").json()
            newest = self.repository.list_events(
                task["task_id"], limit=1000)[-1]["sequence"]
            self.assertEqual(progress["latest_event_sequence"], newest)

            first = client.get(
                f"/tasks/{task['task_id']}/trace"
                f"?before={newest + 1}&limit=5").json()
            self.assertEqual(len(first["events"]), 5)
            self.assertEqual(first["events"][-1]["sequence"], newest)
            self.assertEqual(first["next_before"], first["events"][0]["sequence"])
            second = client.get(
                f"/tasks/{task['task_id']}/trace?before={first['next_before']}"
                "&limit=5").json()
            self.assertEqual(len(second["events"]), 5)
            first_sequences = {item["sequence"] for item in first["events"]}
            second_sequences = {item["sequence"] for item in second["events"]}
            self.assertFalse(first_sequences & second_sequences)
            self.assertLess(max(second_sequences), min(first_sequences))
            for page in (first, second):
                sequences = [item["sequence"] for item in page["events"]]
                self.assertEqual(sequences, sorted(sequences))


if __name__ == "__main__":
    unittest.main()
