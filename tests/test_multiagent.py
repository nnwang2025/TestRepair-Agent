"""Scripted decisions, real role loops, skills, candidate files and test processes.

These tests verify orchestration, never a model's task success rate.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from src.llm_client import ChatResponse, ToolCall
from src.runtime.multiagent import MultiAgentRunner, ROLES


CRITERION = "addition returns the sum"
PLAN = {"objective": "Fix addition", "acceptance_criteria": [CRITERION],
        "steps": ["inspect", "implement", "independently review"], "task_type": "fix"}


class RoleModel:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.messages = []
        self.tools = []

    def chat_with_tools_multi_turn(self, messages, tools, **kwargs):
        self.messages.append(messages)
        self.tools.append({tool.name for tool in tools})
        action = next(self.actions)
        action = action(messages) if callable(action) else action
        if isinstance(action, ChatResponse):
            return action
        name, arguments = action
        return ChatResponse(content=None, tool_calls=[ToolCall(f"call-{len(self.messages)}", name, arguments)],
                            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})


def observations(messages):
    return [json.loads(message["content"]) for message in messages if message["role"] == "tool"]


def runtime_state(messages):
    return next(json.loads(item["content"].split("\n", 1)[1]) for item in messages
                if item["role"] == "user" and item["content"].startswith("Runtime state"))


def delegate(role, **extra):
    return "delegate", {"role": role, "objective": f"Perform {role} work", **extra}


def report(verdict="done", findings=None, review=False):
    def action(messages):
        results = observations(messages)
        if review:
            diff = next(item for item in reversed(results) if "diff" in item and "evidence_id" in item)
            check = next(item for item in reversed(results) if "check" in item)
            ids = [diff["evidence_id"], check["check"]["evidence_id"]]
        else:
            last = results[-1]
            ids = last.get("evidence_ids", []) or ([last["evidence_id"]] if last.get("evidence_id") else
                    [last["check"]["evidence_id"]])
        return "report", {"summary": "Public evidence-backed report", "evidence_ids": ids,
                          "findings": findings or [], "verdict": verdict}
    return action


def finish(messages):
    ids = observations(messages)[-1]["evidence_ids"]
    return "finish", {"status": "completed", "summary": "Addition fixed and independently checked",
                      "evidence_ids": ids,
                      "criteria_results": [{"criterion": CRITERION, "met": True, "evidence_ids": ids}]}


def blocked(messages):
    return "finish", {"status": "blocked", "summary": "Cannot complete", "evidence_ids": []}


class MultiAgentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-team-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        self.original = "def add(a, b):\n    return a - b\n"
        (self.root / "calculator.py").write_text(self.original, encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_add.py").write_text(
            "import unittest\nfrom calculator import add\n"
            "class Addition(unittest.TestCase):\n"
            "    def test_positive(self): self.assertEqual(add(2,3),5)\n"
            "    def test_negative(self): self.assertEqual(add(-2,-3),-5)\n", encoding="utf-8")

    def run_team(self, scripts, **kwargs):
        models = {role: RoleModel(scripts.get(role, [])) for role in ROLES}
        response = MultiAgentRunner(llm_factory=models.__getitem__, **kwargs).run("Fix addition", str(self.root))
        return response, models

    def planner(self):
        return [("update_plan", PLAN), report()]

    def engineer(self):
        return [("write_file", {"path": "calculator.py", "content": self.original.replace("a - b", "a + b")}),
                ("run_check", {"kind": "unittest", "target": "tests"}), report()]

    def reviewer(self):
        return [("get_diff", {}), ("run_check", {"kind": "unittest", "target": "tests"}),
                report("approved", review=True)]

    def test_review_failure_redelegates_engineer_and_rechecks_real_multifile_patch(self):
        def repair_after_review(messages):
            last = observations(messages)[-1]
            self.assertEqual(last["verdict"], "revise")
            self.assertIn("multiplication", last["findings"][0])
            return delegate("engineer", evidence_ids=last["evidence_ids"], context="Reviewer found multiplication, repair and rerun")

        scripts = {
            "coordinator": [delegate("planner"), delegate("explorer"), delegate("engineer"),
                            delegate("reviewer"), repair_after_review, delegate("reviewer"), finish],
            "planner": [ChatResponse(content="PLANNER_PRIVATE_NOTE"), *self.planner()],
            "explorer": [("invoke_skill", {"skill": "function_analysis", "question": "Explain add",
                          "target_symbols": ["add"], "candidate_files_hint": ["calculator.py"]}), report()],
            "engineer": [
                ("write_file", {"path": "arithmetic.py", "content": "def sum_values(a,b):\n    return a * b\n"}),
                ("write_file", {"path": "calculator.py", "content": "from arithmetic import sum_values\ndef add(a,b):\n    return sum_values(a,b)\n"}),
                ("run_check", {"kind": "unittest", "target": "tests"}),
                report("revise", ["Tests fail; seek review"]),
                ("invoke_skill", {"skill": "code_fix", "question": "Fix arithmetic",
                    "candidate_files_hint": ["arithmetic.py"], "proposed_content": "def sum_values(a,b):\n    return a + b\n",
                    "summary": "Return addition, not multiplication"}),
                ("run_check", {"kind": "unittest", "target": "tests"}), report()],
            "reviewer": [("get_diff", {}), ("run_check", {"kind": "unittest", "target": "tests"}),
                         report("revise", ["arithmetic.py uses multiplication"], review=True), *self.reviewer()],
        }
        result, models = self.run_team(scripts)
        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertEqual(result["engine"], "multiagent")
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]}, {"calculator.py", "arithmetic.py"})
        self.assertEqual((self.root / "calculator.py").read_text(), self.original)
        self.assertFalse((self.root / "arithmetic.py").exists())
        self.assertEqual([item["status"] for item in result["handoffs"] if item["role"] == "reviewer"], ["revise", "approved"])
        self.assertEqual(set(result["skills_used"]), {"FunctionExplainSkill", "CodeFixSkill"})
        checks = result["verification"]["checks"]
        self.assertEqual([item["success"] for item in checks], [False, False, True, True])
        self.assertEqual(checks[-1]["role"], "reviewer")
        self.assertEqual(checks[-1]["tests_run"], 2)
        self.assertEqual(len({agent["agent_id"] for agent in result["agents"]}), 5)
        self.assertTrue(all(agent["model_calls"] for agent in result["agents"]))
        for role in ROLES:
            if role != "planner":
                self.assertNotIn("PLANNER_PRIVATE_NOTE", json.dumps(models[role].messages))
        # Engineer's second assignment retains its own previous failures and receives reviewer findings.
        last_engineer = json.dumps(models["engineer"].messages[-1])
        self.assertIn("AssertionError", last_engineer)
        self.assertIn("Reviewer found multiplication", last_engineer)
        self.assertEqual(result["metrics"]["model_calls"], sum(len(model.messages) for model in models.values()))
        self.assertEqual(result["metrics"]["token_usage"]["total_tokens"], 15 * (result["metrics"]["model_calls"] - 1))
        self.assertFalse(result["metrics"]["usage_complete"])
        self.assertTrue(all("role" in item["detail"] for item in result["agent_trace"]))

    def test_permissions_enforced_even_for_unadvertised_tool_calls(self):
        def check_error(messages):
            self.assertIn("forbidden", observations(messages)[-1]["error"])
            return blocked(messages)
        result, models = self.run_team({"coordinator": [("write_file", {"path": "calculator.py", "content": "bad"}), check_error]})
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["pending_patch"])
        self.assertEqual(models["coordinator"].tools[0], {"delegate", "team_state", "finish"})

    def test_wrong_specialist_tool_name_can_recover_via_actual_delegate(self):
        def use_correction(messages):
            error = observations(messages)[-1]["error"]
            self.assertIn("call delegate", error)
            self.assertIn('"evidence_ids":[]', error)
            return delegate("planner")
        result, models = self.run_team({"coordinator": [("planner", {"objective": "Plan task"}), use_correction, blocked],
                                       "planner": self.planner()})
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["metrics"]["tool_errors"], 1)
        self.assertEqual(result["handoffs"][0]["role"], "planner")
        self.assertEqual(len(models["planner"].messages), 2)

    def test_engineer_cannot_replan_or_self_approve(self):
        result, _ = self.run_team({"coordinator": [delegate("planner"), delegate("engineer"), blocked],
            "planner": self.planner(),
            "engineer": [("update_plan", PLAN), ("read_file", {"path": "calculator.py"}),
                         report("approved"), ("report", {"summary": "No approval", "evidence_ids": [], "findings": [], "verdict": "blocked"})]})
        errors = [item["detail"].get("observation", {}).get("error", "") for item in result["agent_trace"] if item["step"] == "工具执行"]
        self.assertTrue(any("forbidden" in error for error in errors))
        self.assertTrue(any("Only the independent reviewer" in error for error in errors))
        self.assertEqual(result["plan"]["version"], 1)

    def test_coordinator_cannot_finish_changed_code_without_reviewer(self):
        result, _ = self.run_team({"coordinator": [delegate("planner"), delegate("engineer"), finish, blocked],
                                  "planner": self.planner(), "engineer": self.engineer()})
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["pending_patch"]["applicable"])
        self.assertIn("independent reviewer approval", json.dumps(result["agent_trace"]))

    def test_reviewer_cannot_reuse_engineer_check_as_own(self):
        def pass_engineer_evidence(messages):
            return delegate("reviewer", evidence_ids=observations(messages)[-1]["evidence_ids"])
        def stolen_approval(messages):
            state = next(json.loads(item["content"].split("\n", 1)[1]) for item in messages
                         if item["role"] == "user" and item["content"].startswith("Runtime state"))
            return "report", {"summary": "Reuse check", "evidence_ids": [item["id"] for item in state["evidence"]],
                              "findings": [], "verdict": "approved"}
        result, _ = self.run_team({"coordinator": [delegate("planner"), delegate("engineer"), pass_engineer_evidence, blocked],
            "planner": self.planner(), "engineer": self.engineer(),
            "reviewer": [("get_diff", {}), stolen_approval,
                         ("report", {"summary": "Need own check", "evidence_ids": [], "findings": [], "verdict": "blocked"})]})
        self.assertIn("OWN successful", json.dumps(result["agent_trace"]))
        self.assertIsNone(result["verification"]["independent_review"])

    def test_replanning_invalidates_review_approval(self):
        result, _ = self.run_team({"coordinator": [delegate("planner"), delegate("engineer"), delegate("reviewer"),
                                                  delegate("planner"), finish, blocked],
            "planner": self.planner() + self.planner(), "engineer": self.engineer(), "reviewer": self.reviewer()})
        self.assertEqual(result["plan"]["version"], 2)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("CURRENT revision and plan", json.dumps(result["agent_trace"]))

    def test_edits_after_review_invalidate_approval(self):
        result, _ = self.run_team({"coordinator": [delegate("planner"), delegate("engineer"), delegate("reviewer"),
                                                  delegate("engineer"), finish, blocked],
            "planner": self.planner(), "engineer": self.engineer() + [
                ("write_file", {"path": "extra.py", "content": "VERSION = 1\n"}), report()], "reviewer": self.reviewer()})
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["verification"]["independent_review"])
        self.assertIn("CURRENT revision and plan", json.dumps(result["agent_trace"]))

    def test_shared_model_budget_includes_nested_worker_turns(self):
        result, models = self.run_team({"coordinator": [delegate("planner")],
            "planner": [("read_file", {"path": "calculator.py"})] * 5}, max_steps=3)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["metrics"]["model_calls"], 3)
        self.assertEqual(len(models["planner"].messages), 2)
        self.assertEqual(result["handoffs"][0]["status"], "interrupted")

    def test_worker_allowance_exhaustion_is_not_success(self):
        def verify_failed_delegate(messages):
            last = observations(messages)[-1]
            self.assertFalse(last["ok"])
            self.assertIn("allowance exhausted", last["summary"])
            return blocked(messages)
        result, _ = self.run_team({"coordinator": [delegate("explorer"), verify_failed_delegate],
            "explorer": [("read_file", {"path": "calculator.py"})]}, max_worker_steps=1)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["handoffs"][0]["status"], "failed")

    def test_planner_sees_local_scope_countdown_and_explicit_return_protocol(self):
        def inspect(messages):
            state = runtime_state(messages)
            self.assertEqual(state["worker_steps_remaining"], 3)
            self.assertEqual(state["completion_tool"], "report")
            self.assertIn("acceptance criteria", state["role_scope"])
            return "read_file", {"path": "calculator.py"}
        def plan_after_read(messages):
            self.assertEqual(runtime_state(messages)["worker_steps_remaining"], 2)
            return "update_plan", PLAN
        def return_plan(messages):
            self.assertEqual(runtime_state(messages)["worker_steps_remaining"], 1)
            result = observations(messages)[-1]
            self.assertEqual(result["completion_tool"], "report")
            self.assertIn("return control", result["report_hint"])
            self.assertEqual(result["evidence_ids"], [result["evidence_id"]])
            return report()(messages)
        result, _ = self.run_team({"coordinator": [delegate("planner"), blocked],
                                  "planner": [inspect, plan_after_read, return_plan]}, max_worker_steps=3)
        self.assertEqual(result["handoffs"][0]["status"], "done", result["answer"])
        self.assertEqual(result["metrics"]["tool_errors"], 0)
        self.assertEqual(result["agents"][1]["reports"], 1)

    def test_new_assignment_resets_worker_repeats_and_retains_partial_observations(self):
        def retry(messages):
            failed = observations(messages)[-1]
            self.assertFalse(failed["ok"])
            self.assertTrue(failed["incomplete"])
            self.assertEqual(failed["evidence_ids"], [])
            self.assertEqual(len(failed["partial_evidence_ids"]), 3)
            self.assertEqual({item["id"] for item in failed["evidence"]}, set(failed["partial_evidence_ids"]))
            return delegate("explorer", context="Locate evidence and immediately report it")
        read = ("read_file", {"path": "calculator.py"})
        result, models = self.run_team({"coordinator": [delegate("explorer"), retry, blocked],
                                       "explorer": [read, read, read, read, report()]})
        self.assertEqual([item["status"] for item in result["handoffs"]], ["failed", "done"])
        self.assertEqual(len(models["explorer"].messages), 5)
        self.assertEqual((self.root / "calculator.py").read_text(), self.original)

    def test_partial_evidence_requires_explicit_followup_report_before_finish(self):
        collected = []
        def send_plan_context(messages):
            return delegate("explorer", evidence_ids=observations(messages)[-1]["evidence_ids"])
        def premature_finish(messages):
            result = observations(messages)[-1]
            self.assertFalse(result["ok"])
            self.assertTrue(result["incomplete"])
            self.assertEqual(len(result["partial_evidence_ids"]), 1)
            self.assertEqual(result["evidence"][0]["role"], "explorer")
            self.assertEqual(result["evidence"][0]["kind"], "source")
            collected.extend(result["partial_evidence_ids"])
            return "finish", {"status": "completed", "summary": "Pretend interrupted worker completed",
                "evidence_ids": collected, "criteria_results": [{"criterion": CRITERION, "met": True, "evidence_ids": collected}]}
        def follow_up(messages):
            self.assertIn("Incomplete worker evidence", observations(messages)[-1]["error"])
            return delegate("reviewer", objective="Confirm source evidence and report observations", evidence_ids=collected)
        def confirm(messages):
            entries = runtime_state(messages)["evidence"]
            self.assertEqual([item["id"] for item in entries], collected)
            self.assertNotIn("EXPLORER_PRIVATE_NOTE", json.dumps(messages))
            return "report", {"summary": "Confirmed the source observation", "evidence_ids": collected,
                              "findings": [], "verdict": "done"}
        result, models = self.run_team({
            "coordinator": [delegate("planner"), send_plan_context, premature_finish, follow_up, finish],
            "planner": [("update_plan", {**PLAN, "task_type": "analysis"}), report()],
            "explorer": [ChatResponse(content="EXPLORER_PRIVATE_NOTE"), ("read_file", {"path": "calculator.py"}),
                         ChatResponse(content=None, error="Provider unavailable")],
            "reviewer": [confirm],
        })
        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertEqual(result["handoffs"][1]["report"]["evidence_ids"], [])
        self.assertIsNone(result["verification"]["independent_review"])
        self.assertNotIn("EXPLORER_PRIVATE_NOTE", json.dumps(models["coordinator"].messages))

    def test_partial_checkpoint_excludes_stale_and_other_worker_evidence(self):
        def handoff_plan(messages):
            return delegate("engineer", evidence_ids=observations(messages)[-1]["evidence_ids"])
        result, _ = self.run_team({"coordinator": [delegate("planner"), handoff_plan, blocked],
            "planner": self.planner(), "engineer": [
                ("read_file", {"path": "calculator.py"}),
                ("write_file", {"path": "calculator.py", "content": self.original.replace("a - b", "a + b")}),
                ("read_file", {"path": "calculator.py"}),
                ("write_file", {"path": "extra.py", "content": "VERSION = 1\n"}),
                ChatResponse(content=None, error="Provider unavailable")],
        })
        failed = result["handoffs"][1]["report"]
        self.assertTrue(failed["incomplete"])
        self.assertEqual(failed["evidence_ids"], [])
        self.assertEqual(len(failed["partial_evidence_ids"]), 1)
        entry = next(item for item in result["evidence"] if item["id"] == failed["partial_evidence_ids"][0])
        self.assertEqual(entry["role"], "engineer")
        self.assertEqual(entry["handoff_id"], failed["handoff_id"])
        self.assertEqual(entry["revision"], result["verification"]["revision"])
        self.assertEqual(entry["detail"]["path"], "extra.py")
        self.assertIsNone(result["verification"]["independent_review"])
        self.assertFalse(result["pending_patch"]["applicable"])

    def test_partial_checkpoint_is_bounded_after_many_observations(self):
        reads = []
        for index in range(24):
            name = f"module_{index}.py"
            (self.root / name).write_text(f"VALUE = {index}\n", encoding="utf-8")
            reads.append(("read_file", {"path": name}))
        result, _ = self.run_team({"coordinator": [delegate("explorer"), blocked],
            "explorer": reads + [ChatResponse(content=None, error="Provider unavailable")]}, max_worker_steps=30)
        failed = result["handoffs"][0]["report"]
        self.assertEqual(len(failed["partial_evidence_ids"]), 20)
        self.assertEqual(failed["partial_evidence_ids"], [f"e{index}" for index in range(5, 25)])

    def test_supervisor_repeat_detection_resolves_partial_evidence_ids(self):
        scripts = []
        for end_line in (100, 101, 102):
            scripts.extend([("read_file", {"path": "calculator.py", "end_line": end_line}),
                            ChatResponse(content=None, error="Provider unavailable")])
        result, models = self.run_team({"coordinator": [delegate("explorer")] * 3, "explorer": scripts})
        self.assertEqual(result["status"], "blocked", result["answer"])
        self.assertEqual(result["metrics"]["termination_reason"], "Coordinator repeated unchanged action three times")
        self.assertEqual(len(models["explorer"].messages), 6)
        self.assertEqual(len({item["report"]["partial_evidence_ids"][0] for item in result["handoffs"]}), 3)

    def test_new_partial_observations_are_progress_despite_same_failure(self):
        scripts = []
        for path, start, end in (("calculator.py", 1, 1), ("calculator.py", 2, 2), ("tests/test_add.py", 1, 5)):
            scripts.extend([("read_file", {"path": path, "start_line": start, "end_line": end}),
                            ChatResponse(content=None, error="Provider unavailable")])
        result, models = self.run_team({"coordinator": [delegate("explorer")] * 3 + [blocked], "explorer": scripts})
        self.assertEqual(len(models["coordinator"].messages), 4)
        self.assertEqual(result["metrics"]["termination_reason"], "Supervisor finish accepted by evidence and independent-review gates")

    def test_worker_model_error_returns_to_supervisor_without_fake_evidence(self):
        result, _ = self.run_team({"coordinator": [delegate("explorer"), blocked],
            "explorer": [ChatResponse(content=None, error="Provider unavailable")]})
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["handoffs"][0]["report"]["evidence_ids"], [])
        self.assertIn("Provider unavailable", result["handoffs"][0]["report"]["summary"])

    def test_identical_failed_delegations_stop_after_three_distinct_handoffs(self):
        result, models = self.run_team({
            "coordinator": [delegate("explorer")] * 3,
            "explorer": [ChatResponse(content=None, error="Provider unavailable")] * 3,
        })
        self.assertEqual(result["status"], "blocked", result["answer"])
        self.assertEqual(result["metrics"]["termination_reason"], "Coordinator repeated unchanged action three times")
        self.assertEqual([item["handoff_id"] for item in result["handoffs"]], ["h1", "h2", "h3"])
        self.assertEqual(len(models["coordinator"].messages), 3)
        self.assertEqual(result["metrics"]["model_calls"], 6)

    def test_repeat_detection_resolves_new_report_and_handoff_evidence_ids(self):
        def retry_review(messages):
            # Each identical observation has been assigned a new evidence ID.
            return delegate("reviewer", evidence_ids=observations(messages)[-1]["evidence_ids"])

        reviewing = []
        for end_line in (100, 101, 102):
            reviewing.extend([("read_file", {"path": "calculator.py", "end_line": end_line}),
                              report("revise", ["Addition is still subtraction"])])
        result, models = self.run_team({
            "coordinator": [delegate("explorer"), retry_review, retry_review, retry_review],
            "explorer": [("read_file", {"path": "calculator.py"}), report()],
            "reviewer": reviewing,
        })
        self.assertEqual(result["status"], "blocked", result["answer"])
        self.assertEqual(result["metrics"]["termination_reason"], "Coordinator repeated unchanged action three times")
        reviews = [item for item in result["handoffs"] if item["role"] == "reviewer"]
        self.assertEqual(len(reviews), 3)
        self.assertEqual(len({item["report"]["evidence_ids"][0] for item in reviews}), 3)
        self.assertEqual(len({item["evidence_ids"][0] for item in reviews}), 3)
        self.assertEqual(len(models["reviewer"].messages), 6)

    def test_new_source_evidence_with_same_goal_and_report_allows_continuation(self):
        reviewing = []
        for path, start, end in (("calculator.py", 1, 1), ("calculator.py", 2, 2),
                                 ("tests/test_add.py", 1, 6)):
            reviewing.extend([("read_file", {"path": path, "start_line": start, "end_line": end}),
                              report("revise", ["Need further investigation"])])
        result, models = self.run_team({
            "coordinator": [delegate("reviewer")] * 3 + [
                ("finish", {"status": "needs_review", "summary": "Three different observations collected", "evidence_ids": []})],
            "reviewer": reviewing,
        })
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual(len(models["coordinator"].messages), 4)
        self.assertEqual(len(result["handoffs"]), 3)

    def test_different_delegation_objectives_do_not_count_as_same_failure(self):
        result, models = self.run_team({
            "coordinator": [delegate("explorer", objective=objective) for objective in
                            ("Locate public API", "Find integration tests", "Identify dependency constraints")] + [
                ("finish", {"status": "needs_review", "summary": "Environment unavailable", "evidence_ids": []})],
            "explorer": [ChatResponse(content=None, error="Provider unavailable")] * 3,
        })
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual(len(models["coordinator"].messages), 4)

    def test_real_candidate_change_resets_prior_delegation_repeats(self):
        failed_report = ("report", {"summary": "Not ready for review", "evidence_ids": [],
                                     "findings": ["More work needed"], "verdict": "blocked"})
        result, models = self.run_team({
            "coordinator": [delegate("planner")] + [delegate("engineer")] * 4 + [
                ("finish", {"status": "needs_review", "summary": "Candidate needs behavioral verification", "evidence_ids": []})],
            "planner": self.planner(),
            "engineer": [failed_report, failed_report,
                         ("write_file", {"path": "calculator.py", "content": self.original.replace("a - b", "a + b")}),
                         failed_report, failed_report],
        })
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual(len(models["coordinator"].messages), 6)
        self.assertIsNotNone(result["pending_patch"])
        self.assertEqual((self.root / "calculator.py").read_text(), self.original)

    def test_stale_criterion_cannot_hide_behind_current_review_check(self):
        first = []
        def save_old_evidence(messages):
            first.extend(observations(messages)[-1]["evidence_ids"])
            return delegate("engineer")
        def stale_finish(messages):
            name, args = finish(messages)
            args["criteria_results"][0]["evidence_ids"] = first
            return name, args
        result, _ = self.run_team({"coordinator": [delegate("planner"), save_old_evidence, delegate("reviewer"), stale_finish, blocked],
            "planner": self.planner(), "engineer": self.engineer(), "reviewer": self.reviewer()})
        self.assertEqual(result["status"], "blocked")
        self.assertIn("Criterion evidence is stale", json.dumps(result["agent_trace"]))

    def test_read_only_analysis_can_use_fewer_workers_and_real_skill(self):
        plan = {**PLAN, "task_type": "analysis", "acceptance_criteria": [CRITERION]}
        result, models = self.run_team({"coordinator": [delegate("planner"), delegate("explorer"), finish],
            "planner": [("update_plan", plan), report()],
            "explorer": [("invoke_skill", {"skill": "function_analysis", "question": "Explain add",
                          "target_symbols": ["add"]}), report()]})
        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertIsNone(result["pending_patch"])
        self.assertFalse(models["engineer"].messages)
        self.assertFalse(models["reviewer"].messages)
        self.assertEqual(result["skills_used"], ["FunctionExplainSkill"])


if __name__ == "__main__":
    unittest.main()
