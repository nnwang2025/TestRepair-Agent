"""Opt-in live-model smoke test on a synthetic pagination feature task.

Only generated fixture code is sent to the configured model. This demonstrates
integration, not success rates on real-world repositories. The original fixture
is never changed until the reviewed patch is applied to the disposable copy.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_model import (classify_error, default_report_path, safe_configuration,
                                 sanitize_report, utc_timestamp)


class ProgressModel:
    """Show bounded progress without printing prompts, credentials or model output."""
    def __init__(self, client: Any):
        self.client = client
        self.settings = client.settings
        self.calls = 0

    def chat_with_tools_multi_turn(self, **kwargs):
        self.calls += 1
        started = time.monotonic()
        print(f"Model request {self.calls}: started (timeout={kwargs.get('timeout', 'default')}s)", flush=True)
        try:
            response = self.client.chat_with_tools_multi_turn(**kwargs)
            calls = getattr(response, "tool_calls", None) or []
            print(f"Model request {self.calls}: returned {len(calls)} tool call(s) "
                  f"after {time.monotonic() - started:.1f}s", flush=True)
            return response
        except Exception:
            print(f"Model request {self.calls}: failed after {time.monotonic() - started:.1f}s", flush=True)
            raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="call configured model and execute synthetic tests")
    parser.add_argument("--output", type=Path, help="report path; default uses a unique UTC timestamp")
    parser.add_argument("--engine", choices=("multiagent", "autonomous"), default="multiagent")
    parser.add_argument("--max-steps", type=int, help="shared model-call budget; default AGENT_MAX_STEPS")
    parser.add_argument("--max-seconds", type=float, help="total execution budget; default AGENT_MAX_SECONDS")
    parser.add_argument("--max-worker-steps", type=int, help="multiagent worker allowance; default AGENT_WORKER_MAX_STEPS")
    parser.add_argument("--max-context-chars", type=int, help="per-role context budget; default AGENT_MAX_CONTEXT_CHARS")
    args = parser.parse_args(argv)
    if not args.execute:
        print("No model or tests executed. Add --execute to run the synthetic live smoke task.")
        return 0
    for name in ("max_steps", "max_seconds", "max_worker_steps"):
        if getattr(args, name) is not None and getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    if args.max_context_chars is not None and args.max_context_chars < 4000:
        parser.error("--max-context-chars must be at least 4000")
    args.output = args.output or default_report_path("live-smoke")
    started = time.monotonic()
    report = {"kind": "synthetic_live_integration_not_benchmark", "timestamp": utc_timestamp(),
              "status": "initializing", "engine": args.engine, "independent_passed": False}
    settings = None
    try:
        from src.config import load_settings
        settings = load_settings()
        report["configuration"] = safe_configuration(settings)
        if not report["configuration"]["enabled"]:
            raise RuntimeError("Model calls are disabled in local configuration")
        budget = {"max_steps": args.max_steps if args.max_steps is not None else settings.agent_max_steps,
                  "max_seconds": args.max_seconds if args.max_seconds is not None else settings.agent_max_seconds,
                  "max_context_chars": args.max_context_chars if args.max_context_chars is not None else settings.agent_max_context_chars,
                  "max_worker_steps": args.max_worker_steps if args.max_worker_steps is not None else settings.agent_worker_max_steps}
        report.update(status="running", budget=budget)
        _save_report(args.output, report, settings)
        print(json.dumps({"phase": "started", "engine": args.engine,
                          "configuration": report["configuration"], "budget": budget}, ensure_ascii=False), flush=True)
        print(f"Report: {args.output.resolve()}", flush=True)
        _execute_smoke(args, settings, budget, report)
    except Exception as exc:
        report.update(status="failed", error=classify_error(exc))
        if settings is None or not report.get("configuration", {}).get("enabled"):
            report["error"] = {"category": "local_configuration", "exception_type": type(exc).__name__,
                               "message": "Unable to enable live model execution from local settings."}
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        report["finished_at"] = utc_timestamp()
        _save_report(args.output, report, settings)
    print(json.dumps({key: report[key] for key in ("status", "independent_passed", "elapsed_seconds", "metrics", "error")
                      if key in report}, ensure_ascii=False), flush=True)
    print(f"Report: {args.output.resolve()}", flush=True)
    return 0 if report["independent_passed"] and report["status"] != "failed" else 1


def _save_report(output: Path, report: dict[str, Any], settings: Any) -> None:
    payload = sanitize_report(report, settings) if settings is not None else report
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _execute_smoke(args: Any, settings: Any, budget: dict[str, Any], report: dict[str, Any]) -> None:
    from src.llm_client import LLMClient
    from src.runtime.multiagent import MultiAgentRunner
    from src.runtime.autonomous import AutonomousRunner
    from src.runtime.workspace import Workspace
    from scripts.evaluate_agent import run_acceptance
    with tempfile.TemporaryDirectory(prefix="mda-live-smoke-") as temp:
        base = Path(temp)
        project = base / "project"
        project.mkdir()
        (project / "catalog.py").write_text(
            "def list_items(items):\n    return list(items)\n", encoding="utf-8")
        (project / "tests").mkdir()
        (project / "tests/test_catalog.py").write_text(
            "import unittest\nfrom catalog import list_items\n"
            "class ExistingBehavior(unittest.TestCase):\n"
            "    def test_default(self): self.assertEqual(list_items(range(5)), [0,1,2,3,4])\n",
            encoding="utf-8")
        before = (project / "catalog.py").read_bytes()
        question = (
            "为这个 Python 仓库增加分页功能：list_items(items, page=None, page_size=None)。"
            "两者都省略时保持现有行为；提供分页时两个参数都必须是正整数，bool 不算整数，"
            "否则抛 ValueError。页码从 1 开始，超出范围返回空列表。"
            "请自主探索、制定计划、实现并新增回归测试，保留原有测试。"
            "运行 unittest 验证，检查 diff，使用 finish 给出有证据的结果。"
        )
        runner_type = MultiAgentRunner if args.engine == "multiagent" else AutonomousRunner
        kwargs = {key: value for key, value in budget.items() if key != "max_worker_steps"}
        kwargs.update(llm=ProgressModel(LLMClient()), allow_commands=settings.agent_allow_commands,
                      python_executable=settings.agent_python)
        if args.engine == "multiagent":
            kwargs["max_worker_steps"] = budget["max_worker_steps"]
        response = runner_type(**kwargs).run(question, str(project))
        report.update({"status": response["status"],
                  "engine": response.get("engine", args.engine), "agents": response.get("agents", []),
                  "handoffs": response.get("handoffs", []), "skills_used": response.get("skills_used", []),
                  "run_id": response["run_id"], "metrics": response["metrics"], "answer": response["answer"],
                  "plan": response.get("plan", {}),
                  "trace": response["agent_trace"], "verification": response["verification"],
                  "original_unchanged_before_apply": (project / "catalog.py").read_bytes() == before,
                  "independent_passed": False})
        print(f"Agent finished with status={response['status']}; checking candidate eligibility.", flush=True)
        _save_report(args.output, report, settings)
        candidate = response.get("pending_patch")
        if candidate and response["status"] in {"completed", "needs_review"}:
            print("Applying candidate to disposable fixture and running held-out acceptance tests.", flush=True)
            report["diff"] = candidate["diff"]
            Workspace.apply(str(project), candidate)
            # Held-out assertions enter only after the agent has finished.
            acceptance = base / "acceptance"
            acceptance.mkdir()
            (acceptance / "test_acceptance.py").write_text(
                "import unittest\nfrom catalog import list_items\n"
                "class Acceptance(unittest.TestCase):\n"
                "    def test_default(self): self.assertEqual(list_items(range(7)), list(range(7)))\n"
                "    def test_pages(self):\n"
                "        self.assertEqual(list_items(range(7), 2, 3), [3,4,5])\n"
                "        self.assertEqual(list_items(range(7), 3, 3), [6])\n"
                "        self.assertEqual(list_items(range(7), 4, 3), [])\n"
                "    def test_invalid(self):\n"
                "        for page,size in [(0,3),(1,0),(-1,3),(1,-1),(True,2),(1,False),(1.2,3),(1,'2'),(None,2),(1,None)]:\n"
                "            with self.subTest(page=page,size=size), self.assertRaises(ValueError): list_items([1,2,3],page,size)\n",
                encoding="utf-8")
            check = run_acceptance(project, {"runner": "unittest", "source": str(acceptance), "target": "heldout_tests"},
                                   settings.agent_python or sys.executable, 30)
            report["acceptance"] = check
            report["independent_passed"] = check["passed"]


if __name__ == "__main__":
    raise SystemExit(main())
