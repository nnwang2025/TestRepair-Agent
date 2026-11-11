from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.llm_client import ChatResponse, ToolCall
from src.runtime.autonomous import AutonomousRunner
from src.runtime.engineering_tools import EngineeringTools, run_bounded_command
from src.runtime.workspace import Workspace


class ScriptedModel:
    """Select scripted actions, but consume real tools and subprocess feedback.

    These tests measure executor correctness, not an LLM's engineering ability.
    """
    def __init__(self, actions):
        self.actions = iter(actions)
        self.messages = []
        self.calls = 0

    def chat_with_tools_multi_turn(self, messages, **kwargs):
        self.messages.append(messages)
        self.calls += 1
        action = next(self.actions)
        if callable(action):
            action = action(messages)
        if isinstance(action, ChatResponse):
            return action
        name, args = action
        return ChatResponse(content=None, tool_calls=[ToolCall(f"call-{self.calls}", name, args)],
                            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})


def plan(task_type="fix"):
    return {"objective": "Make addition work", "acceptance_criteria": ["addition returns the sum"],
            "steps": ["reproduce", "change implementation", "run tests"], "task_type": task_type}


def finish(status="completed", evidence="e5"):
    return {"status": status, "summary": "Addition fixed and tested", "evidence_ids": [evidence],
            "criteria_results": [{"criterion": "addition returns the sum", "met": True,
                                  "evidence_ids": [evidence]}]}


class AutonomousTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mda-agent-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "calculator.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_add.py").write_text(
            "import unittest\nfrom calculator import add\n"
            "class AdditionTests(unittest.TestCase):\n"
            "    def test_positive(self): self.assertEqual(add(2, 3), 5)\n"
            "    def test_negative(self): self.assertEqual(add(-2, -3), -5)\n", encoding="utf-8")

    def tools(self, **kwargs):
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        return EngineeringTools(workspace, **kwargs)

    def run_model(self, actions, **kwargs):
        model = ScriptedModel(actions)
        result = AutonomousRunner(llm=model, **kwargs).run("Fix addition", str(self.root))
        return result, model

    def test_real_test_feedback_drives_multifile_correction(self):
        def respond_to_failure(messages):
            observation = json.loads(messages[-1]["content"])
            self.assertFalse(observation["check"]["success"])
            self.assertIn("AssertionError", observation["check"]["output"])
            revised = plan()
            revised["steps"] = ["The helper multiplies instead of adding; correct helper", "rerun both cases"]
            return "update_plan", revised

        actions = [
            ("read_file", {"path": "calculator.py"}),
            ("update_plan", plan()),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("write_file", {"path": "arithmetic.py", "content": "def sum_values(a, b):\n    return a * b\n"}),
            ("write_file", {"path": "calculator.py", "content": "from arithmetic import sum_values\ndef add(a, b):\n    return sum_values(a, b)\n"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            respond_to_failure,
            ("read_file", {"path": "arithmetic.py"}),
            ("replace_text", {"path": "arithmetic.py", "old_text": "a * b", "new_text": "a + b"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            ("finish", finish()),
        ]
        result, model = self.run_model(actions)
        self.assertEqual(result["status"], "completed", result["answer"])
        checks = result["verification"]["checks"]
        self.assertEqual([c["success"] for c in checks], [False, False, True])
        self.assertTrue(checks[0]["baseline"])
        self.assertEqual(result["plan"]["version"], 2)
        self.assertEqual({c["file"] for c in result["pending_patch"]["changes"]}, {"calculator.py", "arithmetic.py"})
        self.assertFalse((self.root / "arithmetic.py").exists())
        self.assertIn("a - b", (self.root / "calculator.py").read_text())
        self.assertEqual(result["metrics"]["token_usage"]["total_tokens"], model.calls * 15)
        self.assertTrue(result["metrics"]["usage_complete"])
        from src.api.schemas import AskResponse
        response = AskResponse(**result)
        self.assertEqual(response.evidence[0]["id"], "e1")

    def test_feature_addition_preserves_old_behavior_and_runs_new_tests(self):
        criterion = "provide multiplication while preserving addition"
        (self.root / "calculator.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        feature_plan = {"objective": "Add multiplication", "task_type": "feature",
                        "acceptance_criteria": [criterion], "steps": ["check baseline", "add feature and regression", "verify"]}
        actions = [
            ("update_plan", feature_plan),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("write_file", {"path": "multiplication.py", "content": "def multiply(a, b):\n    return a * b\n"}),
            ("write_file", {"path": "tests/test_multiply.py", "content": "import unittest\nfrom multiplication import multiply\nclass TestMultiply(unittest.TestCase):\n    def test_product(self): self.assertEqual(multiply(3,4),12)\n"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            ("finish", {"status": "completed", "summary": "Added and verified multiplication", "evidence_ids": ["e2"],
                        "criteria_results": [{"criterion": criterion, "met": True, "evidence_ids": ["e2"]}]}),
        ]
        result, _ = self.run_model(actions)
        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertEqual(result["planner_type"], "feature")
        self.assertEqual([c["tests_run"] for c in result["verification"]["checks"]], [2, 3])

    def test_previous_revision_pass_does_not_verify_new_edit(self):
        tools = self.tools()
        tools.update_plan(**plan())
        tools.replace_text("calculator.py", "a - b", "a + b")
        check = tools.run_check("unittest", "tests")["check"]
        self.assertTrue(check["success"])
        tools.replace_text("calculator.py", "a + b", "a * b")
        tools.get_diff()
        reply = tools.execute("finish", finish(evidence=check["evidence_id"]))
        self.assertFalse(reply["ok"])
        self.assertIn("CURRENT revision", reply["error"])
        self.assertEqual(tools.verification()["stale_check_count"], 1)

    def test_syntax_only_is_reviewable_but_not_complete(self):
        tools = self.tools(allow_commands=False)
        tools.update_plan(**plan())
        tools.replace_text("calculator.py", "a - b", "a + b")
        check = tools.run_check("syntax")["check"]
        tools.get_diff()
        self.assertTrue(check["success"])
        self.assertFalse(tools.execute("finish", finish(evidence=check["evidence_id"]))["ok"])
        self.assertFalse(tools.execute("run_check", {"kind": "unittest", "target": "tests"})["ok"])
        self.assertTrue(tools.execute("finish", finish("needs_review", check["evidence_id"]))["ok"])

    def test_readonly_analysis_cannot_edit(self):
        tools = self.tools()
        tools.update_plan(**plan("analysis"))
        self.assertFalse(tools.execute("write_file", {"path": "new.py", "content": "pass"})["ok"])
        observation = tools.read_file("calculator.py")
        self.assertTrue(tools.execute("finish", finish(evidence=observation["evidence_id"]))["ok"])

    def test_zero_or_all_skipped_tests_never_establish_behavior(self):
        tools = self.tools()
        tools.update_plan(**plan())
        tools.write_file("empty_tests/test_empty.py", "# no tests\n")
        zero = tools.run_check("unittest", "empty_tests")["check"]
        self.assertEqual(zero["tests_run"], 0)
        self.assertFalse(zero["behavioral"])
        tools.write_file("skipped/test_skip.py", "import unittest\n@unittest.skip('skip')\nclass TestSkipped(unittest.TestCase):\n    def test_skip(self): pass\n")
        skipped = tools.run_check("unittest", "skipped")["check"]
        self.assertFalse(skipped["behavioral"])

    def test_existing_tests_cannot_be_weakened(self):
        tools = self.tools()
        tools.update_plan(**plan())
        for name, args in [
            ("write_file", {"path": "tests/test_add.py", "content": "# all good"}),
            ("delete_file", {"path": "tests/test_add.py"}),
            ("replace_text", {"path": "tests/test_add.py", "old_text": "5", "new_text": "-1"}),
        ]:
            self.assertFalse(tools.execute(name, args)["ok"])
        (tools.root / "tests" / "test_add.py").write_text("# modified by a process", encoding="utf-8")
        self.assertTrue(tools.verification()["protected_tests_changed"])

    def test_command_modifying_source_invalidates_its_own_verification(self):
        tools = self.tools()
        tools.update_plan(**plan())
        tools.write_file("mutation/test_mutate.py", "import unittest\nfrom pathlib import Path\nclass TestMutation(unittest.TestCase):\n    def test_mutation(self): Path('generated.py').write_text('X=1')\n")
        check = tools.run_check("unittest", "mutation")["check"]
        self.assertTrue(check["workspace_changed_during_check"])
        self.assertFalse(check["success"])

    def test_path_and_argument_boundaries(self):
        tools = self.tools()
        tools.update_plan(**plan())
        for path in ("../outside.py", "C:/outside.py", ".env", ".git/config", "file:stream", "dist/generated.py", ".minidevagent/config", "CON", ".env.example"):
            with self.subTest(path=path):
                result = tools.execute("write_file", {"path": path, "content": "pass"})
                self.assertFalse(result["ok"], result)
        for tool, args in [("run_shell", {"command": "echo hello"}),
                           ("read_file", {"path": "calculator.py", "start_line": True}),
                           ("run_check", {"kind": "unittest", "args": ["-c", "danger"]}),
                           ("run_check", {"kind": "other"}), ("read_file", [])]:
            self.assertFalse(tools.execute(tool, args)["ok"])

    def test_replacement_preserves_crlf_and_encoding(self):
        (self.root / "encoded.py").write_bytes(b"# coding: latin-1\r\nname = 'caf\xe9'\r\nvalue = 1\r\n")
        tools = self.tools()
        tools.update_plan(**plan())
        tools.replace_text("encoded.py", "value = 1", "value = 2")
        data = (tools.root / "encoded.py").read_bytes()
        self.assertEqual(data, b"# coding: latin-1\r\nname = 'caf\xe9'\r\nvalue = 2\r\n")

    def test_repeated_unchanged_actions_stop(self):
        result, _ = self.run_model([("list_files", {})] * 4)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["metrics"]["tool_calls"], 3)

    def test_budget_and_empty_model_response_are_not_success(self):
        result, _ = self.run_model([("list_files", {})], max_steps=1)
        self.assertEqual(result["status"], "budget_exhausted")
        result, _ = self.run_model([ChatResponse(content="")])
        self.assertEqual(result["status"], "failed")

    def test_free_text_cannot_bypass_finish_gate(self):
        result, _ = self.run_model([ChatResponse(content="I finished everything")], max_steps=1)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertIn("budget_exhausted", result["answer"])

    def test_service_error_is_preserved_in_failure_reason(self):
        result, _ = self.run_model([ChatResponse(content="", finish_reason="error", error="APITimeoutError: Request timed out")])
        self.assertEqual(result["status"], "failed")
        self.assertIn("APITimeoutError", result["metrics"]["termination_reason"])

    def test_model_error_keeps_incomplete_patch_reviewable(self):
        result, _ = self.run_model([("update_plan", plan()),
                                   ("write_file", {"path": "new.py", "content": "X=1\n"})])
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["pending_patch"])
        self.assertFalse((self.root / "new.py").exists())

    def test_unknown_tool_error_is_returned_to_model(self):
        def after_error(messages):
            self.assertIn("Unknown tool", messages[-1]["content"])
            return "finish", {"status": "blocked", "summary": "Missing required capability", "evidence_ids": []}
        result, _ = self.run_model([("nonexistent", {}), after_error])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["metrics"]["tool_errors"], 1)

    def test_context_compaction_preserves_complete_tool_groups(self):
        tools = self.tools()
        runner = AutonomousRunner(llm=object(), max_context_chars=8000)
        base = [{"role": "system", "content": "small prompt"}, {"role": "user", "content": "task"}]
        groups = [[{"role": "assistant", "tool_calls": [{"id": f"c{i}", "function": {"name": "read_file", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * 1200}] for i in range(10)]
        messages, removed = runner._messages(base, groups, tools, 10)
        self.assertGreater(removed, 0)
        announced = set()
        for message in messages:
            if message["role"] == "assistant":
                announced.update(call["id"] for call in message["tool_calls"])
            if message["role"] == "tool":
                self.assertIn(message["tool_call_id"], announced)

    def test_test_process_credentials_removed_and_timeout_bounded(self):
        tools = self.tools()
        tools.update_plan(**plan())
        tools.write_file("environment/test_environment.py", "import os, unittest\nclass TestEnvironment(unittest.TestCase):\n    def test_secret(self): self.assertNotIn('OPENAI_API_KEY', os.environ)\n")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key-never-pass"}):
            result = tools.run_check("unittest", "environment")["check"]
        self.assertTrue(result["success"], result["output"])
        tools.write_file("timeout/test_timeout.py", "import time, unittest\nclass TestTimeout(unittest.TestCase):\n    def test_wait(self): time.sleep(30)\n")
        started = time.monotonic()
        result = tools.run_check("unittest", "timeout", timeout_seconds=1)["check"]
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["success"])
        self.assertLess(time.monotonic() - started, 10)

    def test_src_layout_imports_candidate_code(self):
        (self.root / "src" / "unique_package").mkdir(parents=True)
        (self.root / "src/unique_package/__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
        tools = self.tools()
        tools.update_plan(**plan())
        tools.write_file("src_checks/test_package.py", "import unittest\nfrom unique_package import VALUE\nclass TestPackage(unittest.TestCase):\n    def test_value(self): self.assertEqual(VALUE,42)\n")
        check = tools.run_check("unittest", "src_checks")["check"]
        self.assertTrue(check["success"], check["output"])


if __name__ == "__main__":
    unittest.main()
