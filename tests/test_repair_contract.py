"""Trusted RepairContract constraints: immutable, canonical and non-weakenable."""
import unittest

from src.runtime.repair_contract import (
    RepairContract,
    RepairContractError,
    canonical_test_tokens,
    is_test_or_config_path,
    normalize_relative_path,
    path_matches,
    test_matches as selector_matches,
)


REV = "a" * 64
REV2 = "b" * 64


def contract(**overrides):
    values = {
        "task_id": "tr-contract",
        "project_id": "project-1",
        "baseline_revision": REV,
        "target_tests": ("pkg.test_mod.TestClass.test_fail",),
        "regression_tests": ("pkg.test_mod",),
        "allowed_edit_paths": ("pkg/mod.py", "lib"),
    }
    values.update(overrides)
    return RepairContract(**values)


class RepairContractTests(unittest.TestCase):
    def test_contract_validates_identity_and_baseline(self):
        item = contract()
        self.assertEqual(len(item.contract_id), 64)
        self.assertEqual(item.contract_version, 1)
        self.assertEqual(item.baseline_revision, REV)
        self.assertEqual(item.max_attempts, 3)
        self.assertEqual(item.execution_budget, {"max_test_runs": 6, "max_seconds": 300})

        with self.assertRaises(RepairContractError):
            contract(baseline_revision="not-a-sha")
        with self.assertRaises(RepairContractError):
            contract(task_id="")
        with self.assertRaises(RepairContractError):
            contract(task_id="bad id")
        with self.assertRaises(RepairContractError):
            contract(max_attempts=0)
        with self.assertRaises(RepairContractError):
            contract(execution_budget={"max_test_runs": -1})
        with self.assertRaises(RepairContractError):
            contract(target_tests=())
        with self.assertRaises(RepairContractError):
            contract(regression_tests=())

    def test_path_checks_are_canonical_and_lexically_bounded(self):
        self.assertEqual(normalize_relative_path("pkg/mod.py"), "pkg/mod.py")
        for unsafe in ("/tmp/x.py", "../x.py", "pkg/../x.py", "pkg\\mod.py",
                       "C:/x.py", "pkg//mod.py", "pkg/mod.py/", "."):
            with self.assertRaises(RepairContractError, msg=unsafe):
                normalize_relative_path(unsafe)
        self.assertTrue(path_matches("pkg", "pkg/mod.py"))
        self.assertTrue(path_matches("pkg", "PKG/mod.py"))
        self.assertFalse(path_matches("pkg", "pkg2/mod.py"))
        self.assertFalse(path_matches("pkg/mod.py", "pkg/mod.py.bak"))

        item = contract()
        self.assertTrue(item.is_allowed_edit_path("pkg/mod.py"))
        self.assertTrue(item.is_allowed_edit_path("lib/helpers.py"))
        self.assertFalse(item.is_allowed_edit_path("pkg/other.py"))
        self.assertFalse(item.is_allowed_edit_path("tests/test_mod.py"))

    def test_tests_and_execution_config_are_always_forbidden(self):
        item = contract(allowed_edit_paths=("tests", "pkg", "conftest.py", "pytest.ini"))
        self.assertTrue(item.is_forbidden_path("tests/test_mod.py"))
        self.assertTrue(item.is_forbidden_path("conftest.py"))
        self.assertTrue(item.is_forbidden_path("pytest.ini"))
        self.assertTrue(item.is_forbidden_path("custom/test_helpers.py"))
        self.assertTrue(item.is_forbidden_path("pkg/mod_test.py"))
        self.assertFalse(item.is_forbidden_path("pkg/mod.py"))
        self.assertTrue(is_test_or_config_path("test_mod.py"))
        self.assertTrue(is_test_or_config_path("pytest.ini"))
        self.assertFalse(is_test_or_config_path("contest.py"))

    def test_allowed_paths_may_be_empty_but_cannot_be_widened_by_tests(self):
        item = contract(allowed_edit_paths=())
        self.assertFalse(item.is_allowed_edit_path("pkg/mod.py"))
        self.assertTrue(item.is_forbidden_path("tests/test_mod.py"))
        self.assertEqual(item.to_dict()["allowed_edit_paths"], [])

    def test_test_selectors_match_files_classes_and_exact_ids_conservatively(self):
        self.assertTrue(selector_matches("pkg.test_mod.TestClass.test_fail",
                                         "pkg.test_mod.TestClass.test_fail"))
        self.assertTrue(selector_matches("pkg/test_mod.py::TestClass::test_fail",
                                         "pkg.test_mod.TestClass.test_fail"))
        self.assertTrue(selector_matches("pkg.test_mod", "pkg.test_mod.TestClass.test_fail"))
        self.assertFalse(selector_matches("pkg.test_mod.TestClass.test_other",
                                          "pkg.test_mod.TestClass.test_fail"))
        self.assertFalse(selector_matches("test_fail", "pkg.test_mod.TestClass.test_fail_extra"))

    def test_discovery_test_root_is_not_part_of_test_identity(self):
        # unittest discovery can prefix the same test with tests/test while a
        # manifest selector names only the module. All spellings must agree.
        report_ids = (
            "tests/test_config.py::ParsePortTests::test_negative_port_is_rejected",
            "tests.test_config.ParsePortTests::test_negative_port_is_rejected",
            "tests.test_config.ParsePortTests.test_negative_port_is_rejected",
            "test_config.ParsePortTests.test_negative_port_is_rejected",
            "minidevagent-run-abc.repo.tests.test_config.ParsePortTests."
            "test_negative_port_is_rejected",
        )
        for report_id in report_ids:
            with self.subTest(report_id=report_id):
                self.assertTrue(selector_matches("test_config", report_id))
                self.assertTrue(selector_matches("tests/test_config.py", report_id))
        self.assertTrue(selector_matches("tests", report_ids[0]))
        self.assertFalse(selector_matches("test_other", report_ids[0]))
        self.assertEqual(canonical_test_tokens(report_ids[0]),
                         canonical_test_tokens(report_ids[-1]))
        item = contract()
        self.assertEqual(item.matching_targets("pkg.test_mod.TestClass.test_fail"),
                         ["pkg.test_mod.TestClass.test_fail"])
        self.assertEqual(item.target_tests_missing_from([]),
                         ["pkg.test_mod.TestClass.test_fail"])
        self.assertEqual(item.target_tests_missing_from(
            ["pkg.test_mod.TestClass.test_fail"]), [])

    def test_baseline_binding_is_trusted_and_cannot_change(self):
        unbound = contract(baseline_revision=None)
        bound = unbound.with_baseline(REV)
        self.assertEqual(bound.baseline_revision, REV)
        self.assertNotEqual(bound.contract_id, unbound.contract_id)
        self.assertIs(bound.with_baseline(REV), bound)
        with self.assertRaises(RepairContractError):
            bound.with_baseline(REV2)
        with self.assertRaises(RepairContractError):
            bound.with_baseline("short")

    def test_mapping_rejects_unknown_or_missing_fields(self):
        original = contract()
        raw = original.to_dict()
        raw.pop("contract_id")
        parsed = RepairContract.from_mapping(raw)
        self.assertEqual(parsed.contract_id, original.contract_id)
        self.assertEqual(parsed.to_dict(), original.to_dict())
        with self.assertRaises(RepairContractError):
            RepairContract.from_mapping({**raw, "contract_id": "f" * 64})
        with self.assertRaises(RepairContractError):
            RepairContract.from_mapping({**raw, "widened": True})
        missing = dict(raw)
        missing.pop("allowed_edit_paths")
        with self.assertRaises(RepairContractError):
            RepairContract.from_mapping(missing)

    def test_task_config_explicit_contract_is_not_inferred_from_model_output(self):
        task = {
            "id": "tr-01",
            "repo": "fixtures/tr-01",
            "repair_contract": {
                "target_tests": ["test_clamp.ClampTests.test_above_range"],
                "regression_tests": ["test_clamp"],
                "allowed_edit_paths": ["clamp.py"],
                "max_attempts": 2,
            },
        }
        item = RepairContract.from_task_config(task)
        self.assertEqual(item.task_id, "tr-01")
        self.assertEqual(item.project_id, "fixtures/tr-01")
        self.assertEqual(item.allowed_edit_paths, ("clamp.py",))
        self.assertEqual(item.max_attempts, 2)
        with self.assertRaises(RepairContractError):
            RepairContract.from_task_config({"id": "x", "unknown": True})

    def test_contract_is_immutable(self):
        item = contract()
        with self.assertRaises(Exception):
            item.task_id = "other"
        with self.assertRaises(Exception):
            item.allowed_edit_paths = ("all",)


if __name__ == "__main__":
    unittest.main()
