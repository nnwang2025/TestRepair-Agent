"""SQLAlchemy models for the local single-worker task service.

The schema keeps task lifecycle, run snapshots, repair attempts, events and
human patch decisions in one SQLite database.  Timestamps are stored as UTC
ISO-8601 strings so a database remains readable without SQLAlchemy type
conversion.  Large payloads are JSON text; callers must redact credentials
before they reach this layer.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Base(DeclarativeBase):
    pass


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(128), index=True)
    project_path: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    engine: Mapped[str] = mapped_column(String(32), default="auto")
    contract_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    recovery_state: Mapped[str] = mapped_column(String(32), default="none")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=300)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_revision: Mapped[str] = mapped_column(String(64))
    progress_json: Mapped[str] = mapped_column(Text, default="{}")
    current_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recovery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Monotonic event ordering reserved with one atomic UPDATE per append.
    next_event_sequence: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(64), default=utcnow)
    updated_at: Mapped[str] = mapped_column(String(64), default=utcnow, onupdate=utcnow)

    runs: Mapped[list["Run"]] = relationship(back_populates="task", cascade="all, delete-orphan")
    events: Mapped[list["Event"]] = relationship(back_populates="task", cascade="all, delete-orphan")
    approvals: Mapped[list["Approval"]] = relationship(back_populates="task", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("client_request_id", name="uq_tasks_client_request_id"),
    )


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="running", index=True)
    termination_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    verification_json: Mapped[str] = mapped_column(Text, default="{}")
    candidate_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_revision: Mapped[str] = mapped_column(String(64))
    worker_id: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[str] = mapped_column(String(64), default=utcnow)
    finished_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    task: Mapped[Task] = relationship(back_populates="runs")


class Attempt(Base):
    __tablename__ = "attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    attempt_key: Mapped[str] = mapped_column(String(64))
    diagnosis_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="created")
    edits_json: Mapped[str] = mapped_column(Text, default="[]")
    test_result_json: Mapped[str] = mapped_column(Text, default="{}")
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    checkpoint_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    patch_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    diff: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ended_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("run_id", "attempt_key", name="uq_attempts_run_key"),
    )


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=True)
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(64))
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="events")

    __table_args__ = (
        UniqueConstraint("task_id", "sequence", name="uq_events_task_sequence"),
    )


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    patch_id: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    reviewer_verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    verification_json: Mapped[str] = mapped_column(Text, default="{}")
    patch_json: Mapped[str] = mapped_column(Text)
    candidate_revision: Mapped[str] = mapped_column(String(64))
    source_fingerprints_json: Mapped[str] = mapped_column(Text)
    patch_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), default=utcnow)
    updated_at: Mapped[str] = mapped_column(String(64), default=utcnow, onupdate=utcnow)
    decided_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    applied_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    apply_result_json: Mapped[str] = mapped_column(Text, default="{}")

    task: Mapped[Task] = relationship(back_populates="approvals")
