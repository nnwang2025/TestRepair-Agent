"""Validate the TestRepair benchmark baselines and reference fixes.

The validator is evaluator-side only. It never exposes ``oracle/`` to the
agent-visible fixture repository. Each task is copied to a temporary directory,
the visible tests are run before and after a reference overlay, and the held-out
acceptance tests are injected only into separate temporary copies.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import evaluate_agent  # noqa: E402  (reuse the existing acceptance runner)


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _overlay(reference: Path, destination: Path) -> list[str]:
    """Copy reference files into a candidate, rejecting links and escapes."""
    copied: list[str] = []
    reference = reference.resolve()
    destination = destination.resolve()
    for source in sorted(reference.rglob("*")):
        if source.is_symlink() or getattr(source, "is_junction", lambda: False)():
            raise ValueError(f"reference contains a linked entry: {source}")
        if not source.is_file():
            continue
        relative = source.relative_to(reference)
        target = destination / relative
        if not _inside(target, destination):
            raise ValueError(f"reference path escapes candidate: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied.append(relative.as_posix())
    return copied


def _visible_check(repo: Path, visible: str, python: str, timeout: float) -> dict[str, Any]:
    from src.runtime.engineering_tools import run_bounded_command

    target = repo / visible
    if not target.is_dir():
        raise ValueError(f"visible test directory does not exist: {visible}")
    command = [python, "-B", "-m", "unittest", "discover", "-s", str(target),
               "-p", "test*.py", "-v"]
    completed = run_bounded_command(command, repo, timeout)
    output = completed["output"]
    ran = re.findall(r"\bRan (\d+) tests?\b", output)
    return {
        "passed": not completed["timed_out"] and completed["returncode"] == 0,
        "returncode": completed["returncode"],
        "timed_out": completed["timed_out"],
        "tests_run": int(ran[-1]) if ran else 0,
        "command": command,
        "output_tail": output[-3000:],
    }


def _acceptance_check(repo: Path, acceptance: dict[str, Any], python: str, timeout: float) -> dict[str, Any]:
    result = evaluate_agent.run_acceptance(repo, acceptance, python, timeout)
    return {
        "passed": bool(result.get("passed")),
        "returncode": result.get("returncode"),
        "timed_out": bool(result.get("timed_out")),
        "report_valid": bool(result.get("report_valid")),
        "tests": int(result.get("tests", 0)),
        "executed_tests": int(result.get("executed_tests", 0)),
        "load_errors": int(result.get("load_errors", 0)),
        "command": result.get("command", []),
        "output_tail": str(result.get("output", ""))[-3000:],
    }


def _new_candidate(task: dict[str, Any], parent: Path, suffix: str) -> Path:
    destination = parent / f"{task['id']}-{suffix}"
    evaluate_agent.copy_repository(Path(task["repo"]), destination)
    return destination


def validate_task(task: dict[str, Any], *, python: str, timeout: float) -> dict[str, Any]:
    repo = Path(task["repo"]).resolve()
    reference = Path(task["reference"]).resolve()
    acceptance = dict(task["acceptance"])
    if not reference.is_dir():
        raise ValueError(f"{task['id']}: reference directory does not exist")
    if _inside(reference, repo) or _inside(repo, reference):
        raise ValueError(f"{task['id']}: reference must be outside the fixture repository")
    if _inside(Path(acceptance["source"]), repo) or _inside(repo, Path(acceptance["source"])):
        raise ValueError(f"{task['id']}: acceptance tests must be outside the fixture repository")

    with tempfile.TemporaryDirectory(prefix=f"testrepair-{task['id']}-") as temporary:
        workspace = Path(temporary)
        baseline = _new_candidate(task, workspace, "baseline")
        baseline_visible = _visible_check(baseline, task["visible_tests"], python, timeout)
        baseline_acceptance = _acceptance_check(baseline, acceptance, python, timeout)

        candidate = _new_candidate(task, workspace, "reference")
        copied = _overlay(reference, candidate)
        reference_visible = _visible_check(candidate, task["visible_tests"], python, timeout)
        reference_acceptance = _acceptance_check(candidate, acceptance, python, timeout)

    problems = []
    if baseline_visible["passed"]:
        problems.append("baseline visible tests unexpectedly passed")
    if baseline_visible["tests_run"] <= 0:
        problems.append("baseline visible tests did not execute")
    if baseline_visible["timed_out"]:
        problems.append("baseline visible tests timed out")
    if baseline_acceptance["passed"]:
        problems.append("baseline acceptance unexpectedly passed")
    if not baseline_acceptance["report_valid"]:
        problems.append("baseline acceptance report is invalid")
    if baseline_acceptance["executed_tests"] <= 0:
        problems.append("baseline acceptance executed no tests")
    if baseline_acceptance["load_errors"]:
        problems.append("baseline acceptance has load errors")
    if not reference_visible["passed"]:
        problems.append("reference visible tests did not pass")
    if reference_visible["tests_run"] <= 0:
        problems.append("reference visible tests did not execute")
    if not reference_acceptance["passed"]:
        problems.append("reference acceptance did not pass")
    if reference_acceptance["load_errors"]:
        problems.append("reference acceptance has load errors")

    return {
        "id": task["id"],
        "category": task.get("category"),
        "ok": not problems,
        "reference_files": copied,
        "baseline_visible": baseline_visible,
        "baseline_acceptance": baseline_acceptance,
        "reference_visible": reference_visible,
        "reference_acceptance": reference_acceptance,
        "problems": problems,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path,
                        default=ROOT / "evals" / "testrepair" / "tasks.json")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json-output", type=Path)
    args = parser.parse_args()

    try:
        tasks = evaluate_agent.load_manifest(args.manifest)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 2
    for task in tasks:
        if task.get("reference"):
            task["reference"] = str((args.manifest.parent / task["reference"]).resolve())

    results = []
    failures = 0
    for task in tasks:
        try:
            result = validate_task(task, python=args.python, timeout=args.timeout)
        except Exception as exc:  # Keep per-task results visible; fail closed.
            result = {"id": task.get("id"), "ok": False,
                      "problems": [f"validator exception: {type(exc).__name__}: {exc}"]}
        results.append(result)
        mark = "PASS" if result["ok"] else "FAIL"
        print(f"{mark} {result['id']}")
        if not result["ok"]:
            failures += 1
            for problem in result.get("problems", []):
                print(f"     - {problem}")
        else:
            base = result["baseline_visible"]
            ref = result["reference_visible"]
            bacc = result["baseline_acceptance"]
            racc = result["reference_acceptance"]
            print(f"     visible {base['tests_run']} tests fail -> {ref['tests_run']} pass; "
                  f"acceptance {bacc['executed_tests']} fail -> {racc['executed_tests']} pass")

    summary = {"manifest": str(args.manifest), "total": len(results),
               "passed": len(results) - failures, "failed": failures, "tasks": results}
    if args.json_output:
        args.json_output.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"summary: {summary['passed']}/{summary['total']} tasks validated")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
