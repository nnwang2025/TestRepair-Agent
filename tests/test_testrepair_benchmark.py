import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import evaluate_agent  # noqa: E402
import validate_public_benchmark as public_validator  # noqa: E402
import validate_testrepair_benchmark as validator  # noqa: E402

EVALUATOR_MATERIAL = (ROOT / "evals" / "testrepair" / "oracle").is_dir()
REQUIRED_CATEGORIES = {
    "single-file-logic",
    "parameter-boundary",
    "exception-handling",
    "data-type",
    "multi-file-call-relationship",
    "state-and-data-processing",
    "exception-scope",
    "data-processing-order",
    "feedback-driven-localization",
    "multi-defect-feedback",
}


class TestRepairBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest_path = ROOT / "evals" / "testrepair" / "tasks.json"
        cls.tasks = []
        if EVALUATOR_MATERIAL:
            cls.tasks = evaluate_agent.load_manifest(cls.manifest_path)
            for task in cls.tasks:
                task["reference"] = str((cls.manifest_path.parent / task["reference"]).resolve())

    def test_manifest_has_ten_unique_tasks_with_required_categories(self):
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8-sig"))
        tasks = manifest["tasks"]
        self.assertEqual(len(tasks), 10)
        ids = [task["id"] for task in tasks]
        self.assertEqual(len(ids), len(set(ids)))
        categories = {task.get("category") for task in tasks}
        self.assertTrue(REQUIRED_CATEGORIES.issubset(categories))
        for task in tasks:
            self.assertEqual(task["task_type"], "fix")
            self.assertTrue(task["question"].strip())
            self.assertNotIn("oracle", task["question"])
            self.assertNotIn("evaluation_tests", task["question"])

    def test_public_fixture_validator_accepts_published_layout(self):
        report = public_validator.validate(ROOT / "evals" / "testrepair" / "tasks.v2.json")
        self.assertTrue(report["ok"])
        self.assertEqual(report["task_count"], 10)
        self.assertEqual(set(report["categories"]), REQUIRED_CATEGORIES)
        self.assertFalse(report["model_calls"])
        self.assertFalse(report["fixture_code_executed"])

    @unittest.skipUnless(EVALUATOR_MATERIAL, "evaluator-only oracle material is not published")
    def test_reference_and_acceptance_are_outside_agent_workspace(self):
        for task in self.tasks:
            with self.subTest(task=task["id"]):
                repo = Path(task["repo"]).resolve()
                reference = Path(task["reference"]).resolve()
                acceptance = Path(task["acceptance"]["source"]).resolve()
                self.assertTrue(repo.is_dir())
                self.assertTrue(reference.is_dir())
                self.assertTrue(acceptance.is_dir())
                self.assertFalse(reference.is_relative_to(repo))
                self.assertFalse(repo.is_relative_to(reference))
                self.assertFalse(acceptance.is_relative_to(repo))
                self.assertFalse(repo.is_relative_to(acceptance))
                self.assertFalse((repo / "oracle").exists())
                self.assertFalse((repo / "evaluation_tests").exists())
                self.assertTrue((repo / task["visible_tests"]).is_dir())
                self.assertTrue(any(acceptance.rglob("test*.py")))
                self.assertTrue(any(reference.rglob("*.py")))

    @unittest.skipUnless(EVALUATOR_MATERIAL, "evaluator-only oracle material is not published")
    def test_task_set_v2_makes_tr04_ordering_visible_and_reference_passes(self):
        manifest_path = ROOT / "evals" / "testrepair" / "tasks.v2.json"
        tasks = evaluate_agent.load_manifest(manifest_path)
        task = next(item for item in tasks
                    if item["id"] == "tr-04-tag-normalization-type")
        task["reference"] = str((manifest_path.parent / task["reference"]).resolve())
        self.assertTrue(task["repo"].endswith("tr-04-tag-normalization-type-v2"))
        result = validator.validate_task(task, python=sys.executable, timeout=60)
        self.assertTrue(result["ok"], result.get("problems"))
        self.assertFalse(result["baseline_visible"]["passed"])
        self.assertEqual(result["baseline_visible"]["tests_run"], 4)
        self.assertTrue(result["reference_visible"]["passed"])
        self.assertEqual(result["reference_visible"]["tests_run"], 4)
        self.assertTrue(result["reference_acceptance"]["passed"])
        self.assertEqual(result["reference_acceptance"]["executed_tests"], 4)

    @unittest.skipUnless(EVALUATOR_MATERIAL, "evaluator-only oracle material is not published")
    def test_all_baselines_fail_and_all_reference_fixes_pass(self):
        results = []
        for task in self.tasks:
            with self.subTest(task=task["id"]):
                result = validator.validate_task(task, python=sys.executable, timeout=60)
                results.append(result)
                self.assertTrue(result["ok"], result.get("problems"))
                self.assertFalse(result["baseline_visible"]["passed"])
                self.assertGreater(result["baseline_visible"]["tests_run"], 0)
                self.assertFalse(result["baseline_acceptance"]["passed"])
                self.assertTrue(result["baseline_acceptance"]["report_valid"])
                self.assertGreater(result["baseline_acceptance"]["executed_tests"], 0)
                self.assertEqual(result["baseline_acceptance"]["load_errors"], 0)
                self.assertTrue(result["reference_visible"]["passed"])
                self.assertGreater(result["reference_visible"]["tests_run"], 0)
                self.assertTrue(result["reference_acceptance"]["passed"])
                self.assertGreater(result["reference_acceptance"]["executed_tests"], 0)
                self.assertEqual(result["reference_acceptance"]["load_errors"], 0)
                self.assertTrue(result["reference_files"])
        self.assertEqual(len(results), 10)


if __name__ == "__main__":
    unittest.main()
