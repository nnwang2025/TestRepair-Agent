from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from . import VERSION
from .schemas import AskRequest, AskResponse, ProjectIndexResponse, SessionCreateRequest, PatchActionRequest
from ..runtime.harness import SessionBusyError
from ..tools.file_tools import build_project_index
from pathlib import Path

router = APIRouter()


@router.get("/", response_class=HTMLResponse, summary="中文调试页面")
def home() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>MiniDevAgent</title></head>
<body>
  <main>
    <h1>MiniDevAgent Skill Runtime</h1>
    <p>先调用 /session/create 创建会话，再向 /ask 提问。Swagger 文档在 <a href="/docs">/docs</a>。</p>
    <p>异步修复任务控制台：<a href="/ui/">/ui/</a></p>
  </main>
</body>
</html>"""


@router.get("/health", summary="健康检查（含 Redis 状态）")
def health(request: Request) -> dict[str, Any]:
    harness = request.app.state.harness
    redis_status = {"backend": "none", "connected": False}
    # Check if any active session has a Redis backend
    for state in harness.sessions.values():
        if hasattr(state, 'metadata') and state.metadata.get("redis_backend"):
            redis_status = state.metadata["redis_backend"].health()
            break
    task_manager = getattr(request.app.state, "task_manager", None)
    task_status = None
    if task_manager is not None:
        task_status = {
            "db_path": task_manager.repository.db_path,
            "worker_id": task_manager.worker_id,
            "worker_running": task_manager.is_running,
            "status_counts": task_manager.repository.stats(),
            "project_root": str(task_manager.project_root),
        }
    return {
        "status": "ok",
        "service": "MiniDevAgent",
        "version": VERSION,
        "engine": harness.settings.agent_engine,
        "session_scope": "process_local",
        "redis": redis_status,
        "active_sessions": len(harness.sessions),
        "task_service": task_status,
    }


@router.post("/session/create", summary="创建代码分析会话")
def create_session(request: Request, payload: SessionCreateRequest) -> dict[str, str]:
    harness = request.app.state.harness
    try:
        session = harness.create_session(payload.project_path, payload.session_id)
    except SessionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"session_id": session["session_id"], "project_path": session["project_path"]}


@router.post("/ask", response_model=AskResponse, summary="向技能运行时提问")
def ask_question(request: Request, payload: AskRequest) -> AskResponse:
    harness = request.app.state.harness
    try:
        result = harness.ask(payload.session_id, payload.question, engine=payload.engine)
    except SessionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not payload.trace:
        result = {**result, "agent_trace": []}
    return AskResponse(**result)


@router.post("/patch/apply", summary="应用已审查补丁（只接受服务器保存的 patch_id）")
def apply_patch(request: Request, payload: PatchActionRequest) -> dict[str, Any]:
    try:
        return request.app.state.harness.apply_pending_patch(payload.session_id, patch_id=payload.patch_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/patch/discard", summary="丢弃当前候选改动，保留执行记录")
def discard_patch(request: Request, payload: PatchActionRequest) -> dict[str, Any]:
    try:
        return request.app.state.harness.discard_pending_patch(payload.session_id, payload.patch_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/project/index", response_model=ProjectIndexResponse, summary="生成项目索引")
def project_index(request: Request, project_path: str) -> ProjectIndexResponse:
    try:
        root = Path(project_path).resolve()
        if not root.is_dir():
            raise ValueError("项目路径不存在")
        index = build_project_index(str(root))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return ProjectIndexResponse(project_path=index["root"], count=index["count"], files=index["files"])
