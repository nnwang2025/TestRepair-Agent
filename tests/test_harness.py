from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.runtime.harness import HarnessRuntime, SessionBusyError
from src.runtime.workspace import Workspace, StalePatchError


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"TOOL_ONLY": "true", "AGENT_ENGINE": "auto"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="minidev-harness-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.root / "config.txt").write_text("keep user config", encoding="utf-8")
        self.harness = HarnessRuntime()
        self.harness.create_session(str(self.root), "s")

    def candidate(self, status="completed"):
        with Workspace(str(self.root)) as workspace:
            (workspace.root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (workspace.root / "new.py").write_text("VERSION = 1\n", encoding="utf-8")
            changes = workspace.export_patch("Fix addition")
        return {"run_id": changes["run_id"], "status": status,
                "planner_type": "code_fix", "skill": "MultiAgentEngineering",
                "agents": [{"role": "reviewer", "model_calls": 3}],
                "handoffs": [{"role": "reviewer", "status": "approved"}],
                "skills_used": ["CodeFixSkill"],
                "answer": "candidate ready", "files_used": ["app.py"], "evidence": ["app.py:2"],
                "agent_trace": [{"step": "tool", "detail": {"tool": "read_file"}}],
                "pending_patch": changes, "verification": {"candidate_revision": changes["candidate_revision"]}}

    def ask_candidate(self, status="completed"):
        result = self.candidate(status)
        self.harness.planner.llm = Mock(enabled=True)
        self.harness.planner.plan = Mock(side_effect=AssertionError("autonomous must plan in loop"))
        with patch("src.runtime.multiagent.MultiAgentRunner") as runner:
            runner.return_value.run.return_value = result
            response = self.harness.ask("s", "修复加法错误")
            runner.return_value.run.assert_called_once()
        return response

    def test_auto_uses_multiagent_runner_and_applies_reviewed_batch(self):
        response = self.ask_candidate()
        self.assertIn("a - b", (self.root / "app.py").read_text())
        self.assertFalse((self.root / "new.py").exists())
        self.assertEqual(response["engine"], "multiagent")
        audit = json.loads(Path(response["audit_path"]).read_text(encoding="utf-8"))
        self.assertTrue(audit["agent_trace"])
        with self.assertRaises(ValueError):
            self.harness.apply_pending_patch("s", "wrong-id")
        result = self.harness.apply_pending_patch("s", response["pending_patch"]["patch_id"])
        self.assertTrue(result["applied"])
        self.assertIn("a + b", (self.root / "app.py").read_text())
        self.assertTrue((self.root / "new.py").exists())
        self.assertEqual((self.root / "config.txt").read_text(), "keep user config")
        self.assertFalse(self.harness.apply_pending_patch("s")["applied"])

    def test_pending_patch_is_not_silently_replaced(self):
        response = self.ask_candidate()
        with self.assertRaises(ValueError):
            self.harness.ask("s", "another task")
        self.harness.discard_pending_patch("s", response["pending_patch"]["patch_id"])
        self.assertNotIn("pending_patch", self.harness.sessions["s"].metadata)
        self.assertIn("a - b", (self.root / "app.py").read_text())

    def test_blocked_candidate_cannot_be_applied(self):
        response = self.ask_candidate("budget_exhausted")
        with self.assertRaises(ValueError):
            self.harness.apply_pending_patch("s", response["pending_patch"]["patch_id"])

    def test_external_dependency_change_rejects_whole_batch(self):
        response = self.ask_candidate()
        (self.root / "config.txt").write_text("user changed config", encoding="utf-8")
        with self.assertRaises(StalePatchError):
            self.harness.apply_pending_patch("s", response["pending_patch"]["patch_id"])
        self.assertIn("a - b", (self.root / "app.py").read_text())
        self.assertFalse((self.root / "new.py").exists())

    def test_contract_with_no_model_is_blocked_not_silently_legacy(self):
        from src.runtime.repair_contract import RepairContract

        contract = RepairContract.from_mapping({
            "task_id": "contract-no-model", "project_id": "p",
            "target_tests": ["app"], "regression_tests": ["app"],
            "allowed_edit_paths": ["app.py"],
        })
        result = self.harness.ask(
            "s", "这个项目是什么", engine="auto", repair_contract=contract)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["engine"], "multiagent")
        self.assertIsNone(result.get("repair"))

    def test_cli_repeated_questions_report_refusal_without_traceback(self):
        import src.main as cli

        with patch.object(cli, "HarnessRuntime") as harness, \
                patch.object(cli, "_ask_and_maybe_apply",
                             side_effect=ValueError("pending patch")) as ask:
            cli.run_cli(str(self.root), session_id="cli", questions=["a", "b"])
        self.assertEqual(ask.call_count, 2)

    def test_no_model_reports_blocked_for_engineering(self):
        result = self.harness.ask("s", "实现分页功能")
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["pending_patch"])
        self.assertEqual(result["engine"], "multiagent")
        result = self.harness.ask("s", "explain", engine="multiagent")
        self.assertEqual(result["status"], "blocked")
        result = self.harness.ask("s", "explain", engine="autonomous")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["engine"], "autonomous")

    def test_explicit_single_agent_comparison_is_preserved(self):
        self.harness.planner.llm = Mock(enabled=True)
        with patch("src.runtime.autonomous.AutonomousRunner") as runner:
            candidate = self.candidate()
            candidate["skill"] = "AutonomousEngineering"
            runner.return_value.run.return_value = candidate
            result = self.harness.ask("s", "fix add", engine="autonomous")
            runner.return_value.run.assert_called_once()
            self.assertEqual(result["engine"], "autonomous")

    def test_session_creation_does_not_discard_pending_or_rebind(self):
        response = self.ask_candidate()
        self.harness.create_session(str(self.root), "s")
        self.assertEqual(self.harness.sessions["s"].metadata["pending_patch"], response["pending_patch"])
        (self.root / "other").mkdir()
        with self.assertRaises(ValueError):
            self.harness.create_session(str(self.root / "other"), "s")

    def test_overlapping_session_actions_rejected(self):
        with self.harness._session_guard("s"):
            with self.assertRaises(SessionBusyError):
                self.harness.ask("s", "project overview")

    def test_index_accepts_python_declared_encoding(self):
        from src.tools.file_tools import build_project_index
        (self.root / "latin.py").write_bytes(b"# coding: latin-1\nname = 'caf\xe9'\n")
        index = build_project_index(str(self.root))
        self.assertTrue(any(item["path"] == "latin.py" for item in index["files"]))

    def test_api_roundtrip_trace_and_patch_identity(self):
        from fastapi.testclient import TestClient
        from src.api.app import create_app
        app = create_app()
        app.state.harness = self.harness
        response = self.candidate()
        self.harness.planner.llm = Mock(enabled=True)
        with TestClient(app) as client, patch("src.runtime.multiagent.MultiAgentRunner") as runner:
            runner.return_value.run.return_value = response
            answer = client.post("/ask", json={"session_id": "s", "question": "fix add", "trace": False, "engine": "multiagent"})
            self.assertEqual(answer.status_code, 200, answer.text)
            payload = answer.json()
            self.assertEqual(payload["agent_trace"], [])
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["skills_used"], ["CodeFixSkill"])
            self.assertEqual(payload["agents"][0]["role"], "reviewer")
            self.assertEqual(payload["handoffs"][0]["status"], "approved")
            wrong = client.post("/patch/apply", json={"session_id": "s", "patch_id": "wrong"})
            self.assertEqual(wrong.status_code, 409)
            apply = client.post("/patch/apply", json={"session_id": "s", "patch_id": payload["pending_patch"]["patch_id"]})
            self.assertEqual(apply.status_code, 200, apply.text)
            self.assertTrue(apply.json()["applied"])


if __name__ == "__main__":
    unittest.main()
