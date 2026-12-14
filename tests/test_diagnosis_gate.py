"""Real runtime gate: structured failures -> diagnosis -> authorized/rejected writes.

The unit tests use real candidate workspaces and real unittest subprocesses.
The benchmark integration tests use scripted model decisions (no network model),
while every file, tool, gate and test process is real.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from src.llm_client import ChatResponse, ToolCall
from src.runtime.engineering_tools import EngineeringTools
from src.runtime.multiagent import MultiAgentRunner, ROLES
from src.runtime.repair_contract import RepairContract
from src.runtime.skill_bridge import SkillBridge
from src.runtime.workspace import Workspace


BUGGY_CALC = "def add(a, b):\n    return a - b\n"
FIXED_CALC = "def add(a, b):\n    return a + b\n"


def observations(messages):
    return [json.loads(message["content"]) for message in messages if message["role"] == "tool"]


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


class GateTestBase(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-repair-gate-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def tools(self, root: Path) -> EngineeringTools:
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        return EngineeringTools(workspace)

    def calculator_project(self) -> Path:
        return self.project({
            "calculator.py": BUGGY_CALC,
            "other.py": "VALUE = 1\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calculator import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
            ),
        })

    def contract(self, **overrides) -> RepairContract:
        values = {
            "task_id": "tr-calc",
            "project_id": "calculator",
            "baseline_revision": None,
            "target_tests": ("test_calc.CalcTests.test_add",),
            "regression_tests": ("test_calc",),
            "allowed_edit_paths": ("calculator.py",),
            "max_attempts": 3,
        }
        values.update(overrides)
        return RepairContract(**values)

    def diagnosed(self, *, allowed=("calculator.py",), project=None) -> EngineeringTools:
        tools = self.tools(project or self.calculator_project())
        tools.enable_testrepair(self.contract(allowed_edit_paths=allowed))
        tools.update_plan("Fix addition", ["tests pass"], ["run", "diagnose", "edit"], "fix")
        check = tools.run_check("unittest", "tests")["check"]
        self.assertEqual(check["test_report"]["status"], "failed")
        report = tools.get_test_report()
        self.assertTrue(report["diagnosable"])
        read = tools.read_file("calculator.py")
        tools.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["calculator.py"],
            suspected_symbols=["add"],
            root_cause_hypothesis="The implementation subtracts instead of adding.",
            evidence_ids=[report["report_evidence_id"], read["evidence_id"]],
        )
        return tools


class DiagnosisGateTests(GateTestBase):
    SIGNATURE = "a" * 64

    def test_discovery_prefixed_report_id_matches_contract_selector_and_is_resolved(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract(
            target_tests=("test_calc",), regression_tests=("test_calc",)))
        revision = tools.workspace.revision()
        report = {
            "status": "failed",
            "revision": revision,
            "output_digest": "digest-1",
            "failures": [{
                "test_id": "tests/test_calc.py::CalcTests::test_add",
                "failure_signature": self.SIGNATURE,
                "frames": [],
            }],
        }
        evidence = {
            "e1": {"kind": "source", "revision": revision,
                   "detail": {"path": "calculator.py"}},
            "e2": {"kind": "verification", "revision": revision, "detail": {}},
        }
        diagnosis = tools.repair_state.submit_diagnosis(
            report=report,
            test_ids=["tests.test_calc.CalcTests.test_add"],
            failure_signatures=[self.SIGNATURE],
            suspected_files=["calculator.py"],
            suspected_symbols=["add"],
            root_cause_hypothesis="Hypothesis: subtraction is used instead of addition.",
            evidence_refs=["e1", "e2"],
            evidence_by_id=evidence,
            report_evidence_id="e2",
            current_revision=revision,
        )
        self.assertEqual(diagnosis.target_test_ids,
                         ["tests/test_calc.py::CalcTests::test_add"])
        self.assertEqual(diagnosis.status, "validated_degraded")
        self.assertEqual(tools.repair_state.contract.matching_targets(
            diagnosis.target_test_ids[0]), ["test_calc"])

        acceptance = tools.repair_state.acceptance_status([{
            "revision": revision, "kind": "pytest", "success": True,
            "test_report": {"status": "passed", "tests": [{
                "test_id": "tests.test_calc.CalcTests.test_add", "outcome": "passed"}]},
        }], revision)
        self.assertTrue(acceptance["satisfied"])

    def test_invalid_diagnosis_id_returns_available_ids_and_selectors(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract())
        revision = tools.workspace.revision()
        report = {
            "status": "failed",
            "revision": revision,
            "output_digest": "digest-2",
            "failures": [{
                "test_id": "tests/test_calc.py::CalcTests::test_add",
                "failure_signature": self.SIGNATURE,
                "frames": [],
            }],
        }
        evidence = {
            "e1": {"kind": "source", "revision": revision,
                   "detail": {"path": "calculator.py"}},
            "e2": {"kind": "verification", "revision": revision, "detail": {}},
        }
        with self.assertRaises(Exception) as caught:
            tools.repair_state.submit_diagnosis(
                report=report,
                test_ids=["invented_id"],
                failure_signatures=[self.SIGNATURE],
                suspected_files=["calculator.py"],
                suspected_symbols=["add"],
                root_cause_hypothesis="Hypothesis: subtraction is used.",
                evidence_refs=["e1", "e2"],
                evidence_by_id=evidence,
                report_evidence_id="e2",
                current_revision=revision,
            )
        detail = caught.exception.detail
        self.assertEqual(detail["reason"], "unknown_test_ids")
        self.assertIn("tests/test_calc.py::CalcTests::test_add",
                      detail["available_test_ids"])
        self.assertEqual(detail["contract_target_selectors"],
                         ["test_calc.CalcTests.test_add"])

    def test_real_failure_report_diagnosis_authorizes_edit_and_tests_remain_protected(self):
        tools = self.diagnosed()
        diagnosis = tools.repair_state.active_diagnosis()
        self.assertEqual(diagnosis.status, "validated")
        self.assertEqual(diagnosis.target_test_ids, ["test_calc.CalcTests.test_add"])
        self.assertEqual(diagnosis.suspected_files, ["calculator.py"])
        self.assertTrue(any(context["file"] == "calculator.py"
                            for context in tools.get_test_report()["source_contexts"]))

        written = tools.execute("write_file", {"path": "calculator.py", "content": FIXED_CALC})
        self.assertTrue(written["ok"])
        self.assertEqual(written["repair_authorization"]["decision"], "allowed")
        self.assertEqual(written["repair_authorization"]["diagnosis_id"], "d1")
        self.assertEqual(written["repair_attempt"]["attempt_id"], "a1")
        check = tools.execute("run_check", {"kind": "unittest", "target": "tests"})["check"]
        self.assertTrue(check["success"])

        for path, content in (("tests/test_calc.py", "changed"), ("pytest.ini", "[pytest]\n")):
            with self.subTest(path=path):
                denied = tools.execute("write_file", {"path": path, "content": content})
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["repair_gate"]["reason"], "protected_test_or_config")
        denied = tools.execute("delete_file", {"path": "tests/test_calc.py"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "protected_test_or_config")
        self.assertIn("assertEqual(add(2, 3), 5)",
                      (tools.root / "tests/test_calc.py").read_text(encoding="utf-8"))

    def test_repository_pytest_filter_cannot_hide_contract_target(self):
        root = self.project({
            "calculator.py": BUGGY_CALC,
            "pyproject.toml": (
                "[tool.pytest.ini_options]\n"
                "addopts = \"-k 'not test_add'\"\n"),
            "tests/test_calc.py": (
                "import unittest\nfrom calculator import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"),
        })
        tools = self.tools(root)
        tools.enable_testrepair(self.contract())
        check = tools.run_check("pytest", "tests")["check"]
        test_ids = [item.get("test_id") for item in check["test_report"]["tests"]]
        self.assertNotIn("test_calc.CalcTests.test_add", test_ids)
        acceptance = tools.repair_state.acceptance_status(
            [check], tools.workspace.revision())
        self.assertFalse(acceptance["satisfied"])
        self.assertIn("test_calc.CalcTests.test_add",
                      acceptance["missing_selectors"])

    def test_contract_diagnosis_seeds_plan_and_unblocks_engineer_edit(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract())
        check = tools.run_check("unittest", "tests")["check"]
        self.assertEqual(check["test_report"]["status"], "failed")
        report = tools.get_test_report()
        read = tools.read_file("calculator.py")
        result = tools.execute("submit_diagnosis", {
            "test_ids": report["failure_test_ids"],
            "failure_signatures": report["failure_signatures"],
            "suspected_files": ["calculator.py"],
            "suspected_symbols": ["add"],
            "root_cause_hypothesis": "The implementation subtracts instead of adding.",
            "evidence_ids": [report["report_evidence_id"], read["evidence_id"]],
        })
        self.assertTrue(result["ok"], result)
        self.assertEqual(tools.plan["task_type"], "fix")
        self.assertEqual(tools.plan["version"], 1)
        self.assertIn(
            "All RepairContract target and regression selectors pass on the current candidate",
            tools.plan["acceptance_criteria"])
        self.assertIn("No test or test-config files changed",
                      tools.plan["acceptance_criteria"])

        edited = tools.execute("replace_text", {
            "path": "calculator.py",
            "old_text": "    return a - b\n",
            "new_text": "    return a + b\n",
        })
        self.assertTrue(edited["ok"], edited)
        attempt = tools.repair_state.active_attempt()
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt.status, "editing")
        self.assertIn("calculator.py", attempt.edits)

    def test_contract_edit_without_diagnosis_gets_diagnosis_gate_not_update_plan(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract())
        result = tools.execute("replace_text", {
            "path": "calculator.py",
            "old_text": "    return a - b\n",
            "new_text": "    return a + b\n",
        })
        self.assertFalse(result["ok"])
        self.assertEqual(result["repair_gate"]["reason"], "diagnosis_required")
        self.assertEqual(tools.plan, {})
        self.assertEqual(tools.repair_state.attempts, [])
        self.assertNotIn("update_plan", result["error"])

    def test_planner_plan_is_not_overwritten_by_diagnosis_seed(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract())
        tools.update_plan("Planner objective", ["planner criterion"], ["step"], "fix")
        tools.run_check("unittest", "tests")
        report = tools.get_test_report()
        read = tools.read_file("calculator.py")
        result = tools.execute("submit_diagnosis", {
            "test_ids": report["failure_test_ids"],
            "failure_signatures": report["failure_signatures"],
            "suspected_files": ["calculator.py"],
            "suspected_symbols": ["add"],
            "root_cause_hypothesis": "The implementation subtracts instead of adding.",
            "evidence_ids": [report["report_evidence_id"], read["evidence_id"]],
        })
        self.assertTrue(result["ok"], result)
        self.assertEqual(tools.plan["objective"], "Planner objective")
        self.assertEqual(tools.plan["acceptance_criteria"], ["planner criterion"])
        self.assertEqual(tools.plan["version"], 1)

    def test_engineer_without_diagnosis_terminates_without_patch(self):
        project = self.calculator_project()
        edit = ("replace_text", {
            "path": "calculator.py",
            "old_text": "    return a - b\n",
            "new_text": "    return a + b\n",
        })
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            ("delegate", {"role": "engineer", "evidence_ids": [],
                          "objective": "Edit calculator.py to fix the failing test"}),
            ("finish", {"status": "blocked", "evidence_ids": [],
                        "summary": "Engineer could not establish a diagnosis; stopped"}),
        ])
        models["engineer"] = ScriptedModel([
            ("run_check", {"kind": "unittest", "target": "tests"}),
            edit, edit, edit,
        ])
        result = MultiAgentRunner(
            llm_factory=models.__getitem__, max_steps=10, max_seconds=30,
            max_worker_steps=6).run(
            "Repair the failing test", str(project), repair_contract=self.contract())

        self.assertEqual(result["status"], "blocked", result["answer"])
        self.assertIsNone(result["pending_patch"])
        self.assertEqual(result["repair"]["diagnoses"], [])
        self.assertEqual(result["repair"]["attempts"], [])
        self.assertEqual((project / "calculator.py").read_text(encoding="utf-8"),
                         BUGGY_CALC)
        self.assertTrue(any(item.get("step") == "修复门禁拒绝"
                            for item in result["agent_trace"]))

    def test_missing_diagnosis_and_forged_or_insufficient_evidence_cannot_authorize(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract())
        tools.update_plan("Fix addition", ["tests pass"], ["run", "diagnose"], "fix")
        check = tools.run_check("unittest", "tests")["check"]
        report = tools.get_test_report()
        evidence_ids = [report["report_evidence_id"]] + [
            context["evidence_id"] for context in report["source_contexts"]]

        denied = tools.execute("write_file", {"path": "calculator.py", "content": FIXED_CALC})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "diagnosis_required")
        self.assertEqual((tools.root / "calculator.py").read_text(), BUGGY_CALC)

        cases = [
            ({"test_ids": ["test_calc.CalcTests.nonexistent"],
              "evidence_ids": evidence_ids}, "unknown_test_ids"),
            ({"evidence_ids": [*evidence_ids, "e999"]}, "unknown_evidence_ids"),
            ({"evidence_ids": [report["report_evidence_id"]]}, "source_evidence_required"),
            ({"failure_signatures": ["c" * 64]}, "failure_signature_mismatch"),
        ]
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                args = {
                    "test_ids": report["failure_test_ids"],
                    "failure_signatures": report["failure_signatures"],
                    "suspected_files": ["calculator.py"],
                    "suspected_symbols": ["add"],
                    "root_cause_hypothesis": "Hypothesis",
                    "evidence_ids": evidence_ids,
                }
                args.update(overrides)
                result = tools.execute("submit_diagnosis", args)
                self.assertFalse(result["ok"])
                self.assertEqual(result["repair_gate"]["reason"], reason)
        self.assertEqual(tools.repair_state.diagnoses, [])

    def test_stale_diagnosis_after_external_revision_change_blocks_edit(self):
        tools = self.diagnosed()
        target = tools.root / "calculator.py"
        target.write_text(BUGGY_CALC + "\n# external edit\n", encoding="utf-8")
        denied = tools.execute("replace_text", {
            "path": "calculator.py", "old_text": "a - b", "new_text": "a + b"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "stale_diagnosis")
        self.assertIn("# external edit", target.read_text(encoding="utf-8"))

        no_report = tools.execute("get_test_report", {})
        self.assertFalse(no_report["ok"])
        self.assertIn("No current-revision structured test report", no_report["error"])
        no_diagnosis = tools.execute("submit_diagnosis", {
            "test_ids": ["test_calc.CalcTests.test_add"], "failure_signatures": ["a" * 64],
            "suspected_files": ["calculator.py"], "suspected_symbols": ["add"],
            "root_cause_hypothesis": "stale", "evidence_ids": ["e1", "e2"]})
        self.assertFalse(no_diagnosis["ok"])
        self.assertIn("No current-revision structured test report", no_diagnosis["error"])

    def test_traversal_symlink_and_indirect_skill_writes_cannot_bypass(self):
        tools = self.diagnosed()
        outside = tools.root.parent / "escape.py"
        for path in ("../escape.py", str(tools.root / "absolute.py")):
            with self.subTest(path=path):
                denied = tools.execute("write_file", {"path": path, "content": "ESCAPED = True\n"})
                self.assertFalse(denied["ok"])
                self.assertFalse(outside.exists())
                self.assertFalse((tools.root / "absolute.py").exists())

        link = tools.root / "linked.py"
        try:
            os.symlink(tools.root / "calculator.py", link)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            denied = tools.execute("write_file", {"path": "linked.py", "content": FIXED_CALC})
            self.assertFalse(denied["ok"])
            self.assertEqual((tools.root / "calculator.py").read_text(), BUGGY_CALC)
            # The workspace fail-closes while any candidate link exists. Remove
            # the test link before exercising the separate skill write gate.
            link.unlink(missing_ok=True)

        bridge = SkillBridge(tools)
        before = (tools.root / "other.py").read_text()
        result = bridge.execute("engineer", {
            "skill": "code_edit",
            "question": "Update other module",
            "candidate_files_hint": ["other.py"],
            "proposed_content": "VALUE = 2\n",
            "summary": "Change the constant",
        })
        self.assertFalse(result["ok"])
        self.assertEqual(result["repair_gate"]["reason"], "outside_allowed_paths")
        self.assertEqual((tools.root / "other.py").read_text(), before)

    def test_legal_multi_file_writes_share_attempt_across_revision_change(self):
        root = self.project({
            "base.py": "def value():\n    return 1\n",
            "calc.py": "from base import value\n\ndef add(a, b):\n    return value() + b\n",
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
            ),
        })
        tools = self.tools(root)
        tools.enable_testrepair(self.contract(
            target_tests=("test_calc.CalcTests.test_add",),
            regression_tests=("test_calc",),
            allowed_edit_paths=("base.py", "calc.py")))
        tools.update_plan("Fix addition", ["tests pass"], ["run", "diagnose", "edit"], "fix")
        tools.run_check("unittest", "tests")
        report = tools.get_test_report()
        base_read = tools.read_file("base.py")
        calc_read = tools.read_file("calc.py")
        tools.submit_diagnosis(
            test_ids=report["failure_test_ids"],
            failure_signatures=report["failure_signatures"],
            suspected_files=["base.py", "calc.py"],
            suspected_symbols=["value", "add"],
            root_cause_hypothesis="The base value plus operand is short by one.",
            evidence_ids=[report["report_evidence_id"], base_read["evidence_id"],
                          calc_read["evidence_id"]],
        )
        first = tools.write_file("base.py", "def value():\n    return 2\n")
        second = tools.write_file(
            "calc.py", "from base import value\n\ndef add(a, b):\n    return value() + b  # repaired\n")
        self.assertEqual(first["repair_attempt"]["attempt_id"], "a1")
        self.assertEqual(second["repair_attempt"]["attempt_id"], "a1")
        self.assertEqual(second["repair_attempt"]["edits"], ["base.py", "calc.py"])
        self.assertNotEqual(first["revision"], second["revision"])
        check = tools.run_check("unittest", "tests")["check"]
        self.assertTrue(check["success"])

    def test_execution_budget_is_enforced_at_the_test_tool_boundary(self):
        tools = self.tools(self.calculator_project())
        tools.enable_testrepair(self.contract(
            execution_budget={"max_test_runs": 1, "max_seconds": 300}))
        tools.run_check("unittest", "tests")
        denied = tools.execute("run_check", {"kind": "unittest", "target": "tests"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "execution_budget_exhausted")
        self.assertEqual(denied["repair_gate"]["max_test_runs"], 1)

        timed = self.tools(self.calculator_project())
        timed.enable_testrepair(self.contract(
            execution_budget={"max_test_runs": 6, "max_seconds": 0}))
        denied = timed.execute("run_check", {"kind": "unittest", "target": "tests"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["repair_gate"]["reason"], "execution_budget_exhausted")

    def test_contract_activation_is_run_scoped_and_absent_in_existing_mode(self):
        root = self.calculator_project()
        plain = self.tools(root)
        self.assertNotIn("get_test_report", plain.schemas)
        self.assertNotIn("submit_diagnosis", plain.schemas)
        result = plain.execute("get_test_report", {})
        self.assertFalse(result["ok"])
        self.assertIn("Unknown tool", result["error"])

        active = self.tools(root)
        contract = active.enable_testrepair(self.contract())
        self.assertIn("get_test_report", active.schemas)
        self.assertIn("submit_diagnosis", active.schemas)
        with self.assertRaises(Exception):
            active.enable_testrepair(self.contract(task_id="other-task"))
        self.assertEqual(active.repair_contract.contract_id, contract.contract_id)
        state = active.get_repair_contract()
        self.assertEqual(state["contract"]["task_id"], "tr-calc")
        self.assertFalse(state["gate"]["write_allowed"])


# --------------------------------------------------------------------------
# Real fixtures through the multi-agent runtime with scripted model decisions.
# --------------------------------------------------------------------------

FIXTURES = Path(__file__).resolve().parents[1] / "evals" / "testrepair" / "fixtures"

FIXTURE_CASES = {
    "tr-01": {
        "fixture": "tr-01-clamp-boundary",
        "allowed": ["clamp.py"],
        "targets": ["test_clamp.ClampTests.test_above_range"],
        "regression": ["test_clamp"],
        "files": ["clamp.py"],
        "symbols": ["clamp"],
        "hypothesis": "The above-range branch returns the lower bound.",
        "writes": [("clamp.py",
                    "def clamp(value, low, high):\n    if value < low:\n        return low\n"
                    "    if value > high:\n        return high\n    return value\n")],
        "changed": {"clamp.py"},
    },
    "tr-05": {
        "fixture": "tr-05-checkout-tax-call",
        "allowed": ["checkout.py"],
        "targets": ["test_checkout.CheckoutTests.test_total_includes_tax"],
        "regression": ["test_checkout"],
        "files": ["checkout.py"],
        "symbols": ["total"],
        "hypothesis": "The total omits the tax already defined by the pricing module.",
        "writes": [("checkout.py",
                    "from pricing import tax\n\n\ndef total(items):\n"
                    "    subtotal = sum(item[\"price\"] * item[\"qty\"] for item in items)\n"
                    "    return round(subtotal + tax(subtotal), 2)\n")],
        "changed": {"checkout.py"},
    },
    "tr-10": {
        "fixture": "tr-10-config-store-multifailure",
        "allowed": ["parser.py", "store.py"],
        "targets": ["test_config.ConfigTests.test_parse_pairs_returns_mapping",
                    "test_config.ConfigTests.test_missing_key_returns_none"],
        "regression": ["test_config"],
        "files": ["parser.py", "store.py"],
        "symbols": ["parse_pairs", "Store"],
        "hypothesis": "Parsing returns pairs instead of a stripped mapping, and missing keys raise.",
        "writes": [
            ("parser.py",
             "def parse_pairs(text):\n    result = {}\n    for line in text.splitlines():\n"
             "        line = line.strip()\n        if not line:\n            continue\n"
             "        key, value = line.split(\"=\", 1)\n"
             "        result[key.strip()] = value.strip()\n    return result\n"),
            ("store.py",
             "class Store:\n    def __init__(self):\n        self._data = {}\n\n"
             "    def put(self, key, value):\n        self._data[key] = value\n\n"
             "    def get(self, key):\n        return self._data.get(key)\n"),
        ],
        "changed": {"parser.py", "store.py"},
    },
}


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


def submit_diagnosis(case):
    def action(messages):
        report = observations(messages)[-1]
        evidence_ids = [report["report_evidence_id"]] + [
            context["evidence_id"] for context in report["source_contexts"]]
        return "submit_diagnosis", {
            "test_ids": report["failure_test_ids"],
            "failure_signatures": report["failure_signatures"],
            "suspected_files": case["files"],
            "suspected_symbols": case["symbols"],
            "root_cause_hypothesis": case["hypothesis"],
            "evidence_ids": evidence_ids,
        }
    return action


def report_engineer(messages):
    check = observations(messages)[-1]["check"]
    return "report", {"summary": "Diagnosis submitted, edits made, target tests pass",
                      "evidence_ids": [check["evidence_id"]],
                      "findings": [], "verdict": "done"}


def finish_needs_review(messages):
    ids = observations(messages)[-1].get("evidence_ids", [])
    return "finish", {"status": "needs_review", "summary": "Repair candidate ready for review",
                      "evidence_ids": ids}


class BenchmarkIntegrationTests(GateTestBase):
    def run_case(self, case):
        models = {role: ScriptedModel([]) for role in ROLES}
        models["coordinator"] = ScriptedModel([
            delegate("planner", "Define acceptance criteria"),
            delegate("engineer", "Run the failing tests, diagnose, and repair only the production code"),
            finish_needs_review,
        ])
        models["planner"] = ScriptedModel([plan_action(), report_plan])
        engineer_actions = [
            ("run_check", {"kind": "unittest", "target": "tests"}),
            ("get_test_report", {}),
            submit_diagnosis(case),
        ]
        engineer_actions += [("write_file", {"path": path, "content": content})
                             for path, content in case["writes"]]
        engineer_actions += [
            ("run_check", {"kind": "unittest", "target": "tests"}),
            report_engineer,
        ]
        models["engineer"] = ScriptedModel(engineer_actions)

        fixture = FIXTURES / case["fixture"]
        original = (fixture / case["files"][0]).read_text(encoding="utf-8")
        contract = RepairContract.from_mapping({
            "task_id": case["fixture"],
            "project_id": case["fixture"],
            "baseline_revision": None,
            "target_tests": case["targets"],
            "regression_tests": case["regression"],
            "allowed_edit_paths": case["allowed"],
            "max_attempts": 2,
        })
        result = MultiAgentRunner(llm_factory=models.__getitem__, max_steps=30,
                                  max_seconds=90).run(
            "Repair the visible failing tests without changing tests or configuration",
            str(fixture), repair_contract=contract)
        return result, fixture, original

    def test_tr_01_real_fixture_diagnosis_and_authorized_edit(self):
        result, fixture, original = self.run_case(FIXTURE_CASES["tr-01"])
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]}, {"clamp.py"})
        self.assertEqual((fixture / "clamp.py").read_text(encoding="utf-8"), original)
        repair = result["repair"]
        self.assertEqual(len(repair["diagnoses"]), 1)
        self.assertEqual(len(repair["attempts"]), 1)
        self.assertEqual(repair["diagnoses"][0]["suspected_files"], ["clamp.py"])
        self.assertEqual(repair["attempts"][0]["edits"], ["clamp.py"])
        self.assertEqual(repair["attempts"][0]["status"], "passed")
        self.assertTrue(repair["attempts"][0]["checkpoint_id"].startswith("cp-"))
        self.assertTrue(repair["attempts"][0]["test_run_ids"])
        self.assertTrue(repair["attempts"][0]["patch_digest"])
        self.assertTrue(result["verification"]["current_checks"][-1]["success"])
        steps = [item["step"] for item in result["agent_trace"]]
        self.assertIn("测试报告读取", steps)
        self.assertIn("诊断已校验", steps)
        self.assertIn("修复门禁通过", steps)

    def test_tr_05_assertion_in_test_localizes_imported_production_file(self):
        result, fixture, original = self.run_case(FIXTURE_CASES["tr-05"])
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]}, {"checkout.py"})
        self.assertEqual((fixture / "checkout.py").read_text(encoding="utf-8"), original)
        diagnosis = result["repair"]["diagnoses"][0]
        self.assertEqual(diagnosis["target_test_ids"],
                         ["test_checkout.CheckoutTests.test_total_includes_tax"])
        self.assertEqual(diagnosis["suspected_files"], ["checkout.py"])
        self.assertTrue(result["verification"]["current_checks"][-1]["success"])

    def test_tr_10_two_failures_two_files_one_attempt(self):
        result, fixture, original = self.run_case(FIXTURE_CASES["tr-10"])
        self.assertEqual(result["status"], "needs_review", result["answer"])
        self.assertEqual({item["file"] for item in result["pending_patch"]["changes"]},
                         {"parser.py", "store.py"})
        self.assertEqual((fixture / "parser.py").read_text(encoding="utf-8"),
                         "def parse_pairs(text):\n    result = []\n"
                         "    for line in text.splitlines():\n        if line:\n"
                         "            key, value = line.split(\"=\", 1)\n"
                         "            result.append((key, value))\n    return result\n")
        repair = result["repair"]
        self.assertEqual(len(repair["diagnoses"]), 1)
        self.assertEqual(len(repair["diagnoses"][0]["target_test_ids"]), 2)
        self.assertEqual(len(repair["attempts"]), 1)
        self.assertEqual(repair["attempts"][0]["edits"], ["parser.py", "store.py"])
        self.assertTrue(result["verification"]["current_checks"][-1]["success"])


if __name__ == "__main__":
    unittest.main()
