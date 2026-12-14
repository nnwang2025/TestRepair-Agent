"""End-to-end repair lifecycle on real benchmark fixtures.

The multi-agent test uses deterministic scripted model decisions (no network
model); every file change, subprocess test, checkpoint and rollback is real.
The direct-tool fixture tests exercise the same runtime without a model.
"""
from __future__ import annotations

import json
from pathlib import Path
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
PARSER_FIXED = ("def parse_pairs(text):\n    result = {}\n    for line in text.splitlines():\n"
                "        line = line.strip()\n        if not line:\n            continue\n"
                "        key, value = line.split(\"=\", 1)\n"
                "        result[key.strip()] = value.strip()\n    return result\n")
STORE_FIXED = ("class Store:\n    def __init__(self):\n        self._data = {}\n\n"
               "    def put(self, key, value):\n        self._data[key] = value\n\n"
               "    def get(self, key):\n        return self._data.get(key)\n")
PORT_PARTIAL = ("def parse_port(text):\n    value = int(text)\n"
                "    if value < 0:\n        raise ValueError(\"port out of range\")\n"
                "    return value\n")
PORT_FIXED = ("def parse_port(text):\n    value = int(text)\n"
              "    if value < 0 or value > 65535:\n"
              "        raise ValueError(\"port out of range\")\n    return value\n")


def observations(messages):
    return [json.loads(message["content"]) for message in messages
            if message["role"] == "tool"]


class ScriptedModel:
    """Deterministic role decisions; tool execution and tests stay real."""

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


class LifecycleTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-lifecycle-files-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def project_copy(self, fixture: str) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-lifecycle-")
        self.addCleanup(temporary.cleanup)
        destination = Path(temporary.name) / fixture
        shutil.copytree(FIXTURES / fixture, destination,
                        ignore=shutil.ignore_patterns("__pycache__"))
        return destination

    def tools(self, project: Path, contract: RepairContract) -> EngineeringTools:
        workspace = Workspace(str(project))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.enable_testrepair(contract)
        engine.update_plan("Repair visible failures", ["targets and regressions pass"],
                           ["run", "diagnose", "edit", "verify"], "fix")
        return engine

    def diagnose(self, engine, *, file, symbol, test_ids, signatures,
                 report_evidence, source_evidence):
        engine.submit_diagnosis(
            test_ids=test_ids, failure_signatures=signatures,
            suspected_files=[file], suspected_symbols=[symbol],
            root_cause_hypothesis="The production implementation mishandles a boundary.",
            evidence_ids=[report_evidence, source_evidence],
        )


class SingleAndMultiFileFixtureTests(LifecycleTestBase):
    def test_tr_01_single_file_attempt_and_human_patch_apply(self):
        project = self.project_copy("tr-01-clamp-boundary")
        original = (project / "clamp.py").read_text(encoding="utf-8")
        contract = RepairContract(
            task_id="tr-01", project_id="tr-01", baseline_revision=None, target_tests=(
                "test_clamp.ClampTests.test_above_range",),
            regression_tests=("test_clamp",), allowed_edit_paths=("clamp.py",),
            max_attempts=2)
        engine = self.tools(project, contract)

        baseline = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(baseline["success"])
        report = engine.get_test_report()
        source = engine.read_file("clamp.py")
        self.diagnose(engine, file="clamp.py", symbol="clamp",
                      test_ids=report["failure_test_ids"],
                      signatures=report["failure_signatures"],
                      report_evidence=report["report_evidence_id"],
                      source_evidence=source["evidence_id"])
        engine.write_file("clamp.py", CLAMP_FIXED)
        passed = engine.run_check("unittest", "tests")["check"]
        self.assertTrue(passed["success"])

        attempt = engine.repair_state.last_attempt()
        self.assertEqual(attempt.status, "passed")
        self.assertTrue(attempt.checkpoint_id.startswith("cp-"))
        self.assertEqual(attempt.edits, ["clamp.py"])
        self.assertTrue(attempt.test_run_ids)
        self.assertTrue(attempt.patch_digest)
        self.assertEqual(attempt.covered_selectors,
                         ["test_clamp.ClampTests.test_above_range", "test_clamp"])
        self.assertEqual((project / "clamp.py").read_text(encoding="utf-8"), original)

        patch = engine.workspace.export_patch("single-file repair")
        self.assertNotIn(attempt.checkpoint_id, json.dumps(patch))
        applied = Workspace.apply(str(project), json.loads(json.dumps(patch)))
        self.assertTrue(applied["applied"])
        self.assertEqual((project / "clamp.py").read_text(encoding="utf-8"), CLAMP_FIXED)

    def test_tr_10_multi_file_changes_share_one_attempt_and_checkpoint(self):
        project = self.project_copy("tr-10-config-store-multifailure")
        original_store = (project / "store.py").read_text(encoding="utf-8")
        contract = RepairContract(
            task_id="tr-10", project_id="tr-10", baseline_revision=None,
            target_tests=("test_config.ConfigTests.test_parse_pairs_returns_mapping",
                          "test_config.ConfigTests.test_missing_key_returns_none"),
            regression_tests=("test_config",),
            allowed_edit_paths=("parser.py", "store.py"), max_attempts=2)
        engine = self.tools(project, contract)

        baseline = engine.run_check("unittest", "tests")["check"]
        self.assertFalse(baseline["success"])
        report = engine.get_test_report()
        parser_source = engine.read_file("parser.py")
        store_source = engine.read_file("store.py")
        engine.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["parser.py", "store.py"],
            suspected_symbols=["parse_pairs", "Store"],
            root_cause_hypothesis="Parsing and missing-key lookup are both wrong.",
            evidence_ids=[report["report_evidence_id"],
                          parser_source["evidence_id"], store_source["evidence_id"]],
        )
        engine.write_file("parser.py", PARSER_FIXED)
        engine.write_file("store.py", STORE_FIXED)
        passed = engine.run_check("unittest", "tests")["check"]
        self.assertTrue(passed["success"])

        attempt = engine.repair_state.last_attempt()
        self.assertEqual(len(engine.repair_state.attempts), 1)
        self.assertEqual(attempt.status, "passed")
        self.assertEqual(attempt.edits, ["parser.py", "store.py"])
        self.assertTrue(attempt.patch_digest)
        self.assertIn("parser.py", attempt.diff)
        self.assertIn("store.py", attempt.diff)
        self.assertEqual((project / "store.py").read_text(encoding="utf-8"), original_store)


# --------------------------------------------------------------------------
# Failure -> rollback -> new diagnosis -> retry, through MultiAgentRunner.
# --------------------------------------------------------------------------

def plan_action():
    return "update_plan", {
        "objective": "Repair the failing tests", "acceptance_criteria": ["targets pass"],
        "steps": ["run tests", "diagnose", "edit", "verify"], "task_type": "fix"}


def report_plan(messages):
    evidence_id = observations(messages)[-1]["evidence_id"]
    return "report", {"summary": "Plan saved", "evidence_ids": [evidence_id],
                      "findings": [], "verdict": "done"}


def delegate(role, objective):
    return "delegate", {"role": role, "objective": objective}


def submit_port_diagnosis(messages):
    report = observations(messages)[-1]
    return "submit_diagnosis", {
        "test_ids": report["failure_test_ids"],
        "failure_signatures": report["failure_signatures"],
        "suspected_files": ["config.py"],
        "suspected_symbols": ["parse_port"],
        "root_cause_hypothesis": "The lower and upper port boundaries are not both checked.",
        "evidence_ids": [report["report_evidence_id"]] + [
            context["evidence_id"] for context in report["source_contexts"]],
    }


def report_after_diff(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed) if "check" in item)
    diff = next(item for item in reversed(observed) if "files" in item and "evidence_id" in item)
    return "report", {
        "summary": "Second attempt passes the visible tests after a real rollback",
        "evidence_ids": [check["evidence_id"], diff["evidence_id"]],
        "findings": [], "verdict": "done"}


def finish_needs_review(messages):
    ids = observations(messages)[-1].get("evidence_ids", [])
    return "finish", {"status": "needs_review",
                      "summary": "Repair candidate ready for human review",
                      "evidence_ids": ids}


class RollbackRetryFixtureTests(LifecycleTestBase):
    def test_tr_02_failed_boundary_fix_rolls_back_then_passes_on_retry(self):
        fixture = FIXTURES / "tr-02-parse-port-boundary"
        original = (fixture / "config.py").read_text(encoding="utf-8")
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair parse_port; roll back a failed attempt and retry"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_port_diagnosis,
            ("write_file", {"path": "config.py", "content": PORT_PARTIAL}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("rollback_repair_attempt",
             {"rollback_reason": "partial fix regressed the upper bound"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_port_diagnosis,
            ("write_file", {"path": "config.py", "content": PORT_FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_after_diff,
        ])
        contract = RepairContract(
            task_id="tr-02", project_id="tr-02", baseline_revision=None,
            target_tests=("test_config.ParsePortTests.test_negative_port_is_rejected",),
            regression_tests=("test_config",), allowed_edit_paths=("config.py",),
            max_attempts=2)
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=40,
                                  max_seconds=120, max_worker_steps=20).run(
            "Repair the visible failing tests without changing tests or configuration",
            str(fixture), repair_contract=contract)

        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]},
                         {"config.py"})
        self.assertEqual((fixture / "config.py").read_text(encoding="utf-8"), original)
        repair = result["repair"]
        self.assertEqual(len(repair["diagnoses"]), 2)
        self.assertEqual([item["status"] for item in repair["attempts"]],
                         ["rolled_back", "passed"])
        first, second = repair["attempts"]
        self.assertTrue(first["failure_signatures"])
        self.assertTrue(first["test_run_ids"])
        self.assertTrue(first["patch_digest"])
        self.assertIn("value < 0", first["diff"])
        self.assertNotEqual(first["checkpoint_id"], second["checkpoint_id"])
        self.assertTrue(second["test_run_ids"])
        steps = [item["step"] for item in result["agent_trace"]]
        self.assertIn("修复尝试测试", steps)
        self.assertIn("修复尝试回滚", steps)
        self.assertTrue(result["verification"]["current_checks"][-1]["success"])


def reviewer_approved(messages):
    observed = observations(messages)
    check = next(item["check"] for item in reversed(observed)
                 if isinstance(item.get("check"), dict) and item["check"].get("success")
                 and item["check"].get("behavioral"))
    diff = next(item for item in reversed(observed)
                if "files" in item and "evidence_id" in item)
    ids = [check["evidence_id"], diff["evidence_id"]]
    return "report", {"summary": "Independent review passed with full contract coverage",
                      "evidence_ids": ids, "findings": [], "verdict": "approved"}


def finish_completed(messages):
    ids = observations(messages)[-1].get("evidence_ids", [])
    return "finish", {
        "status": "completed", "summary": "Repair verified and delivered for human approval",
        "evidence_ids": ids,
        "criteria_results": [{"criterion": "targets pass", "met": True,
                              "evidence_ids": ids}],
    }


class CompletionGateTests(LifecycleTestBase):
    def test_scripted_reviewer_approval_then_finish_creates_pending_patch(self):
        fixture = FIXTURES / "tr-02-parse-port-boundary"
        original = (fixture / "config.py").read_text(encoding="utf-8")
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair parse_port and verify the full suite"),
            delegate("reviewer", "Independently review the current candidate and full coverage"),
            finish_completed,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_port_diagnosis,
            ("write_file", {"path": "config.py", "content": PORT_FIXED}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_after_diff,
        ])
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            reviewer_approved,
        ])
        contract = RepairContract(
            task_id="tr-02", project_id="tr-02", baseline_revision=None,
            target_tests=("test_config",), regression_tests=("test_config",),
            allowed_edit_paths=("config.py",), max_attempts=2)
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=24,
                                  max_seconds=120, max_worker_steps=12).run(
            "Repair the visible failing tests without changing tests or configuration",
            str(fixture), repair_contract=contract)

        self.assertEqual(result["status"], "completed", result["answer"])
        self.assertTrue(result["pending_patch"]["applicable"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]},
                         {"config.py"})
        self.assertEqual(result["repair"]["attempts"][0]["status"], "passed")
        self.assertIsNotNone(result["verification"]["independent_review"])
        self.assertEqual((fixture / "config.py").read_text(encoding="utf-8"), original)

    def test_reviewer_cannot_approve_one_file_when_regression_selector_is_uncovered(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_target.py": (
                "import unittest\nfrom calc import add\n"
                "class TargetTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
            "tests/test_regression.py": (
                "import unittest\nfrom calc import add\n"
                "class RegressionTests(unittest.TestCase):\n"
                "    def test_zero(self): self.assertEqual(add(0, 0), 0)\n"),
        })
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair addition"),
            delegate("reviewer", "Review the target file only"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])

        def diagnose_add(messages):
            report = observations(messages)[-1]
            return "submit_diagnosis", {
                "test_ids": report["failure_test_ids"],
                "failure_signatures": report["failure_signatures"],
                "suspected_files": ["calc.py"], "suspected_symbols": ["add"],
                "root_cause_hypothesis": "Hypothesis: subtraction instead of addition.",
                "evidence_ids": [report["report_evidence_id"]] + [
                    item["evidence_id"] for item in report["source_contexts"]],
            }

        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests/test_target.py"}),
            ("get_test_report", {}),
            diagnose_add,
            ("write_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            ("run_check", {"kind": "unittest", "target": "tests/test_target.py"}),
            ("get_diff", {}),
            report_after_diff,
        ])
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests/test_target.py"}),
            ("get_diff", {}),
            reviewer_approved,
            ("report", {"summary": "Regression selector was not verified",
                        "evidence_ids": [], "findings": ["run the contract regression suite"],
                        "verdict": "revise"}),
        ])
        contract = RepairContract(
            task_id="completion", project_id="completion", baseline_revision=None,
            target_tests=("test_target.TargetTests.test_add",),
            regression_tests=("test_regression.RegressionTests.test_zero",),
            allowed_edit_paths=("calc.py",), max_attempts=2)
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=24,
                                  max_seconds=120, max_worker_steps=12).run(
            "Repair the failing target test", str(root), repair_contract=contract)

        self.assertIsNone(result["verification"]["independent_review"])
        self.assertNotEqual(result["status"], "completed")
        denials = [item for item in result["agent_trace"]
                   if item["step"] == "工具执行" and item["detail"].get("tool") == "report"
                   and item["detail"].get("is_error")]
        self.assertTrue(any("Independent approval requires" in
                            str(item["detail"].get("observation"))
                            for item in denials))
        self.assertEqual(result["repair"]["attempts"][0]["status"], "passed")

    def test_delivery_reserve_blocks_more_engineering_after_attempt_passes(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
        })
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair addition and verify"),
            delegate("engineer", "Explore more after the attempt already passed"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])

        def diagnose_add(messages):
            report = observations(messages)[-1]
            return "submit_diagnosis", {
                "test_ids": report["failure_test_ids"],
                "failure_signatures": report["failure_signatures"],
                "suspected_files": ["calc.py"], "suspected_symbols": ["add"],
                "root_cause_hypothesis": "Hypothesis: subtraction instead of addition.",
                "evidence_ids": [report["report_evidence_id"]] + [
                    item["evidence_id"] for item in report["source_contexts"]],
            }

        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            diagnose_add,
            ("write_file", {"path": "calc.py",
                            "content": "def add(a, b):\n    return a + b\n"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_after_diff,
        ])
        contract = RepairContract(
            task_id="delivery", project_id="delivery", baseline_revision=None,
            target_tests=("test_calc.CalcTests.test_add",),
            regression_tests=("test_calc",),
            allowed_edit_paths=("calc.py",), max_attempts=2)
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=14,
                                  max_seconds=120, max_worker_steps=8).run(
            "Repair addition", str(root), repair_contract=contract)

        self.assertNotEqual(result["status"], "completed")
        errors = [item for item in result["agent_trace"]
                  if item["step"] == "工具执行"
                  and item["detail"].get("tool") == "delegate"
                  and item["detail"].get("is_error")]
        self.assertTrue(any(
            "reserved for independent review" in str(item["detail"].get("observation"))
            or "current attempt passed" in str(item["detail"].get("observation"))
            for item in errors))
        self.assertEqual(result["repair"]["attempts"][0]["status"], "passed")

    def test_one_passing_target_file_does_not_complete_a_multi_selector_contract(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_target.py": (
                "import unittest\nfrom calc import add\n"
                "class TargetTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
            "tests/test_regression.py": (
                "import unittest\nfrom calc import add\n"
                "class RegressionTests(unittest.TestCase):\n"
                "    def test_zero(self): self.assertEqual(add(0, 0), 0)\n"),
        })
        contract = RepairContract(
            task_id="completion", project_id="completion", baseline_revision=None,
            target_tests=("test_target.TargetTests.test_add",),
            regression_tests=("test_regression.RegressionTests.test_zero",),
            allowed_edit_paths=("calc.py",), max_attempts=2)
        engine = self.tools(root, contract)
        baseline = engine.run_check("unittest", "tests/test_target.py")["check"]
        self.assertFalse(baseline["success"])
        report = engine.get_test_report()
        source = engine.read_file("calc.py")
        self.diagnose(engine, file="calc.py", symbol="add",
                      test_ids=report["failure_test_ids"],
                      signatures=report["failure_signatures"],
                      report_evidence=report["report_evidence_id"],
                      source_evidence=source["evidence_id"])
        engine.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        passing = engine.run_check("unittest", "tests/test_target.py")["check"]
        self.assertTrue(passing["success"])
        self.assertEqual(engine.repair_state.last_attempt().status, "passed")
        diff = engine.get_diff()
        self.assertIn("calc.py", diff["files"])

        result = engine.execute("finish", {
            "status": "completed",
            "summary": "Target test passed",
            "evidence_ids": [passing["evidence_id"]],
            "criteria_results": [{
                "criterion": "targets and regressions pass",
                "met": True,
                "evidence_ids": [passing["evidence_id"]],
            }],
        })
        self.assertFalse(result["ok"])
        self.assertIn("covering every contracted target and regression selector",
                      result["error"])
        self.assertIn("test_regression.RegressionTests.test_zero", result["error"])


class Round6IndependentReviewTests(LifecycleTestBase):
    def test_reviewer_own_full_coverage_is_required_even_if_engineer_tested_everything(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_target.py": (
                "import unittest\nfrom calc import add\n"
                "class TargetTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
            "tests/test_regression.py": (
                "import unittest\nfrom calc import add\n"
                "class RegressionTests(unittest.TestCase):\n"
                "    def test_zero(self): self.assertEqual(add(0, 0), 0)\n"),
        })
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Repair addition and run the full suite"),
            delegate("reviewer", "Review the candidate independently"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])

        def diagnose_add(messages):
            report = observations(messages)[-1]
            return "submit_diagnosis", {
                "test_ids": report["failure_test_ids"],
                "failure_signatures": report["failure_signatures"],
                "suspected_files": ["calc.py"], "suspected_symbols": ["add"],
                "root_cause_hypothesis": "Hypothesis: subtraction instead of addition.",
                "evidence_ids": [report["report_evidence_id"]] + [
                    item["evidence_id"] for item in report["source_contexts"]],
            }

        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            diagnose_add,
            ("write_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_diff", {}),
            report_after_diff,
        ])
        # The engineer covered both selectors, but this reviewer only ran the
        # target file.  The engineer's report must not substitute for review.
        models["reviewer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests/test_target.py"}),
            ("get_diff", {}),
            reviewer_approved,
            ("report", {"summary": "The reviewer did not run the regression selector",
                        "evidence_ids": [], "findings": ["run the contract regression suite"],
                        "verdict": "revise"}),
        ])
        contract = RepairContract(
            task_id="round6-review", project_id="round6-review", baseline_revision=None,
            target_tests=("test_target.TargetTests.test_add",),
            regression_tests=("test_regression.RegressionTests.test_zero",),
            allowed_edit_paths=("calc.py",), max_attempts=2)
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=30,
                                  max_seconds=120, max_worker_steps=12).run(
            "Repair the failing target test", str(root), repair_contract=contract)

        self.assertIsNone(result["verification"]["independent_review"])
        self.assertNotEqual(result["status"], "completed")
        reviews = [item for item in result["agent_trace"] if item["step"] == "独立审查"]
        denied = [item for item in reviews if item["detail"].get("verdict") == "denied"]
        self.assertTrue(denied, "expected a denied independent-review event")
        detail = denied[-1]["detail"]
        self.assertIn("reviewer's own", detail["reason"])
        self.assertIn("test_regression.RegressionTests.test_zero",
                      detail["missing_selectors"])
        self.assertTrue(detail["test_evidence_ids"])

    def test_reviewer_approval_is_invalidated_by_a_later_source_change(self):
        from src.runtime.multiagent import _TeamRun

        root = self.project({"calc.py": "def add(a, b):\n    return a + b\n"})
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        runner = MultiAgentRunner(llm=object(), max_steps=5, max_seconds=30)
        run = _TeamRun(runner, "review", str(root), {}, None)
        run.workspace = workspace
        run.engine = EngineeringTools(workspace)
        run.engine.plan = {"version": 1, "acceptance_criteria": []}
        revision = workspace.revision()
        run.approval = {"revision": revision, "plan_version": 1, "agent_id": "reviewer"}
        self.assertTrue(run._approval_is_current())
        # Any source edit, including one outside the write tools, changes the
        # revision and therefore invalidates the old approval.
        (workspace.root / "calc.py").write_text("def add(a, b):\n    return a - b\n",
                                                encoding="utf-8")
        self.assertFalse(run._approval_is_current())
        self.assertFalse(run._delivery_status()["approval_current"])
        run.engine.plan = {"version": 2, "acceptance_criteria": []}
        run.approval = {"revision": workspace.revision(), "plan_version": 1, "agent_id": "reviewer"}
        self.assertFalse(run._approval_is_current())


class Round6PatchScopeTests(LifecycleTestBase):
    def test_candidate_scope_flags_test_tampering_and_outside_contract_edits(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
        })
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        contract = RepairContract(
            task_id="round6-scope", project_id="round6-scope", baseline_revision=None,
            target_tests=("test_calc.CalcTests.test_add",),
            regression_tests=("test_calc",), allowed_edit_paths=("calc.py",))
        engine.enable_testrepair(contract)
        engine.update_plan("Repair", ["passes"], ["edit"], "fix")
        # Model writes remain gated, but an external/restored change can still
        # reach the candidate; the final scope check must catch it.
        (workspace.root / "calc.py").write_text("def add(a, b):\n    return a + b\n",
                                                encoding="utf-8")
        (workspace.root / "tests/test_calc.py").write_text(
            "# tampered by repository code\n", encoding="utf-8")
        (workspace.root / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
        scope = engine.candidate_scope()
        self.assertFalse(scope["clean"])
        reasons = {(item["path"], item["reason"]) for item in scope["violations"]}
        self.assertIn(("tests/test_calc.py", "test_or_test_config"), reasons)
        self.assertIn(("other.py", "outside_allowed_edit_paths"), reasons)
        with self.assertRaises(ValueError) as raised:
            engine.finish("needs_review", "candidate", [])
        self.assertIn("Candidate patch scope is invalid", str(raised.exception))

    def test_candidate_scope_is_clean_for_a_production_only_edit(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
        })
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        contract = RepairContract(
            task_id="round6-clean", project_id="round6-clean", baseline_revision=None,
            target_tests=("test_calc.CalcTests.test_add",),
            regression_tests=("test_calc",), allowed_edit_paths=("calc.py",))
        engine.enable_testrepair(contract)
        engine.update_plan("Repair", ["passes"], ["edit"], "fix")
        (workspace.root / "calc.py").write_text("def add(a, b):\n    return a + b\n",
                                                encoding="utf-8")
        self.assertTrue(engine.candidate_scope()["clean"])


class NonRepairModeTests(unittest.TestCase):
    def test_non_testrepair_mode_has_no_attempt_or_checkpoint_state(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-nonrepair-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace)
        engine.update_plan("Change a value", ["value updated"], ["edit"], "engineering")
        engine.write_file("app.py", "VALUE = 2\n")
        self.assertIsNone(engine.repair_state)
        self.assertEqual(workspace.changes()[0]["file"], "app.py")
        self.assertNotIn("repair", engine.verification())
        with self.assertRaises(ValueError):
            engine.get_repair_attempt()


if __name__ == "__main__":
    unittest.main()
