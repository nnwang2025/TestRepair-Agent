import sys
import tempfile
import unittest
from pathlib import Path

from src.runtime.engineering_tools import EngineeringTools, run_bounded_command
from src.runtime.test_diagnostics import (
    ALL_SKIPPED,
    COLLECTION_ERROR,
    ERROR,
    FAILED,
    NO_TESTS,
    PASSED,
    TIMEOUT,
    UNKNOWN,
    parse_junit_xml,
    parse_pytest_output,
    parse_unittest_output,
)
from src.runtime.workspace import Workspace


class StructuredTestDiagnosticsTests(unittest.TestCase):
    def project(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="mda-diagnostics-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for relative, content in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return root

    def tools(self, root: Path) -> EngineeringTools:
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        return EngineeringTools(workspace)

    def run_unittest(self, root: Path, target: str = "tests") -> dict:
        return run_bounded_command(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(root / target),
             "-p", "test*.py", "-v"],
            root, 30,
        )

    def run_pytest(self, root: Path) -> tuple:
        with tempfile.TemporaryDirectory(prefix="mda-junit-report-") as directory:
            xml = Path(directory) / "report.xml"
            completed = run_bounded_command(
                [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short", "--color=no",
                 "-p", "no:cacheprovider", "-o", "addopts=", f"--junitxml={xml}", "--", str(root / "tests")],
                root, 30,
            )
            report = parse_junit_xml(
                xml, root=root, output=completed["output"], exit_code=completed["returncode"],
                timed_out=completed["timed_out"], output_truncated=completed["output_truncated"],
                output_bytes=completed["output_bytes"],
            )
            return report, completed

    def test_pytest_multiple_failures_have_ids_frames_and_signatures(self):
        root = self.project({
            "things.py": "def broken():\n    raise ValueError('nope')\n"
                         "def add(a, b):\n    return a - b\n",
            "tests/test_things.py": "import pytest\nfrom things import broken, add\n"
                                    "def test_add():\n    assert add(2, 3) == 5\n"
                                    "def test_value():\n    broken()\n"
                                    "@pytest.mark.skip(reason='later')\n"
                                    "def test_skip():\n    pass\n",
        })
        report, completed = self.run_pytest(root)
        self.assertEqual(completed["returncode"], 1)
        self.assertEqual(report.status, FAILED)
        self.assertEqual(report.tests_collected, 3)
        self.assertEqual(report.failed, 2)
        self.assertEqual(report.skipped, 1)
        self.assertEqual(report.passed, 0)
        self.assertEqual(len(report.failures), 2)
        by_name = {failure.test_id.rsplit("::", 1)[-1]: failure for failure in report.failures}
        self.assertEqual(set(by_name), {"test_add", "test_value"})
        self.assertEqual(by_name["test_add"].kind, "assertion")
        self.assertEqual(by_name["test_add"].exception_type, None)
        self.assertEqual(by_name["test_value"].exception_type, "ValueError")
        self.assertEqual(by_name["test_add"].file, "tests/test_things.py")
        self.assertEqual(by_name["test_add"].line, 4)
        self.assertTrue(any(frame.file == "things.py" for frame in by_name["test_value"].frames))
        self.assertNotEqual(by_name["test_add"].failure_signature,
                            by_name["test_value"].failure_signature)
        self.assertIn("assert -1 == 5", report.output_tail or "")
        self.assertTrue(report.output_digest)
        self.assertIn("assert -1 == 5", by_name["test_add"].raw or "")

    def test_unittest_failure_error_skip_and_collection_failure(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": "import unittest\nfrom calc import add\n"
                                  "class CalcTests(unittest.TestCase):\n"
                                  "    def test_fail(self): self.assertEqual(add(2, 3), 5)\n"
                                  "    def test_error(self): raise RuntimeError('boom')\n"
                                  "    @unittest.skip('later')\n"
                                  "    def test_skip(self): pass\n",
        })
        completed = self.run_unittest(root)
        report = parse_unittest_output(completed["output"], root=root,
                                       exit_code=completed["returncode"])
        self.assertEqual(report.status, FAILED)
        self.assertEqual(report.tests_collected, 3)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.errors, 1)
        self.assertEqual(report.skipped, 1)
        by_name = {failure.test_id.rsplit(".", 1)[-1]: failure for failure in report.failures}
        self.assertEqual(by_name["test_fail"].exception_type, "AssertionError")
        self.assertEqual(by_name["test_error"].exception_type, "RuntimeError")
        self.assertEqual(by_name["test_fail"].file, "tests/test_calc.py")
        self.assertIn("AssertionError", by_name["test_fail"].raw or "")

        broken = self.project({"bad/test_bad.py": "import missing_module_xyz\n"})
        completed = self.run_unittest(broken, "bad")
        collection = parse_unittest_output(completed["output"], root=broken,
                                           exit_code=completed["returncode"])
        self.assertEqual(collection.status, COLLECTION_ERROR)
        self.assertTrue(collection.collection_error)
        self.assertEqual(len(collection.failures), 1)
        self.assertEqual(collection.failures[0].kind, "collection")
        self.assertEqual(collection.failures[0].exception_type, "ModuleNotFoundError")

    def test_zero_tests_all_skipped_timeout_and_unparseable(self):
        empty = self.project({"tests/test_empty.py": "# no tests\n"})
        completed = self.run_unittest(empty)
        report = parse_unittest_output(completed["output"], root=empty,
                                       exit_code=completed["returncode"])
        self.assertEqual(report.status, NO_TESTS)
        self.assertEqual(report.tests_run, 0)

        skipped = self.project({
            "tests/test_skip.py": "import unittest\n@unittest.skip('later')\n"
                                  "class SkipTests(unittest.TestCase):\n"
                                  "    def test_skip(self): pass\n",
        })
        completed = self.run_unittest(skipped)
        report = parse_unittest_output(completed["output"], root=skipped,
                                       exit_code=completed["returncode"])
        self.assertEqual(report.status, ALL_SKIPPED)
        self.assertEqual(report.skipped, 1)
        self.assertEqual(report.tests_run, 0)

        timeout = parse_unittest_output("", root=empty, timed_out=True)
        self.assertEqual(timeout.status, TIMEOUT)
        self.assertTrue(timeout.timed_out)
        self.assertEqual(parse_pytest_output("", root=empty, timed_out=True).status, TIMEOUT)

        truncated_skip = parse_unittest_output(
            "----------------------------------------------------------------------\n"
            "Ran 1 test in 0.001s\n\nOK (skipped=1)\n",
            root=empty, output_truncated=True,
        )
        self.assertEqual(truncated_skip.status, ALL_SKIPPED)
        self.assertEqual(truncated_skip.skipped, 1)
        self.assertTrue(truncated_skip.output_truncated)

        pytest_empty = self.project({"tests/test_empty.py": "# no tests\n"})
        pytest_zero, _ = self.run_pytest(pytest_empty)
        self.assertEqual(pytest_zero.status, NO_TESTS)
        self.assertEqual(pytest_zero.tests_collected, 0)

        pytest_broken = self.project({"tests/test_bad.py": "import missing_module_xyz\n"})
        pytest_collection, _ = self.run_pytest(pytest_broken)
        self.assertEqual(pytest_collection.status, COLLECTION_ERROR)
        self.assertTrue(pytest_collection.collection_error)
        self.assertTrue(pytest_collection.failures)
        self.assertEqual(pytest_collection.failures[0].kind, "collection")
        self.assertEqual(pytest_collection.failures[0].exception_type, "ModuleNotFoundError")

        unparseable = parse_pytest_output("not a test report", root=empty, exit_code=0,
                                          output_truncated=True)
        self.assertEqual(unparseable.status, UNKNOWN)
        self.assertFalse(unparseable.status == PASSED)
        self.assertTrue(unparseable.output_truncated)
        self.assertTrue(unparseable.parse_warnings)
        self.assertTrue(unparseable.output_digest)

        fallback = parse_pytest_output(
            "FAILED tests/test_calc.py::test_add - ValueError: boom\n"
            "1 failed in 0.01s\n",
            root=empty, exit_code=1,
        )
        self.assertEqual(fallback.status, FAILED)
        self.assertEqual(fallback.failed, 1)
        self.assertEqual(fallback.failures[0].exception_type, "ValueError")
        self.assertEqual(fallback.failures[0].message, "boom")

        fallback_error = parse_pytest_output(
            "ERROR tests/test_calc.py - ImportError: cannot import name 'x'\n"
            "1 error in 0.01s\n",
            root=empty, exit_code=2,
        )
        self.assertEqual(fallback_error.status, ERROR)
        self.assertEqual(fallback_error.errors, 1)
        self.assertEqual(fallback_error.failures[0].outcome, ERROR)

        bad_xml = empty / "bad.xml"
        bad_xml.write_text("<not-xml", encoding="utf-8")
        invalid = parse_junit_xml(bad_xml, root=empty)
        self.assertEqual(invalid.status, UNKNOWN)
        self.assertTrue(invalid.parse_warnings)

    def test_failure_signature_is_stable_across_roots_and_line_changes(self):
        base_files = {
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": "import unittest\nfrom calc import add\n"
                                  "class CalcTests(unittest.TestCase):\n"
                                  "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        }
        first = self.project(base_files)
        second = self.project({
            "calc.py": base_files["calc.py"],
            "tests/test_calc.py": "\n\n# line-number-only change\n" + base_files["tests/test_calc.py"],
        })
        reports = []
        for root in (first, second):
            completed = self.run_unittest(root)
            reports.append(parse_unittest_output(completed["output"], root=root,
                                                 exit_code=completed["returncode"]))
        first_failure = reports[0].failures[0]
        second_failure = reports[1].failures[0]
        self.assertEqual(first_failure.failure_signature, second_failure.failure_signature)
        self.assertNotEqual(first_failure.line, second_failure.line)

        different = self.project({
            "calc.py": base_files["calc.py"],
            "tests/test_calc.py": "import unittest\nfrom calc import add\n"
                                  "class CalcTests(unittest.TestCase):\n"
                                  "    def test_other(self): self.assertEqual(add(2, 3), 6)\n",
        })
        completed = self.run_unittest(different)
        other = parse_unittest_output(completed["output"], root=different,
                                      exit_code=completed["returncode"])
        self.assertNotEqual(first_failure.failure_signature, other.failures[0].failure_signature)

    def test_run_check_adds_structured_report_and_preserves_legacy_fields(self):
        root = self.project({
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/test_calc.py": "import unittest\nfrom calc import add\n"
                                  "class CalcTests(unittest.TestCase):\n"
                                  "    def test_one(self): self.assertEqual(add(1, 2), 3)\n"
                                  "    def test_two(self): self.assertEqual(add(2, 2), 4)\n",
        })
        tools = self.tools(root)
        check = tools.run_check("unittest", "tests")["check"]
        self.assertTrue(check["success"])
        self.assertEqual(check["tests_run"], 2)
        self.assertTrue(check["behavioral"])
        self.assertTrue(check["test_report_parse_ok"])
        self.assertEqual(check["test_report"]["status"], PASSED)
        self.assertEqual(check["test_report"]["revision"], check["revision"])
        self.assertEqual(check["test_report"]["command"], check["command"])
        self.assertEqual(check["test_report"]["tests_collected"], 2)
        self.assertFalse(list(root.rglob("*.xml")))

        failing = self.project({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": "import unittest\nfrom calc import add\n"
                                  "class CalcTests(unittest.TestCase):\n"
                                  "    def test_one(self): self.assertEqual(add(2, 3), 5)\n",
        })
        tools = self.tools(failing)
        check = tools.run_check("pytest", "tests")["check"]
        self.assertFalse(check["success"])
        # Count executed tests (passed + failed), not only the "N passed" summary.
        self.assertEqual(check["tests_run"], 1)
        self.assertEqual(check["test_report"]["tests_run"], 1)
        self.assertEqual(check["test_report"]["status"], FAILED)
        self.assertEqual(check["test_report"]["failed"], 1)
        self.assertEqual(check["test_report"]["revision"], check["revision"])
        self.assertFalse(list(failing.rglob("*.xml")))

        empty = self.project({"tests/test_empty.py": "# no tests\n"})
        tools = self.tools(empty)
        check = tools.run_check("unittest", "tests")["check"]
        self.assertFalse(check["behavioral"])
        self.assertEqual(check["test_report"]["status"], NO_TESTS)

        skipped = self.project({
            "tests/test_skip.py": "import unittest\n@unittest.skip('later')\n"
                                  "class SkipTests(unittest.TestCase):\n"
                                  "    def test_skip(self): pass\n",
        })
        tools = self.tools(skipped)
        check = tools.run_check("unittest", "tests")["check"]
        self.assertFalse(check["behavioral"])
        self.assertEqual(check["test_report"]["status"], ALL_SKIPPED)

    def test_run_check_does_not_treat_unparseable_output_as_pass(self):
        root = self.project({
            "tests/test_exit.py": "import os, unittest\n"
                                  "class ExitTests(unittest.TestCase):\n"
                                  "    def test_exit(self): os._exit(0)\n",
        })
        tools = self.tools(root)
        check = tools.run_check("unittest", "tests")["check"]
        self.assertFalse(check["success"])
        self.assertFalse(check["test_report_parse_ok"])
        self.assertEqual(check["test_report"]["status"], UNKNOWN)
        self.assertIn("could not be parsed", check["note"])


if __name__ == "__main__":
    unittest.main()
