"""Read-only Server-Sent Events transport for persisted repair tasks.

The SSE layer is deliberately *not* a recovery mechanism.  ``Last-Event-ID``
replays database events after a browser reconnect; it never claims a task,
resumes a model/tool checkpoint or writes task state.  Agent task recovery
remains the explicit worker-level operation documented in ``TaskManager``.

Each database ``Event.sequence`` is emitted as the SSE ``id``.  ``end`` is a
transport control event without an id, so a client that reconnects still sends
the last real event sequence and cannot mistake stream closure for progress.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Mapping

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from ..persistence.redaction import redact_sensitive
from ..persistence.repository import TERMINAL_STATUSES, TaskNotFound, TaskRepository


EVENT_TYPES = ("trace", "status", "approval", "error", "end")
STREAM_TERMINAL_STATUSES = frozenset(set(TERMINAL_STATUSES) | {"inconsistent"})
STATUS_EVENT_KINDS = frozenset({
    "task_submitted", "run_started", "run_finished", "task_recovered",
    "task_cancelled", "cancel_requested", "task_resumed",
})
ERROR_STATUSES = frozenset({
    "failed", "timed_out", "blocked", "budget_exhausted", "interrupted",
    "inconsistent",
})
_MAX_BATCH = 1000


def parse_last_event_id(value: str | None) -> int | None:
    """Parse the browser-reserved reconnect cursor.

    ``None`` means no header (start from the route's explicit ``after``).
    Anything other than a non-negative decimal integer is rejected; silently
    treating malformed values as zero could replay an entire trace twice.
    """
    if value is None:
        return None
    text = value.strip()
    if not text or not text.isdecimal():
        raise ValueError("Last-Event-ID must be a non-negative integer")
    number = int(text)
    if number < 0:
        raise ValueError("Last-Event-ID must be a non-negative integer")
    return number


def classify_event(event: Mapping[str, Any]) -> str:
    """Map a persisted event to one of the public SSE event types."""
    kind = str(event.get("kind") or "trace")
    payload = event.get("payload")
    status = payload.get("status") if isinstance(payload, Mapping) else None
    if kind.startswith("approval_"):
        return "approval"
    if "error" in kind.casefold():
        return "error"
    if kind in {"run_finished", "task_recovered"} and status in ERROR_STATUSES:
        return "error"
    if kind in STATUS_EVENT_KINDS:
        return "status"
    return "trace"


def encode_sse(event_type: str, data: Mapping[str, Any],
               event_id: int | None = None) -> str:
    """Encode one SSE frame.

    Source code, tool output and model text may contain arbitrary bytes.  JSON
    escaping keeps each frame single-line and ``redact_sensitive`` is applied
    again at the transport boundary as defence in depth against a caller that
    wrote directly through the repository.
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported SSE event type: {event_type}")
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {int(event_id)}")
    lines.append(f"event: {event_type}")
    payload = json.dumps(redact_sensitive(data), ensure_ascii=False,
                         separators=(",", ":"), default=str)
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


async def task_event_stream(
    *,
    request: Request,
    repository: TaskRepository,
    task_id: str,
    after: int,
    poll_seconds: float,
    heartbeat_seconds: float,
) -> AsyncIterator[str]:
    """Yield persisted events, heartbeats and one terminal ``end`` frame."""
    cursor = max(0, int(after))
    last_write = time.monotonic()
    while True:
        if await request.is_disconnected():
            return
        try:
            events = await run_in_threadpool(
                repository.list_events, task_id, after=cursor, limit=_MAX_BATCH)
            task = await run_in_threadpool(repository.get_task, task_id)
        except TaskNotFound:
            yield encode_sse("error", {
                "task_id": task_id,
                "error": "Task no longer exists",
                "terminal": True,
            })
            return

        for event in events:
            cursor = max(cursor, int(event["sequence"]))
            yield encode_sse(classify_event(event), event, event_id=cursor)
        if events:
            last_write = time.monotonic()

        # Drain a large backlog before deciding that the task is terminal.
        if len(events) >= _MAX_BATCH:
            continue

        status = task["status"]
        if status in STREAM_TERMINAL_STATUSES:
            yield encode_sse("end", {
                "task_id": task_id,
                "status": status,
                "recovery_state": task.get("recovery_state"),
                "error": task.get("error"),
                "latest_sequence": cursor,
                "stream_end": True,
                "note": ("SSE transport closed after a terminal task state; "
                         "this is not an Agent checkpoint resume."),
            })
            return

        now = time.monotonic()
        if now - last_write >= heartbeat_seconds:
            yield ": keep-alive\n\n"
            last_write = now
        await asyncio.sleep(poll_seconds)
