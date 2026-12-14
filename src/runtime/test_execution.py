"""Pluggable test-execution backends for the engineering runtime.

``local-trusted`` preserves the historical behaviour: pytest/unittest run as
child processes of the agent with the permissions of this process.  It is only
for repositories the operator explicitly trusts.

``container`` executes the same commands in a locked-down Docker container.
The backend deliberately has no fallback to the local process: if Docker or the
configured image is unavailable, execution fails closed.

The container flags are a containment layer, not a complete security boundary.
The host kernel, Docker daemon and the image remain trusted components.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import uuid
from typing import Any, Callable


class TestExecutionError(RuntimeError):
    """A test command could not be executed for a non-test reason."""


class SandboxUnavailableError(TestExecutionError):
    """The requested isolation backend is not available; do not fall back."""


@dataclass(frozen=True)
class ContainerLimits:
    """Resource and identity limits applied to every container run."""

    cpus: float = 1.0
    memory: str = "512m"
    pids_limit: int = 128
    user: str = "65534:65534"
    tmpfs_size: str = "64m"

    def __post_init__(self) -> None:
        if self.cpus <= 0:
            raise ValueError("container cpus must be positive")
        if not isinstance(self.memory, str) or not self.memory.strip():
            raise ValueError("container memory must be a nonempty string")
        if isinstance(self.pids_limit, bool) or not isinstance(self.pids_limit, int) \
                or self.pids_limit < 1:
            raise ValueError("container pids_limit must be a positive integer")
        if not isinstance(self.user, str) or not self.user.strip() or self.user == "0" \
                or self.user.startswith("0:"):
            raise ValueError("container user must be explicitly non-root")
        if not isinstance(self.tmpfs_size, str) or not self.tmpfs_size.strip():
            raise ValueError("container tmpfs_size must be a nonempty string")


def _docker_client_environment() -> dict[str, str]:
    """Host environment for the Docker CLI only.

    The container receives only explicit ``-e`` values.  This allowlist includes
    the variables the CLI needs to locate its socket/config on Windows and POSIX
    without forwarding LLM/API credentials, proxy credentials or a DOCKER_AUTH
    blob.
    """
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
        "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT",
    }
    return {key: value for key, value in os.environ.items()
            if key.upper() in allowed}


class LocalTrustedBackend:
    """Run repository tests as local child processes for trusted projects."""

    name = "local-trusted"
    os_sandbox = False

    def __init__(self, python_executable: str | None = None, *,
                 allow_trusted_local: bool = True,
                 runner: Callable[..., dict[str, Any]] | None = None) -> None:
        self.python_executable = str(Path(python_executable or sys.executable).absolute())
        self.allow_trusted_local = allow_trusted_local
        self._runner = runner

    def describe(self) -> dict[str, Any]:
        return {"backend": self.name, "os_sandbox": False,
                "network": "host", "read_only": False,
                "note": "Repository code runs with the agent process permissions."}

    def build_command(self, kind: str, target: str, root: Path,
                      junit_path: Path | None) -> list[str]:
        path = root / target
        if kind == "pytest":
            if junit_path is None:
                raise TestExecutionError("pytest backend requires a JUnit report path")
            # Keep the repository's configured pytest scope (addopts, markers).
            # Plugin auto-loading is disabled in the environment and
            # validate_test_imports still protects the runner identity.
            return [self.python_executable, "-B", "-m", "pytest", "-q", "--tb=short",
                    "--color=no", "-p", "no:cacheprovider",
                    f"--junitxml={junit_path}", "--", str(path)]
        if kind == "unittest":
            directory = path if path.is_dir() else path.parent
            pattern = "test*.py" if path.is_dir() else path.name
            if not path.is_dir() and path.suffix != ".py":
                raise TestExecutionError("unittest target must be a Python test file or directory")
            return [self.python_executable, "-B", "-m", "unittest", "discover",
                    "-s", str(directory), "-p", pattern, "-v"]
        raise TestExecutionError(f"Unsupported test kind: {kind}")

    def run(self, kind: str, target: str, root: Path, timeout: float,
            junit_path: Path | None = None) -> dict[str, Any]:
        if not self.allow_trusted_local:
            raise TestExecutionError(
                "local-trusted test execution is disabled; use the container backend")
        if not Path(self.python_executable).is_file():
            raise TestExecutionError("Configured Python executable does not exist")
        command = self.build_command(kind, target, root, junit_path)
        if self._runner is None:
            from .engineering_tools import run_bounded_command
            result = run_bounded_command(command, root, timeout)
        else:
            result = self._runner(command, root, timeout)
        return {**result, "command": command, "backend": self.name,
                "sandbox": self.describe(), "sandbox_error": None}


class ContainerTestBackend:
    """Execute tests inside a locked-down Docker container.

    Fail-closed: a missing Docker CLI, an unreachable daemon or a missing image
    raises ``SandboxUnavailableError``.  It never executes the test locally.
    """

    name = "container"
    os_sandbox = True

    def __init__(self, image: str = "python:3.12-slim", *,
                 docker_executable: str | None = None,
                 limits: ContainerLimits | None = None,
                 runner: Callable[..., dict[str, Any]] | None = None,
                 image_check: Callable[[], None] | None = None) -> None:
        if not isinstance(image, str) or not image.strip():
            raise ValueError("container test image must be a nonempty string")
        self.image = image.strip()
        self.docker_executable = docker_executable
        self.limits = limits or ContainerLimits()
        self._runner = runner
        self._image_check = image_check

    @property
    def _resolved_docker(self) -> str:
        executable = self.docker_executable or shutil.which("docker")
        if not executable:
            raise SandboxUnavailableError(
                "Container test backend requires Docker, but no docker executable "
                "was found. Refusing local execution.")
        return executable

    def describe(self) -> dict[str, Any]:
        return {"backend": self.name, "os_sandbox": True,
                "network": "none", "read_only": True,
                "cap_drop": ["ALL"], "no_new_privileges": True,
                "user": self.limits.user, "pids_limit": self.limits.pids_limit,
                "cpus": self.limits.cpus, "memory": self.limits.memory,
                "mounts": [{"target": "/workspace", "mode": "ro"},
                           {"target": "/reports", "mode": "rw"}],
                "note": "Host kernel, Docker daemon and image remain trusted."}

    def ensure_ready(self) -> None:
        """Verify Docker and the image before executing anything."""
        executable = self._resolved_docker
        if self._image_check is not None:
            self._image_check()
            return
        try:
            completed = subprocess.run(
                [executable, "image", "inspect", self.image],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=20, check=False,
                env=_docker_client_environment(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SandboxUnavailableError(
                f"Docker daemon/image inspection failed: {type(exc).__name__}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace")[-500:].strip()
            raise SandboxUnavailableError(
                f"Docker image {self.image!r} is unavailable: {detail or 'not found'}")

    def build_command(self, kind: str, target: str, root: Path,
                      junit_path: Path | None, *, name: str) -> list[str]:
        root = Path(root).resolve()
        relative = PurePosixPath(target.replace("\\", "/")).as_posix()
        container_target = "/workspace" if relative in {".", ""} else f"/workspace/{relative}"
        command = [
            self._resolved_docker, "run", "--rm", "--name", name,
            "--network", "none",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
            "--pids-limit", str(self.limits.pids_limit),
            "--cpus", str(self.limits.cpus),
            "--memory", self.limits.memory,
            "--memory-swap", self.limits.memory,
            "--read-only",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={self.limits.tmpfs_size}",
            "--ulimit", "nofile=256:256",
            "--user", self.limits.user,
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONIOENCODING=utf-8",
            "-e", "PYTHONUTF8=1",
            "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "-e", "PYTHONPATH=/workspace:/workspace/src",
            "-e", "NO_COLOR=1",
            "-e", "TERM=dumb",
            "-v", f"{root}:/workspace:ro",
            "-w", "/workspace",
        ]
        if junit_path is not None:
            report_dir = Path(junit_path).resolve().parent
            command.extend(["-v", f"{report_dir}:/reports:rw"])
        if kind == "pytest":
            if junit_path is None:
                raise TestExecutionError("pytest backend requires a JUnit report path")
            # Preserve the repository's configured pytest scope. The
            # container is the isolation boundary; plugin auto-loading is
            # disabled in the container environment.
            command.extend([self.image, "python", "-B", "-m", "pytest", "-q",
                            "--tb=short", "--color=no", "-p", "no:cacheprovider",
                            "--junitxml=/reports/report.xml",
                            "--", container_target])
        elif kind == "unittest":
            host_path = root / target
            directory = container_target if host_path.is_dir() else \
                str(PurePosixPath(container_target).parent)
            pattern = "test*.py" if host_path.is_dir() else PurePosixPath(container_target).name
            command.extend([self.image, "python", "-B", "-m", "unittest", "discover",
                            "-s", directory, "-p", pattern, "-v"])
        else:
            raise TestExecutionError(f"Unsupported test kind: {kind}")
        return command

    def run(self, kind: str, target: str, root: Path, timeout: float,
            junit_path: Path | None = None) -> dict[str, Any]:
        self.ensure_ready()
        name = f"mda-test-{uuid.uuid4().hex[:12]}"
        command = self.build_command(kind, target, root, junit_path, name=name)
        if self._runner is None:
            from .engineering_tools import run_bounded_command
            result = run_bounded_command(command, root, timeout,
                                         env=_docker_client_environment())
        else:
            result = self._runner(command, root, timeout)
        if result.get("timed_out"):
            self._remove_container(name)
        sandbox_error = None
        if result.get("returncode") == 125:
            sandbox_error = ("Docker could not create or start the isolation "
                             "container; this is not a test failure")
        return {**result, "command": command, "backend": self.name,
                "sandbox": self.describe(), "sandbox_error": sandbox_error}

    def _remove_container(self, name: str) -> None:
        try:
            executable = self._resolved_docker
            subprocess.run([executable, "rm", "-f", name],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, check=False,
                           env=_docker_client_environment(),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                           if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError, SandboxUnavailableError):
            pass


def create_test_backend(name: str = "local-trusted", **kwargs: Any):
    """Build a configured backend by name; unknown names fail closed."""
    if name == "local-trusted":
        for key in ("docker_executable", "image", "cpus", "memory", "pids_limit"):
            kwargs.pop(key, None)
        return LocalTrustedBackend(allow_trusted_local=kwargs.pop("allow_commands", True),
                                   **kwargs)
    if name == "container":
        kwargs.pop("allow_commands", None)
        # The host interpreter is irrelevant: the container runs its own
        # ``python``.  Accept the shared harness arguments but do not forward
        # ``python_executable`` to ContainerTestBackend.
        kwargs.pop("python_executable", None)
        limits = ContainerLimits(
            cpus=kwargs.pop("cpus", 1.0),
            memory=kwargs.pop("memory", "512m"),
            pids_limit=kwargs.pop("pids_limit", 128))
        return ContainerTestBackend(limits=limits, **kwargs)
    raise ValueError("AGENT_TEST_BACKEND must be local-trusted or container")
