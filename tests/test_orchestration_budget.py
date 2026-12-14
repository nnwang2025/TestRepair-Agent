"""Deterministic Supervisor routing, budget and progress tests.

Every file change and test process is real; only the model decisions are
scripted.  These tests pin the state-driven routing added after the real Click
runs: a validated diagnosis routes to the engineer, exploration is budgeted,
delivery calls are reserved, and repeated no-progress delegations terminate.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from src.llm_client import ChatResponse, ToolCall
from src.runtime.engineering_tools import CONTRACT_ACCEPTANCE_CRITERIA
from src.runtime.multiagent import MultiAgentRunner, ROLES
from src.runtime.repair_contract import RepairContract


BUGGY = "def add(a, b):\n    return a - b\n"
WRONG = "def add(a, b):\n    return a * b\n"
FIXED = "def add(a, b):\n    return a + b\n"
CALC_TEST = (
    "import unittest\nfrom calc import add\n"
    "class CalcTests(unittest.TestCase):\n"
    "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
)


def observations(messages):
    return [json.loads(message["content"]) for message in messages if message["role"] == "tool"]


class ScriptedModel:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.messages = []

    def chat_with_tools_multi_turn(self, messages, tools, **kwargs):
        self.messages.append(messages)
        action = next(self.actions)
        action = action(messages) if callable(action) else action
        if isinstance(action, ChatResponse):
            return action
        name, arguments = action
        return ChatResponse(content=None, tool_calls=[
            ToolCall(f"call-{len(self.messages)}", name, arguments)],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})


def delegate(role, objective):
    return "delegate", {"role": role, "objective": objective, "evidence_ids": []}


def plan_action():
    return "update_plan", {
        "objective": "Replan after new evidence",
        "acceptance_criteria": ["targets pass"],
        "steps": ["run", "diagnose", "edit", "verify"],
        "task_type": "fix",
    }


def report_plan(messages):
    evidence_id = observations(messages)[-1]["evidence_id"]
    return "report", {"summary": "Plan saved", "evidence_ids": [evidence_id],
                      "findings": [], "verdict": "done"}


def submit_diagnosis(messages):
    observed = observations(messages)
    report = next(item for item in reversed(observed) if "failure_test_ids" in item)
    source = next(item for item in reversed(observed)
                  if item.get("content") and item.get("evidence_id"))
    return "submit_diagnosis", {
        "test_ids": report["failure_test_ids"],
        "failure_signatures": report["failure_signatures"],
        "suspected_files": ["calc.py"],
        "suspected_symbols": ["add"],
        "root_cause_hypothesis": "The implementation subtracts instead of adding.",
        "evidence_ids": [report["report_evidence_id"], source["evidence_id"]],
    }


def report_blocked(messages):
    return "report", {"summary": "No diagnosis was submitted",
                      "evidence_ids": [], "findings": ["incomplete"], "verdict": "blocked"}


def report_diagnostic(messages):
    check = next(item["check"] for item in reversed(observations(messages))
                 if "check" in item)
    return "report", {"summary": "Diagnosis only", "evidence_ids": [check["evidence_id"]],
                      "findings": [], "verdict": "done"}


def report_with_check(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed) if "check" in item)
    diff = next(item for item in reversed(observed)
                if "files" in item and item.get("evidence_id"))
    return "report", {"summary": "Repair verified", "evidence_ids": [
        check["evidence_id"], diff["evidence_id"]], "findings": [], "verdict": "done"}


def reviewer_approved(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed) if "check" in item)
    diff = next(item for item in reversed(observed)
                if "files" in item and item.get("evidence_id"))
    return "report", {"summary": "Independent review passed",
                      "evidence_ids": [check["evidence_id"], diff["evidence_id"]],
                      "findings": [], "verdict": "approved"}


def finish_completed(messages):
    ids = observations(messages)[-1].get("evidence_ids", [])
    return "finish", {
        "status": "completed",
        "summary": "Verified and delivered for human approval",
        "evidence_ids": ids,
        "criteria_results": [
            {"criterion": criterion, "met": True, "evidence_ids": ids}
            for criterion in CONTRACT_ACCEPTANCE_CRITERIA
        ],
    }


def finish_blocked(messages):
    return "finish", {"status": "blocked", "evidence_ids": [],
                      "summary": "Controlled stop: no further progress"}


class OrchestrationBudgetTests(unittest.TestCase):
    def project(self) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-orchestration-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "calc.py").write_text(BUGGY, encoding="utf-8")
        (root / "tests").mkdir()
        (root / "tests/test_calc.py").write_text(CALC_TEST, encoding="utf-8")
        return root

    def contract(self) -> RepairContract:
        return RepairContract(
            task_id="tr-orchestration", project_id="calc", baseline_revision=None,
            target_tests=("test_calc.CalcTests.test_add",),
            regression_tests=("test_calc",),
            allowed_edit_paths=("calc.py",), max_attempts=2)

    def run_models(self, root: Path, models, *, max_steps=30,
                   max_worker_steps=10, max_seconds=60):
        return MultiAgentRunner(
            llm_factory=models.__getitem__, max_steps=max_steps,
            max_seconds=max_seconds, max_worker_steps=max_worker_steps).run(
            "Repair the failing test", str(root), repair_contract=self.contract())

    def test_diagnosis_plan_edit_tests_reviewer_and_finish(self):
        root = self.project()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("engineer", "Run target tests, diagnose, edit and verify"),
            delegate("planner", "Try an unnecessary replan after diagnosis"),
            delegate("reviewer", "Independently review the current candidate"),
            finish_completed,
        ])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            ("read_file", {"path": "calc.py"}),
            report_blocked,          # rejected: no diagnosis after a failing report
            submit_diagnosis,        # seeds the runtime contract plan
            ("write_file", {"path": "calc.py", "content": FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_with_check,
        ])
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            reviewer_approved,
        ])
        result = self.run_models(root, models)

        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]},
                         {"calc.py"})
        self.assertEqual((root / "calc.py").read_text(encoding="utf-8"), BUGGY)
        self.assertEqual(list(result["plan"]["acceptance_criteria"]),
                         list(CONTRACT_ACCEPTANCE_CRITERIA))
        self.assertEqual(result["plan"]["version"], 1)
        self.assertEqual([item["status"] for item in result["repair"]["attempts"]],
                         ["passed"])
        self.assertIn(":reviewer",
                      result["verification"]["independent_review"]["agent_id"])
        agents = {item["role"]: item for item in result["agents"]}
        self.assertEqual(agents["planner"]["model_calls"], 0)
        self.assertEqual(agents["explorer"]["model_calls"], 0)
        self.assertGreater(agents["engineer"]["model_calls"], 0)
        self.assertGreater(agents["reviewer"]["model_calls"], 0)
        self.assertEqual(result["metrics"]["delegations_by_role"]["planner"], 0)
        self.assertEqual(result["metrics"]["delegations_by_role"]["engineer"], 1)
        self.assertEqual(result["metrics"]["delegations_by_role"]["reviewer"], 1)
        self.assertEqual(result["metrics"]["no_progress_delegations"], 0)

        report_errors = [item for item in result["agent_trace"]
                         if item["step"] == "工具执行"
                         and item["detail"].get("tool") == "report"
                         and item["detail"].get("is_error")]
        self.assertTrue(any("no validated diagnosis" in
                            str(item["detail"].get("observation"))
                            for item in report_errors))
        planner_errors = [item for item in result["agent_trace"]
                          if item["step"] == "工具执行"
                          and item["detail"].get("tool") == "delegate"
                          and item["detail"].get("is_error")]
        self.assertTrue(any("current attempt passed" in
                            str(item["detail"].get("observation"))
                            for item in planner_errors))

    def test_validated_diagnosis_blocks_planner_before_any_attempt(self):
        root = self.project()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("engineer", "Diagnose the real failure"),
            delegate("planner", "Try to replan before the first edit"),
            delegate("engineer", "Implement and verify the diagnosed fix"),
            delegate("reviewer", "Independently review the current candidate"),
            finish_completed,
        ])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            ("read_file", {"path": "calc.py"}),
            submit_diagnosis,
            report_diagnostic,
            ("write_file", {"path": "calc.py", "content": FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_with_check,
        ])
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            reviewer_approved,
        ])
        result = self.run_models(root, models)

        self.assertEqual(result["status"], "completed", result["answer"])
        errors = [item for item in result["agent_trace"]
                  if item["step"] == "工具执行"
                  and item["detail"].get("tool") == "delegate"
                  and item["detail"].get("is_error")]
        self.assertTrue(any("validated diagnosis is active" in
                            str(item["detail"].get("observation"))
                            for item in errors))
        agents = {item["role"]: item for item in result["agents"]}
        self.assertEqual(agents["planner"]["model_calls"], 0)
        self.assertEqual(result["metrics"]["delegations_by_role"]["engineer"], 2)
        self.assertEqual(result["metrics"]["delegations_by_role"]["planner"], 0)

    def test_failed_attempt_allows_replanning(self):
        root = self.project()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("engineer", "Diagnose and try a candidate"),
            delegate("planner", "Replan after a real failed attempt"),
            finish_blocked,
        ])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            ("read_file", {"path": "calc.py"}),
            submit_diagnosis,
            ("write_file", {"path": "calc.py", "content": WRONG}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            report_blocked,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        result = self.run_models(root, models)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["repair"]["attempts"][0]["status"], "failed")
        agents = {item["role"]: item for item in result["agents"]}
        self.assertGreater(agents["planner"]["model_calls"], 0)
        self.assertEqual(result["metrics"]["delegations_by_role"]["planner"], 1)
        self.assertNotEqual(result["status"], "completed")

    def test_budget_reserve_blocks_exploration_without_calling_worker(self):
        root = self.project()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            finish_blocked,
        ])
        result = self.run_models(
            root, models, max_steps=8, max_worker_steps=4)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(models["planner"].messages, [])
        self.assertEqual(result["metrics"]["delegations_by_role"]["planner"], 0)
        errors = [item for item in result["agent_trace"]
                  if item["step"] == "工具执行"
                  and item["detail"].get("tool") == "delegate"
                  and item["detail"].get("is_error")]
        self.assertTrue(any("reserved for engineering" in
                            str(item["detail"].get("observation"))
                            for item in errors))
        self.assertIsNone(result["pending_patch"])

    def test_repeated_delegations_without_progress_terminate(self):
        root = self.project()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("planner", "Define acceptance criteria again"),
            delegate("planner", "Define acceptance criteria a third time"),
            finish_blocked,
        ])
        models["planner"] = ScriptedModel([report_blocked, report_blocked, report_blocked])
        result = self.run_models(
            root, models, max_steps=40, max_worker_steps=6)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(len(models["planner"].messages), 3)
        self.assertEqual(result["metrics"]["delegations_by_role"]["planner"], 3)
        self.assertEqual(result["metrics"]["no_progress_delegations"], 3)
        self.assertIn("Repeated worker delegations",
                      str(result["metrics"]["termination_reason"]))
        self.assertIsNone(result["pending_patch"])


if __name__ == "__main__":
    unittest.main()
