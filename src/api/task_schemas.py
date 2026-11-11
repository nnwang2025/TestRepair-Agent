"""Request and response models for the asynchronous task API."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


Engine = Literal["auto", "multiagent", "autonomous", "legacy"]


class TaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_path: str = Field(..., min_length=1, max_length=4096,
                              description="Path relative to AGENT_PROJECT_ROOT (or an absolute path inside it).")
    objective: str = Field(..., min_length=1, max_length=30000)
    engine: Engine | None = Field(default=None, description="Defaults to AGENT_ENGINE.")
    repair_contract: dict[str, Any] | None = Field(
        default=None, description="Trusted RepairContract mapping; requires multiagent.")
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    task_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128,
                                          description="Idempotency key; repeating it returns the original task.")


class TaskSummaryResponse(BaseModel):
    task_id: str
    project_id: str
    project_path: str
    objective: str
    engine: str
    status: str
    recovery_state: str
    error: str | None = None
    cancel_requested: bool = False
    project_revision: str
    progress: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class TaskCreateResponse(TaskSummaryResponse):
    reused: bool = False


class TaskListView(BaseModel):
    items: list[TaskSummaryResponse]
    total: int
    limit: int
    offset: int


class ProjectView(BaseModel):
    path: str = Field(..., description="Path relative to AGENT_PROJECT_ROOT; never an absolute host path.")
    name: str
    project_id: str
    python_file_count: int = 0
    test_file_count: int = 0
    has_tests: bool = False
    markers: list[str] = Field(default_factory=list)


class ProjectListView(BaseModel):
    root_name: str
    items: list[ProjectView]
    total: int
    truncated: bool = False


class TaskRunView(BaseModel):
    run_id: str
    task_id: str
    status: str
    termination_reason: str | None = None
    error: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)
    candidate_revision: str | None = None
    project_revision: str
    worker_id: str
    started_at: str
    finished_at: str | None = None


class AttemptView(BaseModel):
    attempt_id: str
    task_id: str
    run_id: str
    diagnosis_id: str | None = None
    candidate_revision: str | None = None
    status: str
    edits: list[Any] = Field(default_factory=list)
    test_result: dict[str, Any] = Field(default_factory=dict)
    failure_reason: str | None = None
    checkpoint_id: str | None = None
    checkpoint_revision: str | None = None
    patch_digest: str | None = None
    diff: str = ""
    started_at: str | None = None
    ended_at: str | None = None


class TaskEventView(BaseModel):
    sequence: int
    task_id: str
    run_id: str | None = None
    kind: str
    role: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    revision: str | None = None
    created_at: str


class TaskTraceResponse(BaseModel):
    task_id: str
    events: list[TaskEventView]
    next_after: int
    next_before: int | None = None


class TaskAttemptsResponse(BaseModel):
    task_id: str
    attempts: list[AttemptView]


class ApprovalView(BaseModel):
    approval_id: int
    task_id: str
    run_id: str
    patch_id: str
    status: str
    reviewer_verdict: str | None = None
    verification: dict[str, Any] = Field(default_factory=dict)
    candidate_revision: str
    source_fingerprints: dict[str, str] = Field(default_factory=dict)
    patch_digest: str | None = None
    reason: str | None = None
    files: list[str | None] = Field(default_factory=list)
    diff: str = ""
    created_at: str
    updated_at: str
    decided_at: str | None = None
    applied_at: str | None = None
    apply_result: dict[str, Any] = Field(default_factory=dict)
    already_applied: bool | None = None


class TaskDetailResponse(TaskSummaryResponse):
    contract: dict[str, Any] | None = None
    latest_run: TaskRunView | None = None
    approvals: list[ApprovalView] = Field(default_factory=list)
    attempts: list[AttemptView] = Field(default_factory=list)
    needs_attention: str | None = None


class TaskProgressResponse(BaseModel):
    task_id: str
    status: str
    recovery_state: str
    error: str | None = None
    progress: dict[str, Any] = Field(default_factory=dict)
    run: TaskRunView | None = None
    attempt_count: int = 0
    latest_attempt: AttemptView | None = None
    latest_event_sequence: int = 0
    updated_at: str


class PatchDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patch_id: str = Field(..., min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=4000)


class RejectRequest(PatchDecisionRequest):
    reason: str | None = Field(default=None, max_length=4000)


class ApprovalActionResponse(ApprovalView):
    already_applied: bool = False


class PatchDiffResponse(BaseModel):
    task_id: str
    patch_id: str
    status: str
    files: list[str | None] = Field(default_factory=list)
    diff: str
    candidate_revision: str
    patch_digest: str | None = None
    source_fingerprints: dict[str, str] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)


class TaskActionResponse(BaseModel):
    task: TaskSummaryResponse
    message: str
