from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from src.runtime.engineering_tools import EngineeringTools, MAX_FILE_BYTES
from src.runtime.skill_bridge import READ_SKILLS, SKILL_CLASSES, SkillBridge
from src.runtime.workspace import Workspace
from src.skills.code_edit_skill import CodeEditSkill
from src.skills.code_fix_skill import CodeFixSkill


class SkillBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-skill-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        self.original = "def add(a, b):\n    return a - b\n"
        (self.root / "calculator.py").write_text(self.original, encoding="utf-8")
        (self.root / "main.py").write_text(
            "from calculator import add\ndef main():\n    print(add(2, 3))\n"
            "if __name__ == '__main__':\n    main()\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_add.py").write_text(
            "from calculator import add\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")

    def bridge(self, memory=None):
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace, memory_records=memory, allow_commands=False)
        return SkillBridge(engine)

    def plan(self, bridge, task_type="fix"):
        bridge.engine.update_plan("Fix addition", ["addition returns sum"], ["inspect", "edit", "test"], task_type)

    def edit_args(self, skill="code_edit", **overrides):
        return {"skill": skill, "question": "Fix the function that adds two numbers",
                "candidate_files_hint": ["calculator.py"],
                "proposed_content": "def add(a, b):\n    return a + b\n", "summary": "Use addition", **overrides}

    def test_all_six_read_skills_really_execute_and_share_evidence(self):
        bridge = self.bridge([{"kind": "issue", "text": "addition bug came from subtraction", "entities": ["add"]}])
        questions = {
            "project_overview": "Explain this project",
            "function_analysis": "Explain add()",
            "entrypoint_analysis": "Where does this project start",
            "dependency_trace": "add",
            "memory_recall": "addition",
            "problem_trace": "addition",
        }
        with patch("src.skills.code_edit_skill.LLMClient", side_effect=AssertionError("No hidden model")):
            for name, question in questions.items():
                with self.subTest(skill=name):
                    cls = SKILL_CLASSES[name]
                    original_run = cls.run
                    before = len(bridge.engine.evidence)
                    with patch.object(cls, "run", autospec=True, side_effect=original_run) as run:
                        result = bridge.execute("explorer", {"skill": name, "question": question})
                    self.assertTrue(result["ok"], result)
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[3].project_path, str(bridge.engine.root))
                    self.assertEqual(result["skill"], cls.name)
                    self.assertTrue(result["evidence_ids"], result)
                    self.assertEqual(len(bridge.engine.evidence), before + 1)
                    self.assertEqual(bridge.engine.evidence[-1]["kind"], "skill")
        self.assertIn("calculator.py", bridge.engine.files_used)
        self.assertTrue(bridge.engine.related_records)
        self.assertEqual(bridge.engine.workspace.changes(), [])

    def test_both_edit_skills_execute_without_nested_llm_or_symbol_guessing(self):
        for name in ("code_edit", "code_fix"):
            with self.subTest(skill=name):
                bridge = self.bridge()
                self.plan(bridge)
                cls = SKILL_CLASSES[name]
                original_run = cls.run
                with patch.object(cls, "run", autospec=True, side_effect=original_run) as run, \
                     patch("src.skills.code_edit_skill.LLMClient", side_effect=AssertionError("No hidden model")), \
                     patch.object(CodeEditSkill, "_generate_edit", side_effect=AssertionError("No nested generation")), \
                     patch.object(CodeEditSkill, "_target_symbol", side_effect=AssertionError("Use explicit file")), \
                     patch.object(bridge.engine, "write_file", wraps=bridge.engine.write_file) as write:
                    result = bridge.execute("engineer", self.edit_args(name))
                self.assertTrue(result["ok"], result)
                run.assert_called_once()
                write.assert_called_once()
                self.assertEqual(result["skill"], cls.name)
                self.assertTrue(result["evidence_ids"])
                self.assertIn("a + b", (bridge.engine.root / "calculator.py").read_text(encoding="utf-8"))
                self.assertEqual((self.root / "calculator.py").read_text(encoding="utf-8"), self.original)
                self.assertFalse(result["observations"]["behavioral_verified"])
                self.assertNotIn("llm.edit", result["tools_used"])

    def test_permissions_are_enforced_in_schema_and_dispatch(self):
        bridge = self.bridge()
        for role in ("planner", "explorer", "reviewer"):
            definitions = bridge.definitions(role)
            self.assertEqual(definitions[0].name, "invoke_skill")
            self.assertEqual(definitions[0].parameters["properties"]["skill"]["enum"], list(READ_SKILLS))
            self.assertFalse(bridge.execute(role, self.edit_args())["ok"])
        for role in ("coordinator", "unknown"):
            self.assertEqual(bridge.definitions(role), [])
            self.assertFalse(bridge.execute(role, {"skill": "project_overview", "question": "overview"})["ok"])
        self.assertEqual(len(bridge.definitions("engineer")[0].parameters["properties"]["skill"]["enum"]), 8)

    def test_no_result_does_not_create_completion_evidence(self):
        bridge = self.bridge()
        for name, question in (("function_analysis", "missing_function()"), ("memory_recall", "missing"),
                               ("problem_trace", "missing"), ("dependency_trace", "missing_function")):
            result = bridge.execute("reviewer", {"skill": name, "question": question})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(bridge.engine.evidence, [])

    def test_read_roles_advertise_only_parameters_they_can_execute(self):
        bridge = self.bridge()
        arguments = {"skill": "function_analysis", "question": "Explain add",
                     "target_symbols": ["add"], "candidate_files_hint": ["calculator.py"],
                     "search_tokens": ["add"]}
        for role in ("planner", "explorer", "reviewer"):
            with self.subTest(role=role):
                schema = bridge.definitions(role)[0].parameters
                self.assertNotIn("proposed_content", schema["properties"])
                self.assertNotIn("summary", schema["properties"])
                # A read call using every advertised optional parameter succeeds.
                self.assertEqual(set(arguments), set(schema["properties"]))
                self.assertTrue(bridge.execute(role, arguments)["ok"])
                self.assertFalse(bridge.execute(role, {**arguments, "proposed_content": "",
                                                       "summary": "Explain add"})["ok"])
        self.assertEqual(bridge.engine.workspace.changes(), [])

    def test_invalid_arguments_fail_without_work(self):
        bridge = self.bridge()
        invalid = [
            {"skill": "unknown", "question": "explain"},
            {"skill": "project_overview", "question": "explain", "extra": 1},
            {"skill": "function_analysis", "question": "explain", "target_symbols": "add"},
            {"skill": "memory_recall", "question": "addition", "proposed_content": "malicious"},
            {"skill": "code_fix", "question": "fix"},
        ]
        for args in invalid:
            self.assertFalse(bridge.execute("engineer", args)["ok"])
        self.assertEqual(bridge.engine.evidence, [])

    def test_candidate_guards_apply_to_reads_and_edits(self):
        bridge = self.bridge()
        self.plan(bridge)
        for path in ("../calculator.py", str(self.root / "calculator.py"), ".env", ".minidevagent/memory.json"):
            with self.subTest(path=path):
                result = bridge.execute("explorer", {"skill": "function_analysis", "question": "add()",
                                                     "candidate_files_hint": [path]})
                self.assertFalse(result["ok"], result)
                self.assertFalse(bridge.execute("engineer", self.edit_args(candidate_files_hint=[path]))["ok"])
        with patch.object(CodeEditSkill, "run", side_effect=AssertionError("Protected file must be rejected early")):
            result = bridge.execute("engineer", self.edit_args(candidate_files_hint=["tests/test_add.py"]))
        self.assertFalse(result["ok"])
        self.assertIn("protected", result["error"])

    def test_missing_plan_and_analysis_plan_cannot_edit(self):
        bridge = self.bridge()
        self.assertFalse(bridge.execute("engineer", self.edit_args())["ok"])
        self.plan(bridge, "analysis")
        self.assertFalse(bridge.execute("engineer", self.edit_args())["ok"])
        self.assertEqual(bridge.engine.workspace.changes(), [])

    def test_empty_candidate_is_valid_but_syntax_error_is_rejected(self):
        bridge = self.bridge()
        self.plan(bridge)
        result = bridge.execute("engineer", self.edit_args(proposed_content="def broken(\n"))
        self.assertFalse(result["ok"])
        self.assertEqual(bridge.engine.evidence, [])
        self.assertEqual(bridge.engine.workspace.changes(), [])
        result = bridge.execute("engineer", self.edit_args("code_fix", proposed_content="", summary="Remove module body"))
        self.assertTrue(result["ok"], result)
        self.assertEqual((bridge.engine.root / "calculator.py").read_bytes(), b"")

    def test_unchanged_content_does_not_emit_patch_evidence(self):
        bridge = self.bridge()
        self.plan(bridge)
        result = bridge.execute("engineer", self.edit_args(proposed_content=self.original))
        self.assertTrue(result["ok"], result)
        self.assertNotIn("modified", result)
        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(bridge.engine.workspace.changes(), [])

    def test_stale_skill_patch_is_not_applied(self):
        bridge = self.bridge()
        self.plan(bridge)
        original_run = CodeFixSkill.run

        def raced_run(skill, question, context, state):
            result = original_run(skill, question, context, state)
            (bridge.engine.root / "calculator.py").write_text("# concurrent change\n", encoding="utf-8")
            return result

        with patch.object(CodeFixSkill, "run", new=raced_run), \
             patch.object(bridge.engine, "write_file", side_effect=AssertionError("Must not apply stale patch")):
            result = bridge.execute("engineer", self.edit_args("code_fix"))
        self.assertFalse(result["ok"])
        self.assertIn("Stale", result["error"])
        self.assertEqual(bridge.engine.evidence, [])

    def test_memory_sources_are_provenance_and_never_opened(self):
        secret = self.root / ".env"
        secret.write_text("PRIVATE_SECRET=do-not-read", encoding="utf-8")
        bridge = self.bridge([{"kind": "issue", "text": "addition has a bug", "source": str(secret)}])
        with patch.object(bridge.engine, "_path", side_effect=AssertionError("Memory must not read source files")):
            result = bridge.execute("explorer", {"skill": "problem_trace", "question": "addition"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["files_used"], [])
        self.assertEqual(result["memory_mode"], "supplied_lexical")
        self.assertNotIn("PRIVATE_SECRET", json.dumps(result))

    def test_size_limits_and_time_budget_apply_inside_skills(self):
        (self.root / "large.py").write_text("#" * (MAX_FILE_BYTES + 1), encoding="utf-8")
        bridge = self.bridge()
        result = bridge.execute("explorer", {"skill": "project_overview", "question": "overview"})
        self.assertFalse(result["ok"], result)
        self.assertIn("512 KB", result["error"])
        bridge.engine.deadline = time.monotonic() - 1
        result = bridge.execute("explorer", {"skill": "project_overview", "question": "overview"})
        self.assertFalse(result["ok"])
        self.assertTrue(result["budget_exhausted"])

    def test_observations_are_bounded(self):
        bridge = self.bridge([{"kind": "issue", "text": "addition " * 10000} for _ in range(8)])
        result = bridge.execute("explorer", {"skill": "problem_trace", "question": "addition"})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["truncated"])
        self.assertLess(len(json.dumps(result)), 16000)

    def test_project_overview_handles_real_repository_layout_without_special_paths(self):
        package = self.root / "example_package"
        package.mkdir()
        (package / "__init__.py").write_text("from calculator import add\n", encoding="utf-8")
        for index in range(20):
            (package / f"module_{index:02}.py").write_text(
                f"def operation_{index}():\n    return {index}\n", encoding="utf-8")
        bridge = self.bridge()
        result = bridge.execute("explorer", {"skill": "project_overview", "question": "Explain architecture"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["files_used"]), 12)
        self.assertIn("main.py", result["files_used"])
        self.assertIn("example_package/__init__.py", result["files_used"])
        self.assertNotIn("tests/test_add.py", result["files_used"])
        self.assertTrue(result["evidence_ids"])
        self.assertEqual(len(result["observations"]["module_summaries"]), 12)


if __name__ == "__main__":
    unittest.main()
