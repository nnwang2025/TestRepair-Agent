"""Dynamic replanning with scripted role decisions over the real runtime.

The model is deterministic, but every subprocess, edit, checkpoint, rollback and
trace event is produced by the production runtime.  The scripted decisions only
choose which legal tool to call next and what to put in each candidate patch.
"""
from __future__ import annotations

from pathlib import Path
import json
import shutil
import tempfile
import unittest

from src.llm_client import ChatResponse, ToolCall
from src.runtime.engineering_tools import EngineeringTools
from src.runtime.multiagent import MultiAgentRunner, ROLES
from src.runtime.repair_contract import RepairContract
from src.runtime.workspace import Workspace


FIXTURES = Path(__file__).resolve().parents[1] / "evals" / "testrepair" / "fixtures"
CLAMP_FIXED = ("def clamp(value, low, high):\n    if value < low:\n        return low\n"
               "    if value > high:\n        return high\n    return value\n")
CLAMP_ALT = "def clamp(value, low, high):\n    return min(max(value, low), high)\n"
CLAMP_WRONG = ("def clamp(value, low, high):\n    if value < low:\n        return low\n"
               "    if value > high:\n        return high - 1\n    return value\n")


def observations(messages):
    return [json.loads(message["content"]) for message in messages
            if message["role"] == "tool"]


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


def plan_action():
    return "update_plan", {
        "objective": "Repair the visible failing clamp tests",
        "acceptance_criteria": ["target and regression tests pass"],
        "steps": ["run", "diagnose", "edit", "verify"], "task_type": "fix"}


def report_plan(messages):
    evidence_id = observations(messages)[-1]["evidence_id"]
    return "report", {"summary": "Plan saved", "evidence_ids": [evidence_id],
                      "findings": [], "verdict": "done"}


def delegate(role, objective):
    return "delegate", {"role": role, "objective": objective}


def last_check(messages):
    return next(item["check"] for item in reversed(observations(messages)) if "check" in item)


def submit_diagnosis(messages):
    report = observations(messages)[-1]
    return "submit_diagnosis", {
        "test_ids": report["failure_test_ids"],
        "failure_signatures": report["failure_signatures"],
        "suspected_files": ["clamp.py"], "suspected_symbols": ["clamp"],
        "root_cause_hypothesis": "The upper boundary returns the wrong limit.",
        "evidence_ids": [report["report_evidence_id"]] + [
            context["evidence_id"] for context in report["source_contexts"]]}


def strategy_rollback(messages):
    feedback = observations(messages)[-1]["latest_compact"]
    return "submit_repair_strategy", {
        "decision": "rollback_and_retry",
        "rationale": "The real test report shows a new failure signature after the edit",
        "evidence_ids": [feedback["test_run_id"]],
        "rollback_reason": "previous candidate changed the failure signature"}


def strategy_update(messages):
    return "submit_repair_strategy", {
        "decision": "update_hypothesis",
        "rationale": "The restored baseline failure identifies the upper-bound branch",
        "evidence_ids": [last_check(messages)["evidence_id"]],
        "plan_version": 1}


def report_with_check(messages):
    check = last_check(messages)
    return "report", {"summary": "Repair candidate verified against visible tests",
                      "evidence_ids": [check["evidence_id"]],
                      "findings": [], "verdict": "done"}


def report_revise(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed) if "check" in item)
    diff = next(item for item in reversed(observed) if item.get("files") and "evidence_id" in item)
    return "report", {
        "summary": "The patch passes but the reviewer requires a simpler implementation",
        "evidence_ids": [check["evidence_id"], diff["evidence_id"]],
        "findings": ["Replace the branch logic with a single bounded expression"],
        "verdict": "revise"}


def report_approved(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed) if "check" in item)
    diff = next(item for item in reversed(observed) if item.get("files") and "evidence_id" in item)
    return "report", {
        "summary": "Independent review passed on the current revision",
        "evidence_ids": [check["evidence_id"], diff["evidence_id"]],
        "findings": [], "verdict": "approved"}


def finish_needs_review(messages):
    ids = observations(messages)[-1].get("evidence_ids", [])
    return "finish", {"status": "needs_review",
                      "summary": "Feedback-driven repair candidate ready for human review",
                      "evidence_ids": ids}


class ReplanningTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-replan-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def fixture_copy(self) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-replan-fixture-")
        self.addCleanup(temporary.cleanup)
        destination = Path(temporary.name) / "tr-01"
        shutil.copytree(FIXTURES / "tr-01-clamp-boundary", destination,
                        ignore=shutil.ignore_patterns("__pycache__"))
        return destination

    def contract(self) -> RepairContract:
        return RepairContract(
            task_id="tr-01", project_id="tr-01", baseline_revision=None,
            target_tests=("test_clamp.ClampTests.test_above_range",),
            regression_tests=("test_clamp",), allowed_edit_paths=("clamp.py",),
            max_attempts=3)

    def tools(self, root: Path, contract: RepairContract) -> EngineeringTools:
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.enable_testrepair(contract)
        engine.update_plan("Repair clamp", ["targets and regressions pass"],
                           ["run", "diagnose", "edit", "verify"], "fix")
        return engine

    def diagnose(self, engine: EngineeringTools) -> None:
        report = engine.get_test_report()
        source = engine.read_file("clamp.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["clamp.py"], suspected_symbols=["clamp"],
            root_cause_hypothesis="The upper branch returns the lower limit.",
            evidence_ids=[report["report_evidence_id"], source["evidence_id"]])


class FeedbackReplanningTests(ReplanningTestBase):
    def test_feedback_strategy_rollback_and_new_attempt_enter_the_trace(self):
        fixture = self.fixture_copy()
        original = (fixture / "clamp.py").read_text(encoding="utf-8")
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair clamp using real feedback and record a strategy"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_diagnosis,
            ("write_file", {"path": "clamp.py", "content": CLAMP_WRONG}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_repair_feedback", {}),
            strategy_rollback,
            ("rollback_repair_attempt", {"rollback_reason": "new failure signature"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_diagnosis,
            strategy_update,
            ("write_file", {"path": "clamp.py", "content": CLAMP_FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_with_check,
        ])
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=50,
                                  max_seconds=120, max_worker_steps=25).run(
            "Repair the failing clamp tests using runtime feedback",
            str(fixture), repair_contract=self.contract())

        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual((fixture / "clamp.py").read_text(encoding="utf-8"), original)
        steps = [item["step"] for item in result["agent_trace"]]
        self.assertIn("修复反馈", steps)
        self.assertIn("修复策略", steps)
        self.assertIn("修复尝试回滚", steps)
        self.assertEqual([item["status"] for item in result["repair"]["attempts"]],
                         ["rolled_back", "passed"])
        feedback = result["repair_feedback"]
        self.assertEqual([item["decision"] for item in feedback["decisions"]],
                         ["rollback_and_retry", "update_hypothesis"])
        self.assertEqual(feedback["latest"]["report_status"], "passed")
        self.assertFalse(feedback["iteration_required"])
        self.assertEqual(result["pending_patch"]["status"], "needs_review")

    def test_reviewer_rejection_forces_a_new_attempt_then_approval(self):
        fixture = self.fixture_copy()
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Produce the first repair candidate"),
            delegate("reviewer", "Independently review the first candidate"),
            delegate("engineer", "Apply the review finding through a new legal attempt"),
            delegate("reviewer", "Independently review the revised candidate"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_diagnosis,
            ("write_file", {"path": "clamp.py", "content": CLAMP_FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_with_check,
            # Second delegation: discard the rejected candidate and reconfirm.
            ("rollback_repair_attempt", {"rollback_reason": "review requested a revision"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_diagnosis,
            ("write_file", {"path": "clamp.py", "content": CLAMP_ALT}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_with_check,
        ])
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_revise,
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_approved,
        ])
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=60,
                                  max_seconds=180, max_worker_steps=25).run(
            "Repair the failing clamp tests and address review findings",
            str(fixture), repair_contract=self.contract())

        self.assertEqual(result["status"], "needs_review", result["answer"])
        attempts = result["repair"]["attempts"]
        self.assertEqual([item["status"] for item in attempts], ["rolled_back", "passed"])
        self.assertEqual(len(result["repair"]["diagnoses"]), 2)
        steps = [item["step"] for item in result["agent_trace"]]
        self.assertIn("修复尝试回滚", steps)
        self.assertIn("任务回报", steps)
        revise_reports = [item for item in result["agent_trace"]
                          if item["step"] == "任务回报"
                          and item["detail"].get("report", {}).get("verdict") == "revise"]
        self.assertTrue(revise_reports)


class SafetyBoundaryTests(ReplanningTestBase):
    def test_invalid_strategy_arguments_do_not_change_state(self):
        root = self.project({
            "clamp.py": "def clamp(value, low, high):\n    return value\n",
            "tests/test_clamp.py": (
                "import unittest\nfrom clamp import clamp\n"
                "class ClampTests(unittest.TestCase):\n"
                "    def test_above_range(self): self.assertEqual(clamp(12, 0, 10), 10)\n"),
        })
        engine = self.tools(root, self.contract())
        check = engine.run_check("unittest", "tests")["check"]
        invalid = engine.execute("submit_repair_strategy", {
            "decision": "rewrite_everything", "rationale": "bypass",
            "evidence_ids": [check["evidence_id"]]})
        self.assertFalse(invalid["ok"])
        missing_rationale = engine.execute("submit_repair_strategy", {
            "decision": "explore", "evidence_ids": [check["evidence_id"]]})
        self.assertFalse(missing_rationale["ok"])
        missing_evidence = engine.execute("submit_repair_strategy", {
            "decision": "explore", "rationale": "look", "evidence_ids": []})
        self.assertFalse(missing_evidence["ok"])
        self.assertEqual(engine.get_repair_feedback()["decisions"], [])

    def test_protected_test_edit_is_refused_but_rollback_state_is_intact(self):
        root = self.project({
            "clamp.py": "def clamp(value, low, high):\n    return value\n",
            "tests/test_clamp.py": (
                "import unittest\nfrom clamp import clamp\n"
                "class ClampTests(unittest.TestCase):\n"
                "    def test_above_range(self): self.assertEqual(clamp(12, 0, 10), 10)\n"),
        })
        engine = self.tools(root, self.contract())
        engine.run_check("unittest", "tests")
        self.diagnose(engine)
        engine.write_file("clamp.py", CLAMP_WRONG)
        denied = engine.execute("write_file", {"path": "tests/test_clamp.py",
                                               "content": "# weakened\n"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "protected_test_or_config")
        self.assertEqual(len(engine.repair_state.attempts), 1)
        self.assertEqual((root / "tests/test_clamp.py").read_text(encoding="utf-8").count(
            "assertEqual"), 1)

    def test_non_repair_mode_keeps_its_original_result_shape(self):
        root = self.project({"app.py": "VALUE = 1\n"})
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.update_plan("Change a value", ["value updated"], ["edit"], "engineering")
        engine.write_file("app.py", "VALUE = 2\n")
        self.assertIsNone(engine.repair_state)
        self.assertIsNone(engine.repair_controller)
        result = engine.finish("needs_review", "Candidate ready", [], [])
        self.assertTrue(result["accepted"])
        self.assertNotIn("repair", engine.verification())
        self.assertEqual(workspace.changes()[0]["file"], "app.py")


if __name__ == "__main__":
    unittest.main()
