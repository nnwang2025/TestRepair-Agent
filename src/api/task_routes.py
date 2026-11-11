"""FastAPI routes for durable asynchronous repair tasks.

Submission returns immediately after the database transaction; no model call
happens in the request.  Only the repository/worker can execute a claimed task.
Project paths are resolved by TaskManager against AGENT_PROJECT_ROOT.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..persistence.repository import (
    ProjectPathError, TaskConflict, TaskInconsistent, TaskNotFound,
    TaskRepository,
)
from ..runtime.task_manager import TaskManager
from .sse import parse_last_event_id, task_event_stream
from .task_schemas import (
    ApprovalActionResponse, ApprovalView, PatchDecisionRequest,
    PatchDiffResponse, ProjectListView, RejectRequest, TaskActionResponse,
    TaskAttemptsResponse, TaskCreateRequest, TaskCreateResponse,
    TaskDetailResponse, TaskListView, TaskProgressResponse, TaskTraceResponse,
)


router = APIRouter(prefix="/tasks", tags=["tasks"])


def _manager(request: Request) -> TaskManager:
    manager = getattr(request.app.state, "task_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="Task service is not initialized")
    return manager


def _repository(request: Request) -> TaskRepository:
    return _manager(request).repository


def _http_error(exc: Exception) -> HTTPException:
    # Routes catch every exception to translate repository errors; keep an
    # HTTPException raised by a helper (for example the 503 from _manager)
    # intact instead of remapping it to a generic 500.
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, TaskNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (TaskConflict, TaskInconsistent)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ProjectPathError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")


@router.post("", response_model=TaskCreateResponse, status_code=202,
             summary="提交后台修复任务；立即返回 task_id")
def create_task(request: Request, payload: TaskCreateRequest) -> TaskCreateResponse:
    try:
        task = _manager(request).submit_task(
            project_path=payload.project_path, objective=payload.objective,
            engine=payload.engine, repair_contract=payload.repair_contract,
            timeout_seconds=payload.timeout_seconds, task_id=payload.task_id,
            client_request_id=payload.client_request_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    return TaskCreateResponse(**task)


@router.get("", response_model=TaskListView, summary="列出任务")
def list_tasks(request: Request, status: str | None = Query(default=None),
               limit: int = Query(default=50, ge=1, le=200),
               offset: int = Query(default=0, ge=0)) -> TaskListView:
    try:
        return TaskListView(**_manager(request).list_tasks(
            status=status, limit=limit, offset=offset))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/projects", response_model=ProjectListView,
            summary="列出 AGENT_PROJECT_ROOT 下受控的 Python 项目候选")
def list_projects(request: Request,
                  limit: int = Query(default=200, ge=1, le=500)) -> ProjectListView:
    try:
        return ProjectListView(**_manager(request).list_projects(limit=limit))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}", response_model=TaskDetailResponse, summary="任务详情")
def task_detail(request: Request, task_id: str) -> TaskDetailResponse:
    try:
        return TaskDetailResponse(**_manager(request).task_detail(task_id))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}/progress", response_model=TaskProgressResponse,
            summary="任务进度与最近一次执行")
def task_progress(request: Request, task_id: str) -> TaskProgressResponse:
    try:
        return TaskProgressResponse(**_manager(request).progress(task_id))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}/attempts", response_model=TaskAttemptsResponse,
            summary="修复 Attempt 记录")
def task_attempts(request: Request, task_id: str) -> TaskAttemptsResponse:
    try:
        attempts = _repository(request).list_attempts(task_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    return TaskAttemptsResponse(task_id=task_id, attempts=attempts)


@router.get("/{task_id}/trace", response_model=TaskTraceResponse,
            summary="按顺序读取 Agent/Tool/验证 Trace 事件")
def task_trace(request: Request, task_id: str,
               after: int = Query(default=0, ge=0),
               before: int | None = Query(default=None, ge=1),
               limit: int = Query(default=200, ge=1, le=1000)) -> TaskTraceResponse:
    try:
        return TaskTraceResponse(**_manager(request).trace(
            task_id, after=after, limit=limit, before=before))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}/events/stream", response_class=StreamingResponse,
            summary="SSE 实时事件流；支持 Last-Event-ID 断线续传，只读")
def stream_task_events(request: Request, task_id: str,
                       after: int = Query(default=0, ge=0)) -> StreamingResponse:
    """Stream persisted events without claiming, resuming or mutating a task.

    A browser automatically sends ``Last-Event-ID`` when EventSource reconnects;
    that header takes precedence over the initial ``after`` query parameter.
    """
    manager = _manager(request)
    repository = manager.repository
    try:
        repository.get_task(task_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    try:
        header_cursor = parse_last_event_id(request.headers.get("last-event-id"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cursor = after if header_cursor is None else header_cursor
    settings = manager.settings
    poll_seconds = max(0.05, float(
        getattr(settings, "agent_sse_poll_seconds", 0.5)))
    heartbeat_seconds = max(0.05, float(
        getattr(settings, "agent_sse_heartbeat_seconds", 15.0)))
    stream = task_event_stream(
        request=request, repository=repository, task_id=task_id,
        after=cursor, poll_seconds=poll_seconds,
        heartbeat_seconds=heartbeat_seconds,
    )
    return StreamingResponse(
        stream, media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{task_id}/cancel", response_model=TaskActionResponse,
             summary="取消排队或运行中的任务")
def cancel_task(request: Request, task_id: str) -> TaskActionResponse:
    try:
        task = _manager(request).cancel_task(task_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    message = ("Cancelled before execution" if task["status"] == "cancelled"
               else "Cancellation requested; the worker stops at its next safe boundary")
    return TaskActionResponse(task=task, message=message)


@router.post("/{task_id}/resume", response_model=TaskActionResponse,
             summary="对可安全重试的中断任务重新入队")
def resume_task(request: Request, task_id: str) -> TaskActionResponse:
    try:
        task = _manager(request).resume_task(task_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    return TaskActionResponse(
        task=task,
        message="Requeued for a safe full re-execution; no model checkpoint is resumed")


@router.get("/{task_id}/diff", response_model=PatchDiffResponse,
            summary="查看候选补丁 diff")
def task_diff(request: Request, task_id: str,
              patch_id: str | None = Query(default=None)) -> PatchDiffResponse:
    try:
        return PatchDiffResponse(**_manager(request).patch_diff(task_id, patch_id))
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}/approval", response_model=ApprovalView,
            summary="查看待人工决定的补丁")
def get_approval(request: Request, task_id: str,
                 patch_id: str | None = Query(default=None)) -> ApprovalView:
    try:
        approval = _manager(request).get_approval(task_id, patch_id)
        if approval is None:
            raise TaskNotFound("Task has no candidate patch")
    except Exception as exc:
        raise _http_error(exc) from exc
    return ApprovalView(**approval)


@router.post("/{task_id}/approval/approve", response_model=ApprovalView,
             summary="人工批准补丁（尚不写入项目）")
def approve_patch(request: Request, task_id: str,
                  payload: PatchDecisionRequest) -> ApprovalView:
    try:
        approval = _manager(request).approve_task(task_id, payload.patch_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    return ApprovalView(**approval)


@router.post("/{task_id}/approval/reject", response_model=ApprovalView,
             summary="人工拒绝补丁")
def reject_patch(request: Request, task_id: str, payload: RejectRequest) -> ApprovalView:
    try:
        approval = _manager(request).reject_task(
            task_id, payload.patch_id, reason=payload.reason)
    except Exception as exc:
        raise _http_error(exc) from exc
    return ApprovalView(**approval)


@router.post("/{task_id}/approval/apply", response_model=ApprovalActionResponse,
             summary="人工应用补丁；重复应用会被识别且不会重复写入")
def apply_patch(request: Request, task_id: str,
                payload: PatchDecisionRequest) -> ApprovalActionResponse:
    try:
        approval = _manager(request).apply_task(task_id, payload.patch_id)
    except Exception as exc:
        raise _http_error(exc) from exc
    return ApprovalActionResponse(**approval)
