from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from src.runtime.harness import HarnessRuntime
    from src.utils.logger import get_logger
except ImportError:
    from runtime.harness import HarnessRuntime
    from utils.logger import get_logger

logger = get_logger(__name__)


def run_cli(project_path: str, session_id: str = "cli", trace: bool = False, questions: list[str] | None = None, auto_yes: bool = False, engine: str | None = None) -> None:
    harness = HarnessRuntime()
    root = Path(project_path).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"项目路径不存在：{project_path}")
    harness.create_session(str(root), session_id)
    print(f"MiniDevAgent CLI 已就绪，当前分析项目：{root}")
    if questions:
        for question in questions:
            try:
                _ask_and_maybe_apply(harness, session_id, question, trace=trace, auto_yes=auto_yes, interactive=False, engine=engine)
            except (ValueError, RuntimeError, OSError) as exc:
                # Match the interactive loop: a kept dry-run patch (or any
                # other task-level refusal) is reported, not shown as a
                # traceback, so repeated --question input stays usable.
                print(f"任务未完成：{exc}")
        return
    print("请输入工程任务；:patch 查看待审查补丁，:apply 应用，:discard 丢弃，exit 退出。")
    while True:
        try:
            question = input("问题> ").strip()
        except KeyboardInterrupt:
            print("\n已退出。")
            break
        if not question or question.lower() in {"exit", "quit"}:
            break
        try:
            if question in {":patch", ":apply", ":discard"}:
                pending = harness.sessions[session_id].metadata.get("pending_patch")
                if not pending:
                    print("没有待审查补丁。")
                elif question == ":patch":
                    print(pending["diff"])
                elif question == ":discard":
                    harness.discard_pending_patch(session_id, pending["patch_id"])
                    print("候选补丁已丢弃。")
                else:
                    print(_format_verification(harness.apply_pending_patch(session_id, patch_id=pending["patch_id"])))
                continue
            _ask_and_maybe_apply(harness, session_id, question, trace=trace, auto_yes=auto_yes, interactive=True, engine=engine)
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"任务未完成：{exc}")


def _ask_and_maybe_apply(harness: HarnessRuntime, session_id: str, question: str, trace: bool, auto_yes: bool, interactive: bool, engine: str | None = None) -> None:
    response = harness.ask(session_id, question, engine=engine)
    print(_format_trace(response) if trace else f"\n{response['answer']}\n")
    print(f"状态：{response.get('status')} | 引擎：{response.get('engine')} | run_id：{response.get('run_id')}")
    if response.get("agents"):
        active = [f"{agent['role']}({agent['model_calls']}轮)" for agent in response["agents"] if agent.get("model_calls")]
        print("参与角色：" + "、".join(active))
        print("实际调用 Skill：" + (", ".join(response.get("skills_used", [])) or "本轮未调用，详见工具轨迹"))
        print(f"任务委派次数：{len(response.get('handoffs', []))}")
    if response.get("audit_path"):
        print(f"执行记录：{response['audit_path']}")
    if response.get("audit_warning"):
        print(response["audit_warning"])
    if not response.get("pending_patch"):
        return
    print(response["pending_patch"]["diff"])
    if response.get("status") not in {"completed", "needs_review"}:
        print("任务未完成，补丁仅供检查。输入 :discard 丢弃后可重新提问。")
        return
    confirm = "yes" if auto_yes else ""
    if interactive and not auto_yes:
        confirm = input("是否应用该修改？输入 yes 确认：").strip().lower()
    if confirm == "yes":
        result = harness.apply_pending_patch(session_id, patch_id=response["pending_patch"]["patch_id"])
        print(_format_verification(result))
    else:
        print("保持 dry-run：未写入文件。可输入 :apply 应用，或 :discard 丢弃。")


def _format_trace(response: dict[str, Any]) -> str:
    lines = ["", "【Agent 执行轨迹】"]
    for item in response.get("agent_trace", []):
        step = item.get("step", "")
        lines.append(f"【{step}】")
        lines.append(_compact_detail(item.get("detail", {})))
    lines.append("【最终回答正文】")
    lines.append(response["answer"])
    lines.append("")
    return "\n".join(lines)


def _format_verification(result: dict[str, Any]) -> str:
    lines = ["【执行验证】", f"- applied: {result.get('applied')}"]
    apply_result = result.get("apply", {})
    if apply_result:
        lines.append(f"- files: {apply_result.get('files')}")
        lines.append(f"- backup_dir: {apply_result.get('backup_dir')}")
    verification = result.get("verification", {})
    if verification:
        lines.append("- 候选工作副本的验证记录：")
        lines.append(_compact_detail(verification))
    if result.get("warning"):
        lines.append(result["warning"])
    return "\n".join(lines)


def _compact_detail(detail: Any) -> str:
    if isinstance(detail, dict):
        parts = []
        for key, value in detail.items():
            text = str(value)
            if len(text) > 500:
                text = text[:497] + "..."
            parts.append(f"- {key}: {text}")
        return "\n".join(parts) if parts else "- 无"
    return str(detail)


def main() -> None:
    parser = argparse.ArgumentParser(description="在本地项目上运行 MiniDevAgent。")
    parser.add_argument("project_path", help="目标项目路径。")
    parser.add_argument("--session-id", default="cli", help="会话标识。")
    parser.add_argument("--serve", action="store_true", help="运行 FastAPI 服务，而不是 CLI。")
    parser.add_argument("--port", type=int, default=8000, help="FastAPI 服务端口。")
    parser.add_argument("--trace", action="store_true", help="在 CLI 中输出完整 agent_trace。")
    parser.add_argument("--question", action="append", default=[], help="非交互提问；可重复传入。")
    parser.add_argument("--yes", action="store_true", help="非交互模式下确认应用 pending patch。")
    parser.add_argument("--engine", choices=["auto", "multiagent", "autonomous", "legacy"], default=None, help="auto 有模型时运行多 Agent 协作；autonomous 为单 Agent 对照；legacy 为旧技能流程。默认遵循 AGENT_ENGINE。")
    args = parser.parse_args()

    if args.serve:
        try:
            import uvicorn
        except ImportError as exc:
            raise RuntimeError("运行服务需要安装 uvicorn") from exc
        # The API only accepts projects below AGENT_PROJECT_ROOT.  When the
        # caller supplies the root positionally and has not configured it
        # explicitly, use that path instead of silently serving the cwd.
        import os
        if not os.environ.get("AGENT_PROJECT_ROOT"):
            project_root = Path(args.project_path).resolve()
            if not project_root.is_dir():
                raise FileNotFoundError(f"项目根目录不存在：{args.project_path}")
            os.environ["AGENT_PROJECT_ROOT"] = str(project_root)
        docs_url = f"http://127.0.0.1:{args.port}/docs"
        print(f"MiniDevAgent API 已启动：{docs_url}")
        uvicorn.run("src.api.app:app", host="127.0.0.1", port=args.port, reload=False)
    else:
        run_cli(args.project_path, args.session_id, trace=args.trace, questions=args.question, auto_yes=args.yes, engine=args.engine)


if __name__ == "__main__":
    main()
