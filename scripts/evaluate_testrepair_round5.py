"""Round-5 real-model evaluation: single-repair baseline vs feedback iteration.

Both arms use the same manifest, model, interpreter, overall agent budget and
trusted repair contract derivation.  The only intended difference is the repair
attempt allowance: baseline A uses max_attempts=1, feedback arm B uses multiple
controlled attempts driven by runtime feedback.

Held-out acceptance tests are outside the fixture repository and are injected
only after the agent run, into a separate copy.  Hidden acceptance results are
never exposed to the agent.

Without a configured real model this script reports a blocked experiment and
does not substitute scripted-model outcomes.

Usage:
  python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.json --validate-only
  python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.json --execute
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import platform
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping
import uuid

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(ROOT))

from evaluate_agent import (  # noqa: E402
    agent_source_fingerprint,
    copy_repository,
    load_manifest,
    run_acceptance,
)

APPLICABLE = {"completed", "needs_review"}
ARMS = {
    "baseline_single": {"max_attempts": 1},
    "feedback_iterative": {"max_attempts": 3},
}


def _python_files(root: Path) -> list[str]:
    result = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        parts = relative.split("/")
        if any(part in {"tests", "__pycache__", ".venv", "venv"} or part.startswith(".")
               for part in parts[:-1]):
            continue
        if len(relative) <= 200:
            result.append(relative)
    return result[:50]


def _test_selectors(root: Path) -> tuple[str, ...]:
    tests = root / "tests"
    if not tests.is_dir():
        raise ValueError(f"trusted fixture has no tests directory: {root}")
    selectors = []
    for path in sorted(tests.glob("test*.py")):
        if path.is_file() and not path.is_symlink():
            selectors.append(path.stem)
    if not selectors:
        raise ValueError(f"trusted fixture has no unittest modules: {root}")
    return tuple(selectors)


def contract_for(task: dict[str, Any], max_attempts: int,
                 max_test_runs: int, max_seconds: int) -> dict[str, Any]:
    """Trusted evaluator-derived contract; no repair steps or target files."""
    repo = Path(task["repo"])
    selectors = _test_selectors(repo)
    known = set(selectors)
    target_tests = tuple(task.get("target_tests") or selectors)
    regression_tests = tuple(task.get("regression_tests") or selectors)
    for label, chosen in (("target_tests", target_tests),
                          ("regression_tests", regression_tests)):
        unknown = [selector for selector in chosen if selector not in known]
        if unknown:
            raise ValueError(
                f"{task['id']}: {label} must name discovered test modules; "
                f"unknown={unknown}")
    paths = _python_files(repo)
    if not paths:
        raise ValueError(f"{task['id']}: no Python source files to authorize")
    return {
        "task_id": task["id"][:64],
        "project_id": task["id"],
        "baseline_revision": None,
        "target_tests": list(target_tests),
        "regression_tests": list(regression_tests),
        "allowed_edit_paths": paths,
        "forbidden_paths": ["tests", "evaluation_tests"],
        "max_attempts": max_attempts,
        "execution_budget": {"max_test_runs": max_test_runs, "max_seconds": max_seconds},
    }


def run_visible(repo: Path, task: dict[str, Any], python: str, timeout: float) -> dict[str, Any]:
    command = shlex.split(str(task["visible_command"]))
    if command and command[0] in {"python", "python3"}:
        command[0] = python
    started = time.monotonic()
    try:
        completed = subprocess.run(command, cwd=repo, capture_output=True, text=True,
                                   timeout=timeout, encoding="utf-8", errors="replace")
        output = (completed.stdout or "") + (completed.stderr or "")
        ran = re.findall(r"Ran (\d+) tests?", output)
        return {"passed": completed.returncode == 0, "returncode": completed.returncode,
                "executed_tests": int(ran[-1]) if ran else 0,
                "timed_out": False, "elapsed_seconds": round(time.monotonic() - started, 3),
                "output": output[-8000:]}
    except subprocess.TimeoutExpired as exc:
        return {"passed": False, "returncode": None, "executed_tests": 0, "timed_out": True,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "output": str(exc)[-2000:]}


def trace_digest(trace: list[dict[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    """Bounded audit view of runtime trace events; never hidden test content."""
    result = []
    for item in trace[-limit:]:
        detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        record: dict[str, Any] = {"step": item.get("step"), "role": detail.get("role"),
                                  "tool": detail.get("tool")}
        for key in ("verdict", "ok", "attempt_id", "test_run_id", "feedback_id",
                    "decision", "plan_version", "reason", "terminal", "categories",
                    "failure_signatures", "no_progress_streak", "checkpoint_id",
                    "revision_before", "revision_after"):
            if key in detail:
                value = detail[key]
                record[key] = value[:300] if isinstance(value, str) else value
        report = detail.get("report")
        if isinstance(report, dict):
            record["report_verdict"] = report.get("verdict")
            record["report_summary"] = str(report.get("summary", ""))[:300]
        gate = detail.get("gate")
        if isinstance(gate, dict):
            record["gate_reason"] = gate.get("reason")
            record["gate_message"] = str(gate.get("message", ""))[:300]
        feedback = detail.get("feedback")
        if isinstance(feedback, dict):
            record["feedback_categories"] = feedback.get("categories")
            record["feedback_signatures"] = feedback.get("failure_signatures")
        result.append(record)
    return result


def model_status() -> dict[str, Any]:
    from src.llm_client import LLMClient
    client = LLMClient()
    settings = client.settings
    return {
        "enabled": client.enabled,
        "model": settings.model_name,
        "base_url_configured": bool(settings.openai_base_url),
        "api_key_present": bool(settings.openai_api_key),
        "tool_only": settings.tool_only,
        "agent_max_steps": settings.agent_max_steps,
        "agent_worker_max_steps": settings.agent_worker_max_steps,
        "agent_max_seconds": settings.agent_max_seconds,
    }


def run_arm(task: dict[str, Any], arm: str, *, python: str, timeout: float,
            max_test_runs: int, contract_seconds: int,
            runtime_factory=None) -> dict[str, Any]:
    from src.runtime.harness import HarnessRuntime

    started = time.monotonic()
    result: dict[str, Any] = {"task_id": task["id"], "arm": arm,
                              "started_at": datetime.now(timezone.utc).isoformat()}
    runtime = runtime_factory() if runtime_factory else HarnessRuntime()
    session_id = f"r5-{arm}-{task['id']}-{uuid.uuid4().hex[:10]}"
    try:
        with tempfile.TemporaryDirectory(prefix="testrepair-round5-") as directory:
            workspace = Path(directory)
            candidate = workspace / "candidate"
            source = Path(task["repo"])
            copy_repository(source, candidate)
            contract = contract_for(task, ARMS[arm]["max_attempts"],
                                    max_test_runs, contract_seconds)
            result["contract"] = {
                "contract_id_hint": hashlib.sha256(
                    json.dumps(contract, sort_keys=True).encode()).hexdigest()[:16],
                "max_attempts": contract["max_attempts"],
                "target_selectors": contract["target_tests"],
                "regression_selectors": contract["regression_tests"],
                "execution_budget": contract["execution_budget"],
                "allowed_edit_path_count": len(contract["allowed_edit_paths"]),
            }
            runtime.create_session(str(candidate), session_id)
            agent_started = time.monotonic()
            response = runtime.ask(session_id, task["question"], engine="multiagent",
                                   repair_contract=contract)
            result["agent_elapsed_seconds"] = round(time.monotonic() - agent_started, 3)
            result["agent_status"] = response.get("status")
            result["metrics"] = response.get("metrics", {})
            result["agents"] = response.get("agents", [])
            result["repair"] = response.get("repair")
            feedback = response.get("repair_feedback") or {}
            result["feedback_summary"] = {
                "feedback_count": feedback.get("feedback_count"),
                "decisions": feedback.get("decisions", []),
                "termination": feedback.get("termination"),
                "latest_categories": (feedback.get("latest_compact") or {}).get("categories"),
                "iteration_required": feedback.get("iteration_required"),
                "continuation_blocked": feedback.get("continuation_blocked"),
            }
            trace = response.get("agent_trace", [])
            # Preserve the runtime's raw event trace for audit/reproduction;
            # the compact digest below is only a summary for the report.
            result["agent_trace"] = trace
            result["trace_counts"] = {
                step: sum(item.get("step") == step for item in trace)
                for step in ("修复反馈", "修复策略", "修复终止", "修复门禁拒绝",
                             "修复尝试编辑", "修复尝试测试", "修复尝试回滚")
            }
            result["gate_denials"] = [item for item in trace
                                      if item.get("step") == "修复门禁拒绝"][:10]
            result["trace_digest"] = trace_digest(trace)
            pending = response.get("pending_patch")
            result["patch_present"] = bool(pending)
            applied = False
            if pending and response.get("status") in APPLICABLE:
                patch_id = pending.get("patch_id", pending.get("id"))
                if patch_id:
                    try:
                        applied = bool(runtime.apply_pending_patch(
                            session_id, patch_id=patch_id).get("applied"))
                    except Exception as exc:
                        result["patch_error"] = f"{type(exc).__name__}: {exc}"
            result["patch_applied"] = applied

            visible = run_visible(candidate, task, python, timeout)
            result["visible"] = {key: visible[key] for key in
                                 ("passed", "returncode", "executed_tests", "timed_out",
                                  "elapsed_seconds")}
            result["visible_output_tail"] = visible["output"][-2000:]

            acceptance_repo = workspace / "acceptance"
            copy_repository(candidate, acceptance_repo)
            hidden = run_acceptance(acceptance_repo, task["acceptance"], python, timeout)
            result["hidden_acceptance"] = {key: hidden[key] for key in
                                           ("passed", "returncode", "executed_tests",
                                            "timed_out", "report_valid", "load_errors")}
            attempts = (response.get("repair") or {}).get("attempts", [])
            result["attempts"] = [{"attempt_index": item.get("attempt_index"),
                                   "status": item.get("status"),
                                   "failure_signatures": item.get("failure_signatures", []),
                                   "test_run_ids": item.get("test_run_ids", []),
                                   "patch_digest": item.get("patch_digest")}
                                  for item in attempts]
            result["attempt_count"] = len(attempts)
            result["first_attempt_status_passed"] = bool(
                attempts and attempts[0].get("status") == "passed")
            result["visible_passed"] = visible["passed"]
            result["hidden_passed"] = hidden["passed"]
            result["final_success"] = bool(
                response.get("status") in APPLICABLE and applied
                and visible["passed"] and hidden["passed"])
            # An attempt can be marked passed after a subset run.  Only the
            # evaluator's independent full visible and held-out runs establish
            # first-attempt success.
            result["first_attempt_passed"] = bool(
                result["final_success"] and result["attempt_count"] == 1)
            result["status_distinction"] = {
                "visible_passed": visible["passed"],
                "hidden_acceptance_passed": hidden["passed"],
                "final_success": result["final_success"],
                "agent_claim": response.get("status"),
            }
            runtime_reason = (response.get("metrics") or {}).get("termination_reason")
            repair_reason = (feedback.get("termination") or {}).get("reason")
            effective_reason = runtime_reason
            if response.get("status") not in APPLICABLE and runtime_reason == (
                    "Supervisor finish accepted by evidence and independent-review gates"):
                # A rejected/blocked worker can leave the supervisor's optimistic
                # reason in metrics; the final agent status is the binding fact.
                effective_reason = repair_reason or f"agent_{response.get('status')}"
            result["termination"] = {
                "runtime_reason": runtime_reason,
                "repair_reason": repair_reason,
                "effective_reason": effective_reason,
            }
            result["outcome"] = ("passed" if result["final_success"] else
                                 "agent_claimed_but_unverified" if response.get("status") in APPLICABLE
                                 else "failed")
    except Exception as exc:
        result["outcome"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        close = getattr(runtime, "close_session", None)
        if callable(close):
            try:
                close(session_id)
            except Exception as exc:
                result["cleanup_error"] = f"{type(exc).__name__}: {exc}"
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def effective_termination(item: Mapping[str, Any]) -> str | None:
    """Binding termination reason; historical rows may only have runtime_reason."""
    termination = item.get("termination") or {}
    reason = (termination.get("effective_reason")
              or termination.get("runtime_reason")
              or (item.get("metrics") or {}).get("termination_reason"))
    # Newer runtime builds append the repair termination to the same string.
    if (str(reason or "").startswith(
            "Supervisor finish accepted by evidence and independent-review gates")
            and item.get("agent_status") not in APPLICABLE):
        return termination.get("repair_reason") or f"agent_{item.get('agent_status')}"
    return reason


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(values):
        values = list(values)
        return round(sum(values) / len(values), 3) if values else None

    arms: dict[str, Any] = {}
    for arm in ARMS:
        rows = [item for item in results if item.get("arm") == arm]
        arms[arm] = {
            "tasks": len(rows),
            "final_successes": sum(item.get("final_success") is True for item in rows),
            "visible_passes": sum(item.get("visible_passed") is True for item in rows),
            "hidden_acceptance_passes": sum(item.get("hidden_passed") is True for item in rows),
            "agent_claimed": sum(item.get("agent_status") in APPLICABLE for item in rows),
            "average_attempts": mean(item.get("attempt_count", 0) for item in rows),
            "first_attempt_successes": sum(item.get("first_attempt_passed") is True for item in rows),
            "average_model_calls": mean((item.get("metrics") or {}).get("model_calls", 0) for item in rows),
            "average_tool_calls": mean((item.get("metrics") or {}).get("tool_calls", 0) for item in rows),
            "average_verification_runs": mean(
                (item.get("metrics") or {}).get("verification_runs", 0) for item in rows),
            "average_context_compactions": mean(
                (item.get("metrics") or {}).get("context_compactions", 0) for item in rows),
            "average_tokens": mean(
                ((item.get("metrics") or {}).get("token_usage") or {}).get("total_tokens", 0)
                for item in rows),
            "average_elapsed_seconds": mean(item.get("elapsed_seconds", 0) for item in rows),
            "termination_reasons": {
                reason: sum(effective_termination(item) == reason for item in rows)
                for reason in sorted({effective_termination(item) for item in rows
                                      if effective_termination(item)})
            },
            # gate_denials is truncated to 10 entries per run; trace_counts keeps the
            # full count.  Fall back to the stored list for older result files.
            "gate_denials": sum(
                ((item.get("trace_counts") or {}).get("修复门禁拒绝")
                 or len(item.get("gate_denials") or []))
                for item in rows),
            "gate_denial_reasons": dict(Counter(
                event.get("reason")
                for item in rows
                for event in ((item.get("repair") or {}).get("events") or [])
                if event.get("event") == "gate_denied" and event.get("reason"))),
            "attempt_passed_but_not_delivered": sum(
                bool(item.get("attempts"))
                and item["attempts"][0].get("status") == "passed"
                and item.get("final_success") is not True
                for item in rows),
            "strategy_submissions": sum(
                ((item.get("trace_counts") or {}).get("修复策略") or 0) for item in rows),
            "rollbacks": sum(
                ((item.get("trace_counts") or {}).get("修复尝试回滚") or 0) for item in rows),
        }
    return arms


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--arm", action="append", choices=tuple(ARMS), default=[])
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--max-test-runs", type=int, default=8)
    parser.add_argument("--contract-seconds", type=int, default=180)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        tasks = load_manifest(args.manifest)
        manifest_version = json.loads(
            args.manifest.read_text(encoding="utf-8-sig")).get("task_set_version", 1)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    trusted_root = args.manifest.resolve().parent
    for task in tasks:
        if not Path(task["repo"]).is_relative_to(trusted_root):
            parser.error(f"{task['id']}: only audited fixtures under {trusted_root} are allowed")
    if args.task:
        unknown = set(args.task) - {task["id"] for task in tasks}
        if unknown:
            parser.error(f"unknown task IDs: {sorted(unknown)}")
        tasks = [task for task in tasks if task["id"] in set(args.task)]
    arms = args.arm or list(ARMS)
    status = model_status()
    output = (args.output or ROOT / "eval-results" /
              f"testrepair-round5-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.json").resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    if not args.execute:
        report = {"status": "validation_only", "manifest": str(args.manifest.resolve()),
                  "task_set_version": manifest_version,
                  "model": status, "tasks": [task["id"] for task in tasks],
                  "arms": arms, "scripted_model_used": False}
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({**report, "output": str(output)}, ensure_ascii=False, indent=2))
        return 0

    if not status["enabled"]:
        report = {
            "status": "blocked",
            "blocked_reason": "real_llm_disabled",
            "detail": ("No real model credentials are configured (LLMClient.enabled is false). "
                       "The mandatory real-model experiment cannot run; scripted outcomes are "
                       "not substituted."),
            "manifest": str(args.manifest.resolve()),
            "task_set_version": manifest_version,
            "model": status,
            "task_count": len(tasks),
            "task_ids": [task["id"] for task in tasks],
            "arms": arms,
            "scripted_model_used": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"BLOCKED: real LLM disabled. Report: {output}")
        return 2

    started_at = datetime.now(timezone.utc).isoformat()
    manifest_path = args.manifest.resolve()
    manifest_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    evaluator_digest = hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()
    environment = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "python_executable": args.python,
        "cwd": str(Path.cwd()),
        "task_set_version": manifest_version,
        "manifest_sha256": manifest_digest,
        "evaluator_sha256": evaluator_digest,
    }
    results = []
    for arm in arms:
        for task in tasks:
            print(f"Starting {task['id']} [{arm}]", flush=True)
            row = run_arm(task, arm, python=args.python, timeout=args.timeout,
                          max_test_runs=args.max_test_runs,
                          contract_seconds=args.contract_seconds)
            results.append(row)
            report = {
                "status": "running", "manifest": str(manifest_path),
                "task_set_version": manifest_version,
                "model": status, "started_at": started_at,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "agent_source": agent_source_fingerprint(ROOT),
                "environment": environment,
                "budget_design": {
                    "same_model": True, "same_manifest": True,
                    "same_max_steps_and_seconds": True,
                    "same_execution_budget": {"max_test_runs": args.max_test_runs,
                                              "max_seconds": args.contract_seconds},
                    "arm_max_attempts": {arm: ARMS[arm]["max_attempts"] for arm in arms},
                    "scripted_model_used": False,
                },
                "summary": summarize(results), "results": results,
                "complete": len(results) == len(arms) * len(tasks),
            }
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                              encoding="utf-8")
            print(f"{task['id']} [{arm}]: {row.get('outcome')}", flush=True)
    print(f"Report: {output}")
    return 0 if all(item.get("final_success") for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
