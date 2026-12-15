"""Offline audit of existing TestRepair evaluation artifacts.

This script only reads local JSON result files.  It does not import the agent
runtime, call a model, execute tests, or modify historical benchmark data.

Usage:
  python scripts/audit_eval_baseline.py
  python scripts/audit_eval_baseline.py --output eval-results/eval-baseline-audit.json
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


APPLICABLE = {"completed", "needs_review"}


def _read(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "sum": None, "mean": None, "median": None, "p95": None, "min": None, "max": None}
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "n": len(ordered),
        "sum": round(sum(ordered), 3),
        "mean": round(sum(ordered) / len(ordered), 3),
        "median": round(statistics.median(ordered), 3),
        "p95": round(ordered[index], 3),
        "min": round(ordered[0], 3),
        "max": round(ordered[-1], 3),
    }


def _wilson(k: int, n: int) -> list[float] | None:
    if n <= 0:
        return None
    z = 1.96
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def _reviewer_status(row: dict[str, Any]) -> str | None:
    for agent in row.get("agents") or []:
        if isinstance(agent, dict) and agent.get("role") == "reviewer":
            return agent.get("status")
    return None


def _diagnosis_status(row: dict[str, Any]) -> str | None:
    repair = row.get("repair") if isinstance(row.get("repair"), dict) else {}
    diagnosis = repair.get("active_diagnosis") if isinstance(repair.get("active_diagnosis"), dict) else {}
    return diagnosis.get("status")


def _trace_count(row: dict[str, Any], name: str) -> int:
    counts = row.get("trace_counts")
    if isinstance(counts, dict):
        value = counts.get(name)
        if isinstance(value, int):
            return value
    if name == "修复门禁拒绝":
        value = row.get("gate_denials")
        return len(value) if isinstance(value, list) else 0
    return 0


def _summarize_round5_payload(payload: dict[str, Any], path: Path) -> dict[str, Any]:
    rows = [row for row in payload.get("results") or [] if isinstance(row, dict)]
    arms: dict[str, Any] = {}
    for arm in sorted({row.get("arm") for row in rows if row.get("arm")}):
        arm_rows = [row for row in rows if row.get("arm") == arm]
        metrics = [row.get("metrics") if isinstance(row.get("metrics"), dict) else {} for row in arm_rows]
        calls = [_num(item.get("model_calls")) for item in metrics]
        tools = [_num(item.get("tool_calls")) for item in metrics]
        tool_errors = [_num(item.get("tool_errors")) for item in metrics]
        tokens = [_num((item.get("token_usage") or {}).get("total_tokens")) for item in metrics]
        elapsed = [_num(row.get("elapsed_seconds")) for row in arm_rows]
        agent_elapsed = [_num(row.get("agent_elapsed_seconds")) for row in arm_rows]
        verification = [_num(item.get("verification_runs")) for item in metrics]
        compactions = [_num(item.get("context_compactions")) for item in metrics]
        successes = sum(row.get("final_success") is True for row in arm_rows)
        role_tokens: dict[str, float] = {}
        for row in arm_rows:
            for agent in row.get("agents") or []:
                if not isinstance(agent, dict) or not agent.get("role"):
                    continue
                usage = agent.get("token_usage") if isinstance(agent.get("token_usage"), dict) else {}
                role_tokens[agent["role"]] = role_tokens.get(agent["role"], 0.0) + _num(usage.get("total_tokens"))
        token_total = sum(tokens)
        statuses = Counter(str(row.get("agent_status")) for row in arm_rows)
        outcomes = Counter(str(row.get("outcome")) for row in arm_rows)
        arms[arm] = {
            "tasks": len(arm_rows),
            "final_successes": successes,
            "success_rate": round(successes / len(arm_rows), 4) if arm_rows else None,
            "visible_passes": sum(row.get("visible_passed") is True for row in arm_rows),
            "hidden_acceptance_passes": sum(row.get("hidden_passed") is True for row in arm_rows),
            "patch_present": sum(row.get("patch_present") is True for row in arm_rows),
            "patch_applied": sum(row.get("patch_applied") is True for row in arm_rows),
            "agent_claimed": sum(str(row.get("agent_status")) in APPLICABLE for row in arm_rows),
            "reviewer_approved": sum(_reviewer_status(row) == "approved" for row in arm_rows),
            "diagnosis_validated": sum(_diagnosis_status(row) == "validated" for row in arm_rows),
            "first_attempt_successes": sum(row.get("first_attempt_passed") is True for row in arm_rows),
            "attempts": sum(_num(row.get("attempt_count")) for row in arm_rows),
            "attempt_count_distribution": dict(Counter(str(row.get("attempt_count")) for row in arm_rows)),
            "rollbacks": sum(_trace_count(row, "修复尝试回滚") for row in arm_rows),
            "gate_denials": sum(_trace_count(row, "修复门禁拒绝") for row in arm_rows),
            "strategy_submissions": sum(_trace_count(row, "修复策略") for row in arm_rows),
            "usage_complete": sum((item.get("usage_complete") is True) for item in metrics),
            "usage_reported_requests": sum(_num(item.get("usage_reported_requests")) for item in metrics),
            "model_calls": _stats(calls),
            "tool_calls": _stats(tools),
            "tool_errors": _stats(tool_errors),
            "tool_error_rate": round(sum(tool_errors) / sum(tools), 4) if sum(tools) else None,
            "tokens_total": _stats(tokens),
            "elapsed_seconds": _stats(elapsed),
            "agent_elapsed_seconds": _stats(agent_elapsed),
            "verification_runs": _stats(verification),
            "context_compactions": _stats(compactions),
            "tokens_per_success": round(token_total / successes, 1) if successes else None,
            "model_calls_per_success": round(sum(calls) / successes, 2) if successes else None,
            "tool_calls_per_success": round(sum(tools) / successes, 2) if successes else None,
            "role_token_share": {
                role: round(value / token_total, 4) for role, value in sorted(role_tokens.items())
            } if token_total else {},
            "status_counts": dict(statuses),
            "outcome_counts": dict(outcomes),
            "termination_reasons": dict(Counter(
                str((row.get("termination") or {}).get("effective_reason")
                    or (row.get("metrics") or {}).get("termination_reason"))
                for row in arm_rows
            )),
            "rows": [{
                "task_id": row.get("task_id"),
                "outcome": row.get("outcome"),
                "agent_status": row.get("agent_status"),
                "final_success": row.get("final_success"),
                "visible_passed": row.get("visible_passed"),
                "hidden_passed": row.get("hidden_passed"),
                "patch_present": row.get("patch_present"),
                "patch_applied": row.get("patch_applied"),
                "attempt_count": row.get("attempt_count"),
                "reviewer_status": _reviewer_status(row),
                "diagnosis_status": _diagnosis_status(row),
                "model_calls": _num((row.get("metrics") or {}).get("model_calls")),
                "tool_calls": _num((row.get("metrics") or {}).get("tool_calls")),
                "tool_errors": _num((row.get("metrics") or {}).get("tool_errors")),
                "total_tokens": _num(((row.get("metrics") or {}).get("token_usage") or {}).get("total_tokens")),
                "elapsed_seconds": _num(row.get("elapsed_seconds")),
                "usage_complete": (row.get("metrics") or {}).get("usage_complete"),
            } for row in sorted(arm_rows, key=lambda item: str(item.get("task_id")))],
        }
    keys = Counter((row.get("task_id"), row.get("arm")) for row in rows)
    return {
        "file": path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
        "top_status": payload.get("status"),
        "complete": payload.get("complete"),
        "model": (payload.get("model") or {}).get("model") if isinstance(payload.get("model"), dict) else payload.get("model"),
        "task_set_version": payload.get("task_set_version"),
        "row_count": len(rows),
        "unique_task_arm": len(keys),
        "duplicate_task_arm": [list(key) for key, count in keys.items() if count > 1],
        "source_fingerprint": payload.get("agent_source"),
        "environment": {
            key: payload.get("environment", {}).get(key)
            for key in ("task_set_version", "manifest_sha256", "evaluator_sha256", "platform", "python")
        },
        "budget_design": payload.get("budget_design"),
        "arms": arms,
    }


def _summarize_validation(path: Path) -> dict[str, Any] | None:
    payload = _read(path)
    if not payload:
        return None
    tasks = []
    for task in payload.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        base_visible = task.get("baseline_visible") or {}
        base_acceptance = task.get("baseline_acceptance") or {}
        ref_visible = task.get("reference_visible") or {}
        ref_acceptance = task.get("reference_acceptance") or {}
        tasks.append({
            "id": task.get("id"),
            "ok": task.get("ok"),
            "baseline_visible_tests": base_visible.get("tests_run"),
            "baseline_acceptance_tests": base_acceptance.get("executed_tests"),
            "reference_visible_tests": ref_visible.get("tests_run"),
            "reference_acceptance_tests": ref_acceptance.get("executed_tests"),
        })
    return {
        "file": path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
        "total": payload.get("total"),
        "passed": payload.get("passed"),
        "failed": payload.get("failed"),
        "tasks": tasks,
    }


def _summarize_real_world(path: Path) -> dict[str, Any] | None:
    payload = _read(path)
    if not payload:
        return None
    rows = []
    for row in payload.get("results") or []:
        if not isinstance(row, dict):
            continue
        config = row.get("configuration") if isinstance(row.get("configuration"), dict) else {}
        metrics = row.get("agent_metrics") if isinstance(row.get("agent_metrics"), dict) else {}
        usage = metrics.get("token_usage") if isinstance(metrics.get("token_usage"), dict) else {}
        rows.append({
            "id": row.get("id"),
            "task_type": row.get("task_type"),
            "outcome": row.get("outcome"),
            "agent_status": row.get("agent_status"),
            "model": config.get("model_name"),
            "acceptance_passed": row.get("independent_passed"),
            "modified_files": len(row.get("modified_files") or []),
            "model_calls": metrics.get("model_calls"),
            "tool_calls": metrics.get("tool_calls"),
            "total_tokens": usage.get("total_tokens"),
            "usage_complete": metrics.get("usage_complete"),
            "elapsed_seconds": row.get("elapsed_seconds"),
        })
    return {
        "file": path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
        "summary": payload.get("summary"),
        "rows": rows,
    }


def _summarize_click(path_root: Path) -> dict[str, Any]:
    runs = []
    for name in ("agent_run", "agent_run_retry", "agent_run_validation", "agent_run_final", "agent_run_acceptance"):
        payload = _read(path_root / name / "result.json")
        if not payload:
            continue
        detail = payload.get("detail") if isinstance(payload.get("detail"), dict) else {}
        latest = detail.get("latest_run") if isinstance(detail.get("latest_run"), dict) else {}
        result = latest.get("result") if isinstance(latest.get("result"), dict) else {}
        metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
        usage = metrics.get("token_usage") if isinstance(metrics.get("token_usage"), dict) else {}
        attempts = payload.get("attempts") if isinstance(payload.get("attempts"), dict) else {}
        runs.append({
            "run": name,
            "task_id": payload.get("task_id"),
            "status": payload.get("status"),
            "elapsed_seconds": payload.get("elapsed_seconds"),
            "model_calls": metrics.get("model_calls"),
            "tool_calls": metrics.get("tool_calls"),
            "total_tokens": usage.get("total_tokens"),
            "usage_complete": metrics.get("usage_complete"),
            "attempt_count": len(attempts.get("attempts") or []),
            "token_budget": payload.get("token_budget"),
        })
    return {
        "available": bool(runs),
        "source": ".tmp_realworld/*/result.json (local ignored artifacts)",
        "runs": runs,
        "totals": {
            "runs": len(runs),
            "model_calls": sum(_num(run.get("model_calls")) for run in runs),
            "tool_calls": sum(_num(run.get("tool_calls")) for run in runs),
            "total_tokens": sum(_num(run.get("total_tokens")) for run in runs),
            "elapsed_seconds": round(sum(_num(run.get("elapsed_seconds")) for run in runs), 2),
        } if runs else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "eval-results" / "eval-baseline-audit.json")
    args = parser.parse_args(argv)

    v2_path = ROOT / "eval-results" / "round9-v2-ab.json"
    v2_payload = _read(v2_path)
    v2 = _summarize_round5_payload(v2_payload, v2_path) if v2_payload else None

    probes = {}
    for name in (
        "round9-multistage-real.json", "round9-iteration-real-1.json",
        "round9-iteration-real-2.json", "round9-iteration-real-3.json",
        "testrepair-round51-real-a.json", "testrepair-round51-real-b.json",
    ):
        path = ROOT / "eval-results" / name
        payload = _read(path)
        if payload:
            probes[name] = _summarize_round5_payload(payload, path)

    legacy = {}
    for name in ("testrepair-round5-combined.json", "testrepair-round5-combined-tr10historical.json"):
        path = ROOT / "eval-results" / name
        payload = _read(path)
        if payload:
            legacy[name] = _summarize_round5_payload(payload, path)

    v2_tasks_path = ROOT / "evals" / "testrepair" / "tasks.v2.json"
    manifest = _read(v2_tasks_path)
    v2_validation = _summarize_validation(ROOT / "eval-results" / "testrepair-tasks-v2-validation.json")
    v2_tasks = None
    if manifest:
        categories = Counter(str(task.get("category")) for task in manifest.get("tasks") or [])
        task_types = Counter(str(task.get("task_type")) for task in manifest.get("tasks") or [])
        v2_tasks = {
            "manifest": "evals/testrepair/tasks.v2.json",
            "manifest_sha256": _sha256(v2_tasks_path),
            "task_count": len(manifest.get("tasks") or []),
            "task_types": dict(task_types),
            "categories": dict(categories),
            "validation": v2_validation,
            "visible_test_total": sum(
                (task.get("baseline_visible_tests") or 0) for task in (v2_validation or {}).get("tasks", [])
            ) if v2_validation else None,
            "hidden_test_total": sum(
                (task.get("baseline_acceptance_tests") or 0) for task in (v2_validation or {}).get("tasks", [])
            ) if v2_validation else None,
        }

    current_source = None
    try:
        from evaluate_agent import agent_source_fingerprint  # type: ignore
        current_source = agent_source_fingerprint(ROOT)
    except Exception as exc:  # pragma: no cover - audit should remain best-effort
        current_source = {"error": f"{type(exc).__name__}: {exc}"}

    report = {
        "kind": "offline_eval_baseline_audit",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": "Read-only statistics over existing artifacts; no model calls or benchmark changes.",
        "v2_ab": v2,
        "v2_tasks": v2_tasks,
        "probe_sets": probes,
        "legacy_round5": legacy,
        "real_world_small": _summarize_real_world(
            ROOT / "eval-results" / "real-world" / "results-multiagent-20260917.json"
        ),
        "real_world_small_schema_recheck": _summarize_real_world(
            ROOT / "eval-results" / "real-world" / "results-multiagent-20260917-skill-schema-recheck.json"
        ),
        "click_case": _summarize_click(ROOT / ".tmp_realworld"),
        "current_agent_source": current_source,
        "current_evaluator_sha256": _sha256(ROOT / "scripts" / "evaluate_testrepair_round5.py"),
    }

    if v2:
        for arm in v2["arms"].values():
            total = arm.get("tasks") or 0
            if total:
                arm["wilson_95"] = _wilson(arm.get("final_successes", 0), total)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {args.output}")
    if v2:
        print("v2 A/B:", {
            arm: {"success": data["final_successes"], "tasks": data["tasks"],
                  "tokens": data["tokens_total"]["sum"], "model_calls": data["model_calls"]["sum"]}
            for arm, data in v2["arms"].items()
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
