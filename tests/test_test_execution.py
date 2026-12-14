"""Round 6: pluggable test execution and container isolation."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src.runtime.engineering_tools import EngineeringTools
from src.runtime.test_execution import (
    ContainerLimits,
    ContainerTestBackend,
    LocalTrustedBackend,
    SandboxUnavailableError,
    _docker_client_environment,
    create_test_backend,
)
from src.runtime.workspace import Workspace


def _docker_image_available() -> bool:
    executable = shutil.which("docker")
    if not executable:
        return False
    try:
        completed = subprocess.run(
            [executable, "image", "inspect", "python:3.12-slim"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
            env=_docker_client_environment())
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


class LocalBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-round6-local-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_calc.py").write_text(
            "from calc import add\n"
            "def test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")

    def engine(self, backend=None) -> EngineeringTools:
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        return EngineeringTools(workspace, test_backend=backend)

    def test_local_trusted_backend_remains_the_default(self):
        engine = self.engine()
        result = engine.run_check("pytest", "tests")["check"]
        self.assertTrue(result["success"])
        self.assertEqual(result["execution_backend"], "local-trusted")
        self.assertFalse(engine.verification()["os_sandbox"])
        self.assertEqual(engine.verification()["test_execution_backend"], "local-trusted")

    def test_local_backend_can_be_explicitly_disabled(self):
        backend = LocalTrustedBackend(
            allow_trusted_local=False,
            runner=lambda *args, **kwargs: self.fail("must not run"))
        with self.assertRaises(Exception) as raised:
            backend.run("pytest", "tests", self.root, 5,
                        junit_path=self.root / "report.xml")
        self.assertIn("disabled", str(raised.exception))

    def test_create_backend_rejects_unknown_name(self):
        with self.assertRaises(ValueError):
            create_test_backend("gvisor")

    def test_pytest_commands_preserve_repository_addopts(self):
        local = LocalTrustedBackend()
        local_command = local.build_command(
            "pytest", "tests", self.root, self.root / "report.xml")
        self.assertNotIn("addopts=", " ".join(local_command))
        container = ContainerTestBackend(
            image="python:3.12-slim", docker_executable="docker")
        container_command = container.build_command(
            "pytest", "tests", self.root, self.root / "report.xml",
            name="mda-scope-check")
        self.assertNotIn("addopts=", " ".join(container_command))

    def test_pytest_tests_run_counts_passed_and_failed(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-count-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "tests").mkdir()
        (root / "tests/test_mixed.py").write_text(
            "def test_pass():\n    assert True\n\n"
            "def test_fail():\n    assert False\n", encoding="utf-8")
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        check = EngineeringTools(workspace).run_check(
            "pytest", "tests", timeout_seconds=30)["check"]
        self.assertFalse(check["success"])
        self.assertEqual(check["tests_run"], 2)
        self.assertEqual(check["test_report"]["tests_run"], 2)
        self.assertEqual(check["test_report"]["passed"], 1)
        self.assertEqual(check["test_report"]["failed"], 1)
        self.assertEqual(check["test_report"]["tests_collected"], 2)

    def test_pytest_repository_addopts_marker_scope_is_honored(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-addopts-scope-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "tests").mkdir()
        (root / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\n"
            "addopts = \"-m 'not stress'\"\n"
            "markers = [\"stress: stress-only tests\"]\n",
            encoding="utf-8")
        (root / "tests/test_scope.py").write_text(
            "import pytest\n\n"
            "def test_normal():\n"
            "    assert True\n\n"
            "@pytest.mark.stress\n"
            "def test_stress():\n"
            "    raise AssertionError('stress test must be deselected')\n",
            encoding="utf-8")
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        check = EngineeringTools(workspace).run_check(
            "pytest", "tests", timeout_seconds=30)["check"]
        self.assertTrue(check["success"], check.get("output"))
        self.assertEqual(check["test_report"]["status"], "passed")
        self.assertEqual(check["tests_run"], 1)
        test_ids = [item.get("test_id") for item in check["test_report"]["tests"]]
        self.assertFalse(any("test_stress" in (item or "") for item in test_ids),
                         test_ids)

    def test_create_backend_accepts_harness_arguments_for_container(self):
        # HarnessRuntime always passes python_executable; the container
        # backend must accept the shared arguments instead of crashing at
        # startup when AGENT_TEST_BACKEND=container.
        backend = create_test_backend(
            "container", python_executable="/host/python", allow_commands=True,
            docker_executable="docker", image="python:3.12-slim",
            cpus=2.0, memory="1g", pids_limit=64)
        self.assertIsInstance(backend, ContainerTestBackend)
        self.assertEqual(backend.image, "python:3.12-slim")
        self.assertEqual(backend.limits.cpus, 2.0)

    def test_backend_configuration_error_is_a_tool_result(self):
        # A bad run_check target must be an observation the model can react
        # to, not an exception that aborts the whole autonomous run.
        (self.root / "README.txt").write_text("not a test module", encoding="utf-8")
        result = self.engine().execute(
            "run_check", {"kind": "unittest", "target": "README.txt"})
        self.assertFalse(result["ok"])
        self.assertIn("unittest target", result["error"])


class ContainerCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-round6-container-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        self.report_dir = Path(temporary.name) / "reports"
        self.report_dir.mkdir()
        self.junit = self.report_dir / "report.xml"
        self.backend = ContainerTestBackend(
            image="python:3.12-slim", docker_executable="docker",
            limits=ContainerLimits(cpus=0.5, memory="256m", pids_limit=32),
            image_check=lambda: None)

    def test_command_applies_isolation_and_limits(self):
        command = self.backend.build_command(
            "pytest", "tests", self.root, self.junit, name="mda-test-round6")
        joined = " ".join(command)
        for required in (
                "--network none", "--cap-drop ALL", "--security-opt no-new-privileges",
                "--read-only", "--user 65534:65534", "--pids-limit 32",
                "--cpus 0.5", "--memory 256m", "--memory-swap 256m",
                "--ulimit nofile=256:256", "--tmpfs /tmp:rw,noexec,nosuid,size=64m",
                f"-v {self.root.resolve()}:/workspace:ro",
                f"-v {self.report_dir.resolve()}:/reports:rw",
                "-w /workspace", "--junitxml=/reports/report.xml",
                "-- /workspace/tests"):
            self.assertIn(required, joined)
        self.assertNotIn("--privileged", joined)
        self.assertNotIn("docker.sock", joined)
        self.assertNotIn("OPENAI_API_KEY", joined)
        self.assertNotIn("DEEPSEEK_API_KEY", joined)
        self.assertNotIn("--env-file", joined)

    def test_unittest_command_uses_the_same_container_limits(self):
        command = self.backend.build_command(
            "unittest", "tests", self.root, None, name="mda-test-round6")
        joined = " ".join(command)
        self.assertIn("-m unittest discover", joined)
        self.assertIn("-s /workspace/tests", joined)
        self.assertIn("--network none", joined)

    def test_docker_client_environment_does_not_forward_credentials(self):
        secrets = {"OPENAI_API_KEY": "secret", "DEEPSEEK_API_KEY": "secret",
                   "AWS_SECRET_ACCESS_KEY": "secret", "HTTPS_PROXY": "secret"}
        with patch.dict(os.environ, secrets, clear=False):
            environment = _docker_client_environment()
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("DEEPSEEK_API_KEY", environment)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", environment)
        self.assertNotIn("HTTPS_PROXY", environment)


class ContainerFailClosedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-round6-closed-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    def test_missing_docker_refuses_instead_of_running_locally(self):
        backend = ContainerTestBackend(image="python:3.12-slim")
        with patch("src.runtime.test_execution.shutil.which", return_value=None), \
                patch("src.runtime.engineering_tools.run_bounded_command") as local_runner:
            with self.assertRaises(SandboxUnavailableError):
                backend.run("pytest", "tests", self.root, 10,
                            junit_path=self.root / "report.xml")
            local_runner.assert_not_called()

    def test_missing_image_refuses_execution(self):
        def unavailable():
            raise SandboxUnavailableError("image missing")

        backend = ContainerTestBackend(
            image="python:3.12-slim", docker_executable="docker",
            image_check=unavailable,
            runner=lambda *args, **kwargs: self.fail("must not run"))
        with self.assertRaises(SandboxUnavailableError):
            backend.run("pytest", "tests", self.root, 10,
                        junit_path=self.root / "report.xml")

    def test_container_creation_error_is_not_a_test_failure(self):
        backend = ContainerTestBackend(
            image="python:3.12-slim", docker_executable="docker",
            image_check=lambda: None,
            runner=lambda command, root, timeout: {
                "returncode": 125, "timed_out": False, "output": "cannot create container",
                "output_truncated": False, "output_bytes": 25})
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace, test_backend=backend)
        check = engine.run_check("pytest", "tests")["check"]
        self.assertFalse(check["success"])
        self.assertIn("not a test failure", check["note"])
        self.assertEqual(check["execution_backend"], "container")
        self.assertTrue(engine.verification()["os_sandbox"])

    def test_timeout_and_resource_metadata_are_preserved(self):
        backend = ContainerTestBackend(
            image="python:3.12-slim", docker_executable="docker",
            image_check=lambda: None,
            runner=lambda command, root, timeout: {
                "returncode": -9, "timed_out": True, "output": "timed out",
                "output_truncated": False, "output_bytes": 9})
        with patch.object(ContainerTestBackend, "_remove_container") as cleanup:
            result = backend.run("pytest", "tests", self.root, 3,
                                 junit_path=self.root / "report.xml")
            cleanup.assert_called_once()
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["sandbox"]["network"], "none")
        self.assertEqual(result["sandbox"]["user"], "65534:65534")
        self.assertEqual(result["sandbox"]["pids_limit"], 128)

    def test_container_backend_without_docker_does_not_fall_back_in_engine(self):
        backend = ContainerTestBackend(image="python:3.12-slim")
        workspace = Workspace(str(self.root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace, test_backend=backend)
        with patch("src.runtime.test_execution.shutil.which", return_value=None), \
                patch("src.runtime.engineering_tools.run_bounded_command") as local_runner:
            with self.assertRaises(SandboxUnavailableError):
                engine.run_check("pytest", "tests")
            local_runner.assert_not_called()
        self.assertEqual(engine.checks, [])


@unittest.skipUnless(_docker_image_available(), "Docker daemon and python:3.12-slim image unavailable")
class ContainerIntegrationTests(unittest.TestCase):
    def test_real_container_runs_tests_with_structured_report(self):
        temporary = tempfile.TemporaryDirectory(prefix="mda-round6-integration-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "project"
        root.mkdir()
        (root / "tests").mkdir()
        # python:3.12-slim contains unittest but not pytest. Use unittest so
        # this integration test verifies the real container path without
        # requiring a custom image. The pytest container path is covered by
        # the real-world validation with a pytest-enabled image.
        (root / "tests/test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n"
            "class TestAdd(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n", encoding="utf-8")
        (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        workspace = Workspace(str(root))
        self.addCleanup(workspace.close)
        engine = EngineeringTools(workspace, test_backend=ContainerTestBackend(
            image="python:3.12-slim", image_check=lambda: None))
        check = engine.run_check("unittest", "tests", timeout_seconds=60)["check"]
        self.assertTrue(check["success"], check.get("output"))
        self.assertEqual(check["test_report"]["status"], "passed")
        self.assertEqual(check["execution_backend"], "container")
