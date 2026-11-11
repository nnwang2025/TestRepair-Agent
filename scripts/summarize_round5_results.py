"""Combine round-5 evaluation result files into one reproducible summary.

Usage:
  python scripts/summarize_round5_results.py eval-results/a.json eval-results/b.json \
      --output eval-results/testrepair-round5-combined.json
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from evaluate_testrepair_round5 import ARMS, summarize  # noqa: E402


def loaded_rows(paths: list[Path]) -> list[dict]:
    """Deduplicate by (task, arm); later files win for explicit reruns."""
    merged: dict[tuple[str, str], dict] = {}
    model = None
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        model = model or payload.get("model")
        for row in payload.get("results", []):
            key = (row.get("task_id"), row.get("arm"))
            if None not in key:
                attempts = row.get("attempts") or []
                row["attempt_count"] = row.get("attempt_count", len(attempts))
                row["first_attempt_status_passed"] = bool(
                    attempts and attempts[0].get("status") == "passed")
                # Older result files computed this from the attempt status alone.
                # A passing attempt that was never delivered is not a success.
                row["first_attempt_passed"] = bool(
                    row.get("final_success") is True and row["attempt_count"] == 1)
                merged[key] = row
    return [merged[key] for key in sorted(merged, key=lambda item: (item[1], item[0]))], model


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--output", type=Path,
                        default=ROOT / "eval-results" / "testrepair-round5-combined.json")
    args = parser.parse_args(argv)
    rows, model = loaded_rows(args.inputs)
    summary = summarize(rows)
    for arm in summary.values():
        tasks = int(arm.get("tasks") or 0)
        for key, numerator in (("final_success_rate", "final_successes"),
                               ("visible_pass_rate", "visible_passes"),
                               ("hidden_acceptance_pass_rate", "hidden_acceptance_passes"),
                               ("agent_claimed_rate", "agent_claimed"),
                               ("first_attempt_success_rate", "first_attempt_successes")):
            arm[key] = round(arm.get(numerator, 0) / tasks, 3) if tasks else None
    report = {
        "kind": "round5_real_model_two_arm_comparison",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "inputs": [str(path.resolve()) for path in args.inputs],
        "model": model,
        "arms": list(ARMS),
        "summary": summary,
        "results": rows,
        "complete": len(rows) == len(ARMS) * len({row["task_id"] for row in rows}),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
    print(json.dumps({"output": str(args.output.resolve()),
                      "tasks": sorted({row["task_id"] for row in rows}),
                      "summary": report["summary"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
