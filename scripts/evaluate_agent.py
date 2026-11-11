"""Run independent, held-out acceptance checks on disposable repository copies.

Validation is the default; execution must be explicitly enabled with --execute.
Only the Python standard library is imported until a model run is requested.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import uuid
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
IGNORED_NAMES = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".minidevagent", "build", "dist",
}
TASK_TYPES = {"feature", "fix", "refactor", "maintenance", "understand"}
APPLICABLE_STATUSES = {"completed", "needs_review"}
OUTPUT_LIMIT = 16000

# Kept outside the candidate, written only after generation has ended. A real
# TestCase raising AttributeError/TypeError is a behavioral failure; unittest's
# synthetic _FailedTest represents discovery/import failure and is not one.
UNITTEST_REPORT_RUNNER = '''import json
from pathlib import Path
import sys
import unittest

loader = unittest.TestLoader()
suite = loader.discover(start_dir=sys.argv[1], pattern="test*.py")
result = unittest.TextTestRunner(verbosity=2).run(suite)
load_errors = max(len(loader.errors), sum(
    isinstance(test, unittest.loader._FailedTest) for test, error in result.errors
))
Path(sys.argv[2]).write_text(json.dumps({
    "tests": result.testsRun,
    "skipped": len(result.skipped),
    "load_errors": load_errors,
    "failures": len(result.failures),
    "errors": len(result.errors),
}), encoding="utf-8")
raise SystemExit(not result.wasSuccessful())
'''


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _relative_target(value: Any) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("acceptance.target must be a nonempty relative directory")
    # Reject both Windows and POSIX traversal, irrespective of runner platform.
    normalized = value.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or ":" in normalized or any(p in {"", ".", ".."} for p in parts):
        raise ValueError("acceptance.target must stay inside the repository")
    if any(p in IGNORED_NAMES or p.startswith(".env") for p in parts):
        raise ValueError("acceptance.target uses a reserved directory")
    return Path(*parts)


def load_manifest(path: Path) -> list[dict[str, Any]]:
    """Validate paths and schema without importing the agent or executing code."""
    path = path.resolve()
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError("manifest must be an object with version: 1")
    tasks = raw.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("manifest.tasks must be a nonempty list")
    result, seen = [], set()
    for entry in tasks:
        if not isinstance(entry, dict):
            raise ValueError("every task must be an object")
        task = dict(entry)
        task_id = task.get("id")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", task_id):
            raise ValueError("task.id must be a short, unique filesystem-safe identifier")
        if task_id in seen:
            raise ValueError(f"duplicate task id: {task_id}")
        seen.add(task_id)
        if task.get("task_type") not in TASK_TYPES:
            raise ValueError(f"{task_id}: unsupported task_type")
        if not isinstance(task.get("question"), str) or not task["question"].strip():
            raise ValueError(f"{task_id}: question is required")
        if not isinstance(task.get("repo"), str) or not task["repo"].strip():
            raise ValueError(f"{task_id}: repo is required")
        repo_input = path.parent / task["repo"]
        if _linked(repo_input):
            raise ValueError(f"{task_id}: linked repository roots are not supported")
        repo = repo_input.resolve()
        if not repo.is_dir():
            raise ValueError(f"{task_id}: repository directory does not exist: {repo}")
        task["repo"] = str(repo)
        acceptance = task.get("acceptance")
        if acceptance is None and task["task_type"] != "understand":
            raise ValueError(f"{task_id}: edit tasks require held-out acceptance tests")
        if acceptance is not None:
            if not isinstance(acceptance, dict) or acceptance.get("runner") not in {"unittest", "pytest"}:
                raise ValueError(f"{task_id}: acceptance.runner must be unittest or pytest")
            if not isinstance(acceptance.get("source"), str) or not acceptance["source"].strip():
                raise ValueError(f"{task_id}: acceptance.source is required")
            source_input = path.parent / acceptance["source"]
            source = source_input.resolve()
            if _linked(source_input) or not source.is_dir():
                raise ValueError(f"{task_id}: acceptance.source must be an existing, unlinked directory")
            if _inside(source, repo) or _inside(repo, source):
                raise ValueError(f"{task_id}: held-out tests must be outside the source repository")
            if not any(p.is_file() and p.name.startswith("test") and p.suffix == ".py" and not _linked(p)
                       for p in source.rglob("*.py")):
                raise ValueError(f"{task_id}: no test*.py files in acceptance.source")
            target = _relative_target(acceptance.get("target", "evaluation_tests"))
            if (repo / target).exists():
                raise ValueError(f"{task_id}: acceptance.target must not overwrite repository files")
            task["acceptance"] = {**acceptance, "source": str(source), "target": target.as_posix()}
        result.append(task)
    return result


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    return {
        name for name in names
        if name in IGNORED_NAMES or name.startswith(".env")
        or _linked(Path(directory) / name)
    }


def copy_repository(source: Path, destination: Path) -> None:
    """Never copy credentials, VCS metadata, environments, or linked entries."""
    source, destination = source.resolve(), destination.resolve()
    if _inside(destination, source):
        raise ValueError("evaluation workspace must be outside the source repository")
    shutil.copytree(source, destination, ignore=_copy_ignore)


def _file_hashes(root: Path) -> dict[str, str]:
    files = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        parent = Path(directory)
        dirs[:] = [d for d in dirs if d not in _copy_ignore(directory, dirs)]
        for name in names:
            path = parent / name
            if name in _copy_ignore(directory, [name]) or not path.is_file():
                continue
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
            files[path.relative_to(root).as_posix()] = digest.hexdigest()
    return files


def changed_files(before: dict[str, str], after: dict[str, str]) -> list[dict[str, str]]:
    return [
        {"path": name, "change": "added" if name not in before else "deleted" if name not in after else "modified"}
        for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)
    ]


def agent_source_fingerprint(root: Path) -> dict[str, Any]:
    """Identify the actual Python agent sources, including uncommitted changes.

    Only read src/**/*.py, excluding linked and ignored entries. Relative names
    plus exact-byte digests make the result independent of the checkout path.
    """
    source = root / "src"
    if not source.is_dir() or _linked(source):
        raise ValueError("Agent source directory must be a regular src directory")
    files = {}
    for directory, dirs, names in os.walk(source, followlinks=False):
        dirs[:] = [name for name in dirs if name not in _copy_ignore(directory, dirs)]
        for name in names:
            if not name.endswith(".py") or name in _copy_ignore(directory, [name]):
                continue
            path = Path(directory) / name
            if path.is_file():
                files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not files:
        raise ValueError("No Python agent sources were found")
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"agent_source_sha256": digest, "agent_source_file_count": len(files),
            "agent_source_scope": "src/**/*.py (exact bytes and relative paths; excludes linked/ignored entries)"}


def _diff(before: Path, after: Path, changes: list[dict[str, str]]) -> str:
    output = ""
    for change in changes:
        name = change["path"]
        contents = []
        for root in (before, after):
            path = root / name
            if not path.exists():
                contents.append([])
            elif _linked(path) or not _inside(path.resolve(), root.resolve()) or path.stat().st_size > 1024 * 1024:
                contents.append(["[binary, linked, or large file; see hashes]\n"])
            else:
                contents.append(path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True))
        output += "".join(difflib.unified_diff(*contents, fromfile=f"a/{name}", tofile=f"b/{name}"))
        if len(output) > OUTPUT_LIMIT:
            return output[:OUTPUT_LIMIT] + "\n[diff truncated]"
    return output


def _test_counts(runner: str, output: str, junit_path: Path | None = None) -> tuple[int, int]:
    if runner == "pytest":
        if junit_path is None or not junit_path.is_file():
            return 0, 0
        try:
            root = ET.parse(junit_path).getroot()
            cases = list(root.iter("testcase"))
            return len(cases), sum(case.find("skipped") is not None for case in cases)
        except ET.ParseError:
            return 0, 0
    counts = re.findall(r"\bRan (\d+) tests?\b", output)
    skipped = re.findall(r"\bskipped=(\d+)", output)
    return (int(counts[-1]) if counts else 0, int(skipped[-1]) if skipped else 0)


def _acceptance_report(runner: str, path: Path, returncode: int | None) -> dict[str, Any]:
    """Read independent runner evidence; missing/invalid reports fail closed."""
    invalid = {"report_valid": False, "tests": 0, "skipped": 0, "load_errors": 0,
               "executed_tests": 0}
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        return invalid
    try:
        if runner == "unittest":
            report = json.loads(path.read_text(encoding="utf-8"))
            values = [report.get(key) for key in ("tests", "skipped", "load_errors")]
            if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in values):
                return invalid
            collected, skipped, load_errors = values
        else:
            root = ET.parse(path).getroot()
            if root.tag not in {"testsuite", "testsuites"}:
                return invalid
            cases = list(root.iter("testcase"))
            collected = len(cases)
            skipped = sum(case.find("skipped") is not None for case in cases)
            load_errors = sum(
                any("collection" in error.get("message", "").casefold()
                    for error in case.findall("error")) for case in cases
            )
            # Interrupted collection, internal/usage errors cannot establish a
            # behavioral baseline, even if a partial JUnit report has test cases.
            if returncode in {2, 3, 4}:
                load_errors = max(1, load_errors)
        if skipped > collected:
            return invalid
        return {"report_valid": True, "tests": collected, "skipped": skipped,
                "load_errors": load_errors, "executed_tests": max(0, collected - skipped - load_errors)}
    except (OSError, ValueError, AttributeError, ET.ParseError):
        return invalid


def run_acceptance(repo: Path, acceptance: dict[str, Any], python: str, timeout: float) -> dict[str, Any]:
    """Inject tests after generation and require actual, non-skipped tests."""
    target = repo / _relative_target(acceptance["target"])
    if target.exists() or not _inside(target.resolve(), repo.resolve()):
        raise ValueError("agent created or redirected the reserved acceptance target")
    # copytree ignores any linked file/directory in the independent tests as well.
    copy_repository(Path(acceptance["source"]), target)
    runner = acceptance["runner"]
    with tempfile.TemporaryDirectory(prefix="minidevagent-test-report-") as report_dir:
        report_path = Path(report_dir) / ("results.json" if runner == "unittest" else "results.xml")
        if runner == "unittest":
            launcher = Path(report_dir) / "run_unittest.py"
            launcher.write_text(UNITTEST_REPORT_RUNNER, encoding="utf-8")
            command = [python, "-B", str(launcher), str(target), str(report_path)]
        else:
            command = [python, "-m", "pytest", acceptance["target"], "-q", "-o", "addopts=", "-p", "no:cacheprovider", f"--junitxml={report_path}"]
        started = time.monotonic()
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        # Shared bounded output capture and best-effort process-tree cleanup.
        # Imported only when execution was explicitly requested.
        from src.runtime.engineering_tools import run_bounded_command, validate_test_imports
        validate_test_imports(repo, target)
        completed = run_bounded_command(command, repo, timeout)
        returncode = completed["returncode"]
        timed_out = completed["timed_out"]
        output = completed["output"]
        report = _acceptance_report(runner, report_path, returncode)
        return {
            "passed": not timed_out and returncode == 0 and report["report_valid"]
                      and report["load_errors"] == 0 and report["executed_tests"] > 0,
            "returncode": returncode, "timed_out": timed_out,
            **report,
            "command": command, "output": output, "output_truncated": completed["output_truncated"],
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def _new_runtime() -> Any:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from src.runtime.harness import HarnessRuntime
    return HarnessRuntime()


def run_task(task: dict[str, Any], *, engine: str = "multiagent", python: str = sys.executable,
             timeout: float = 120, runtime_factory: Callable[[], Any] = _new_runtime) -> dict[str, Any]:
    started = time.monotonic()
    result: dict[str, Any] = {
        "id": task["id"], "task_type": task["task_type"], "question": task["question"],
        "repo": task["repo"], "provenance": {key: task[key] for key in (
            "repo_url", "revision", "license", "task_origin", "construction", "archive_sha256") if key in task},
        "started_at": datetime.now(timezone.utc).isoformat(),
        "engine": engine, "agent_status": "not_started", "independent_passed": None,
        "outcome": "error", "modified_files": [], "scoring_requested": bool(task.get("acceptance")),
    }
    runtime = None
    session_id = f"eval-{task['id']}-{uuid.uuid4().hex[:12]}"
    try:
        with tempfile.TemporaryDirectory(prefix="minidevagent-eval-") as directory:
            workspace = Path(directory).resolve()
            source = Path(task["repo"]).resolve()
            if _inside(workspace, source):
                raise ValueError("temporary directory must be outside evaluated repository")
            candidate, baseline = workspace / "candidate", workspace / "baseline"
            copy_repository(source, candidate)
            copy_repository(source, baseline)
            before = _file_hashes(candidate)
            result["source_fingerprint"] = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
            runtime = runtime_factory()
            settings = getattr(runtime, "settings", None)
            if settings is not None:
                # --python must select the same dependency environment for the
                # agent's checks and independent acceptance, not acceptance alone.
                settings.agent_python = python
                result["configuration"] = {name: getattr(settings, name, None) for name in (
                    "model_name", "agent_max_steps", "agent_worker_max_steps", "agent_max_seconds",
                    "agent_max_context_chars", "agent_allow_commands", "agent_python",
                    "llm_enable_thinking", "llm_max_output_tokens")}
            runtime.create_session(str(candidate), session_id)
            agent_started = time.monotonic()
            response = runtime.ask(session_id, task["question"], engine=engine)
            result["agent_elapsed_seconds"] = round(time.monotonic() - agent_started, 3)
            result["agent_status"] = response.get("status", "unknown")
            result["run_id"] = response.get("run_id")
            result["answer"] = str(response.get("answer", ""))[:OUTPUT_LIMIT]
            trace = response.get("agent_trace", [])
            result["trace"] = trace
            result["agent_metrics"] = response.get("metrics", {})
            result["agents"] = response.get("agents", [])
            result["handoffs"] = response.get("handoffs", [])
            result["skills_used"] = response.get("skills_used", [])
            result["verification_failures"] = sum(
                check.get("success") is False for check in response.get("verification", {}).get("checks", [])
            )
            result["trace_entries"] = len(trace) if isinstance(trace, list) else 0
            pending = response.get("pending_patch")
            if pending and result["agent_status"] in APPLICABLE_STATUSES:
                patch_id = pending.get("patch_id", pending.get("id"))
                if not patch_id:
                    raise ValueError("pending patch is missing its review identifier")
                applied = runtime.apply_pending_patch(session_id, patch_id=patch_id)
                result["patch_applied"] = bool(applied.get("applied"))
                if not result["patch_applied"]:
                    raise RuntimeError("candidate patch was not applied")
            changes = changed_files(before, _file_hashes(candidate))
            result["modified_files"] = changes
            result["diff"] = _diff(baseline, candidate, changes)
            result["outcome"] = result["agent_status"]
            acceptance = task.get("acceptance")
            if acceptance:
                # No further model/tool calls after held-out tests enter either copy.
                baseline_check = run_acceptance(baseline, acceptance, python, timeout)
                candidate_check = run_acceptance(candidate, acceptance, python, timeout)
                result["baseline_acceptance"] = baseline_check
                result["candidate_acceptance"] = candidate_check
                independent = candidate_check["passed"]
                # All baselines must load and execute actual test cases. Missing
                # feature APIs may fail *inside* a test; discovery errors are not
                # equivalent evidence. A refactor may fail structural assertions.
                valid_task = (baseline_check["report_valid"] and not baseline_check["timed_out"]
                              and baseline_check["load_errors"] == 0 and baseline_check["executed_tests"] > 0
                              and (task["task_type"] not in {"fix", "feature"} or not baseline_check["passed"]))
                result["valid_scored_task"] = valid_task
                result["independent_passed"] = independent
                result["required_changes_present"] = bool(changes) or task["task_type"] == "understand"
                result["outcome"] = (
                    "invalid_baseline" if not valid_task else
                    "passed" if independent and result["agent_status"] in APPLICABLE_STATUSES
                    and result["required_changes_present"] else "failed"
                )
            elif task["task_type"] == "understand":
                result["outcome"] = "manual_review"
    except Exception as exc:
        result["outcome"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        # Runtime retains candidate snapshots for review in interactive use.
        close = getattr(runtime, "close_session", None)
        if callable(close):
            try:
                close(session_id)
            except Exception as exc:
                result["cleanup_error"] = f"{type(exc).__name__}: {exc}"
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    # Model failures, runtime errors, and test errors remain in the denominator.
    # Only explicitly invalid baseline tasks and manual review are excluded.
    scored = [item for item in results if item.get("scoring_requested")
              and item.get("valid_scored_task") is not False]
    passed = sum(item.get("outcome") == "passed" for item in scored)
    usage = [item.get("agent_metrics", {}).get("token_usage") for item in results]
    reported = [item for item in usage if isinstance(item, dict)]
    return {
        "total_tasks": len(results), "scored_tasks": len(scored), "passed_tasks": passed,
        "success_rate": passed / len(scored) if scored else None,
        "invalid_baselines": sum(item.get("outcome") == "invalid_baseline" for item in results),
        "errors": sum(item.get("outcome") == "error" for item in results),
        "manual_review": sum(item.get("outcome") == "manual_review" for item in results),
        "elapsed_seconds": round(sum(item.get("elapsed_seconds", 0) for item in results), 3),
        "model_calls": sum(item.get("agent_metrics", {}).get("model_calls", 0) for item in results),
        "tool_calls": sum(item.get("agent_metrics", {}).get("tool_calls", 0) for item in results),
        "reported_token_usage": {key: sum(item.get(key, 0) for item in reported) for key in (
            "prompt_tokens", "completion_tokens", "total_tokens")} if reported else None,
        "token_usage_complete": bool(results) and all(item.get("agent_metrics", {}).get("usage_complete") is True for item in results),
        "cost": None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="allow model calls and execute trusted repository tests")
    mode.add_argument("--validate-only", action="store_true", help="validate only (the default)")
    parser.add_argument("--engine", choices=("multiagent", "autonomous", "legacy", "auto"), default="multiagent")
    parser.add_argument("--python", default=sys.executable, help="interpreter with the repository's dependencies already installed")
    parser.add_argument("--timeout", type=float, default=120, help="timeout per acceptance process in seconds")
    parser.add_argument("--task", action="append", default=[], help="select a task ID; repeat to select multiple tasks")
    parser.add_argument("--output", type=Path, default=None, help="default: timestamped report under eval-results")
    args = parser.parse_args(argv)
    try:
        if args.timeout <= 0:
            raise ValueError("--timeout must be positive")
        tasks = load_manifest(args.manifest)
        if args.task:
            unknown = set(args.task) - {task["id"] for task in tasks}
            if unknown:
                raise ValueError(f"unknown task IDs: {sorted(unknown)}")
            tasks = [task for task in tasks if task["id"] in set(args.task)]
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if not args.execute:
        print(json.dumps({"validated_tasks": len(tasks), "executed": False, "task_ids": [task["id"] for task in tasks]}, ensure_ascii=False, indent=2))
        return 0
    started_at = datetime.now(timezone.utc)
    output = (args.output or ROOT / "eval-results" / f"evaluation-{args.engine}-{started_at.strftime('%Y%m%dT%H%M%S%fZ')}.json").resolve()
    for task in tasks:
        if _inside(output, Path(task["repo"])) or (task.get("acceptance") and _inside(output, Path(task["acceptance"]["source"]))):
            parser.error("--output must be outside source repositories and held-out test directories")
    results: list[dict[str, Any]] = []
    output.parent.mkdir(parents=True, exist_ok=True)
    source_fingerprint = agent_source_fingerprint(ROOT)
    for task in tasks:
        print(f"Starting {task['id']} ({args.engine})", flush=True)
        results.append(run_task(task, engine=args.engine, python=args.python, timeout=args.timeout))
        report = {"manifest": str(args.manifest.resolve()), "engine": args.engine, "python": args.python,
                  **source_fingerprint,
                  "started_at": started_at.isoformat(), "updated_at": datetime.now(timezone.utc).isoformat(),
                  "selected_task_ids": [task["id"] for task in tasks],
                  "complete": len(results) == len(tasks),
                  "summary": summarize(results), "results": results}
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"{task['id']}: {results[-1]['outcome']}", flush=True)
    print(f"Report: {output}")
    return 0 if all(item["outcome"] in {"passed", "manual_review"} for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
