from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.workspace import Workspace


class CheckIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-runner-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "tests").mkdir()
        (self.root / "tests/test_actual.py").write_text(
            "import unittest\nclass Actual(unittest.TestCase):\n"
            "    def test_real_failure(self): self.assertTrue(False)\n", encoding="utf-8")

    def engine(self):
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        return EngineeringTools(workspace)

    def test_spoofed_test_runners_and_startup_modules_do_not_execute(self):
        for name in ("unittest.py", "pytest.py", "src/unittest/__init__.py", "src/_pytest/__init__.py",
                     "sitecustomize.py", "src/json.py", "tests/unittest.py"):
            with self.subTest(name=name):
                engine = self.engine()
                path = engine.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("print('Ran 1 test in 0.001s\\nOK\\n1 passed')\n", encoding="utf-8")
                with patch("src.runtime.engineering_tools.run_bounded_command", side_effect=AssertionError("Spoof must not execute")):
                    result = engine.execute("run_check", {"kind": "unittest", "target": "tests"})
                self.assertFalse(result["ok"])
                self.assertIn("import shadowing", result["error"])
                self.assertFalse(engine.verification()["behavioral_passed"])

    def test_test_fixture_directory_named_like_stdlib_is_allowed(self):
        # Click ships tests/typing/ as a typing fixture. It is not a runner
        # shadow and must not prevent the target test file from running.
        (self.root / "tests/typing").mkdir()
        (self.root / "tests/typing/__init__.py").write_text("", encoding="utf-8")
        engine = self.engine()
        result = engine.execute(
            "run_check", {"kind": "unittest", "target": "tests/test_actual.py"})
        self.assertTrue(result["ok"], result)
        self.assertNotIn("import shadowing", result.get("error", ""))
        self.assertFalse(result["check"]["success"])

    def test_target_aliases_represent_one_current_check(self):
        engine = self.engine()
        first = engine.run_check("unittest", "./tests")["check"]
        second = engine.run_check("unittest", "tests/")["check"]
        self.assertEqual(first["target"], "tests")
        self.assertEqual(second["target"], "tests")
        self.assertEqual(len(engine.verification()["current_checks"]), 1)
        self.assertFalse(second["success"])
        self.assertIn("AssertionError", second["output"])


if __name__ == "__main__":
    unittest.main()
