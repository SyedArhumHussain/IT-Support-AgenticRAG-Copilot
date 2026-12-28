"""Database tables for tickets and the operations agent, all in the `it_ops` schema."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA = "it_ops"

PRIORITIES = ("P1", "P2", "P3", "P4")
TICKET_STATUSES = (
    "open",
    "investigating",
    "awaiting_requester",
    "awaiting_approval",
    "approved",
    "executing",
    "verifying",
    "resolved",
    "escalated",
    "rejected",
    "failed",
    "cancelled",
)
CLOSED_STATUSES = ("resolved", "cancelled")
WORKFLOW_STATUSES = (
    "queued",
    "running",
    "waiting_requester",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
)
ACTIVE_WORKFLOWS = ("queued", "running", "waiting_requester", "waiting_approval")
APPROVAL_STATUSES = ("pending", "approved", "rejected", "changes_requested", "blocked", "withdrawn")
EXECUTION_STATUSES = ("dispatching", "succeeded", "failed", "uncertain")
RISK_LEVELS = ("low", "medium", "high", "critical")
ROLES = ("admin", "it_support", "approver", "viewer")


def utcnow() -> datetime:
    return datetime.now(UTC)


def _one_of(column: str, values: tuple[str, ...]) -> CheckConstraint:
    allowed = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=f"{column}_valid")


class Base(DeclarativeBase):
    metadata = MetaData(
        schema=SCHEMA,
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        },
    )
    type_annotation_map = {datetime: DateTime(timezone=True), dict[str, Any]: JSONB}


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


class AdminUser(Base):
    __tablename__ = "admin_users"
    __table_args__ = (_one_of("role", ROLES),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(254), unique=True)  # stored lowercase
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20))
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_login_at: Mapped[datetime | None]


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(AdminUser.id, ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]


class TicketCounter(Base):
    """Last ticket number issued per year. Updated atomically, so numbers never repeat."""

    __tablename__ = "ticket_counters"

    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_value: Mapped[int] = mapped_column(BigInteger)


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        _one_of("priority", PRIORITIES),
        _one_of("status", TICKET_STATUSES),
        Index("ix_tickets_status_created_at", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_number: Mapped[str] = mapped_column(String(20), unique=True)
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(80), index=True)
    priority: Mapped[str] = mapped_column(String(2), index=True)
    recommended_priority: Mapped[str | None] = mapped_column(String(2))  # agent suggestion only
    status: Mapped[str] = mapped_column(String(20), default="open")
    requester_name: Mapped[str] = mapped_column(String(130))
    requester_email: Mapped[str | None] = mapped_column(String(254))
    department: Mapped[str | None] = mapped_column(String(80))
    access_token_hash: Mapped[str] = mapped_column(String(64))  # lets the requester reply
    assigned_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(AdminUser.id), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    first_response_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]  # resolved or cancelled: the SLA clock stops here
    resolution: Mapped[str | None] = mapped_column(Text)
    response_deadline: Mapped[datetime]
    sla_deadline: Mapped[datetime] = mapped_column(index=True)
    sla_target_seconds: Mapped[int] = mapped_column(Integer)
    sla_paused_since: Mapped[datetime | None]
    sla_paused_seconds: Mapped[int] = mapped_column(Integer, default=0)


class OperationsRun(Base):
    """One agent run on a ticket. Also the worker's queue: `needs_work` plus a lease."""

    __tablename__ = "operations_runs"
    __table_args__ = (
        _one_of("workflow_status", WORKFLOW_STATUSES),
        Index(
            "uq_operations_runs_one_active",
            "ticket_id",
            unique=True,
            postgresql_where=text(
                "workflow_status IN ('queued','running','waiting_requester','waiting_approval')"
            ),
        ),
        Index("ix_operations_runs_queue", "next_attempt_at", postgresql_where=text("needs_work")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id), index=True)
    graph_thread_id: Mapped[str] = mapped_column(String(64), unique=True)
    correlation_id: Mapped[str] = mapped_column(String(64))
    workflow_status: Mapped[str] = mapped_column(String(20), default="queued")
    current_step: Mapped[str | None] = mapped_column(String(40))
    # [{"step", "started_at", "duration_ms"}]: evidence for the dashboard's stage display.
    step_history: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None]
    error_message: Mapped[str | None] = mapped_column(Text)
    needs_work: Mapped[bool] = mapped_column(Boolean, default=True)
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    recoveries: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(80))
    lease_expires_at: Mapped[datetime | None]


class TicketMessage(Base):
    __tablename__ = "ticket_messages"
    __table_args__ = (
        _one_of("sender_type", ("requester", "staff", "agent", "system")),
        _one_of("message_type", ("question", "answer", "investigation", "reply", "note", "status")),
        # A question can be answered once, even if two people reply together.
        Index(
            "uq_ticket_messages_one_answer",
            "in_reply_to",
            unique=True,
            postgresql_where=text("in_reply_to IS NOT NULL"),
        ),
        Index("ix_ticket_messages_ticket_id_created_at", "ticket_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id))
    operations_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(OperationsRun.id), index=True
    )
    sender_type: Mapped[str] = mapped_column(String(12))
    sender_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey(AdminUser.id))
    message_type: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False)  # hidden from requester
    in_reply_to: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("it_ops.ticket_messages.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ActionProposal(Base):
    __tablename__ = "action_proposals"
    __table_args__ = (
        UniqueConstraint("operations_run_id", "proposal_version"),
        _one_of("risk_level", RISK_LEVELS),
        _one_of("approval_status", APPROVAL_STATUSES),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id), index=True)
    operations_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(OperationsRun.id))
    proposal_version: Mapped[int] = mapped_column(Integer)
    action_type: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(254))
    problem_summary: Mapped[str] = mapped_column(Text)
    findings: Mapped[str] = mapped_column(Text)
    action_description: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    expected_result: Mapped[str] = mapped_column(Text)
    impact: Mapped[str] = mapped_column(Text)
    verification_plan: Mapped[str] = mapped_column(Text)
    risk_level: Mapped[str] = mapped_column(String(10))
    risk_reason: Mapped[str] = mapped_column(Text)
    required_permission: Mapped[str] = mapped_column(String(30))
    approval_status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ActionApproval(Base):
    __tablename__ = "action_approvals"
    __table_args__ = (_one_of("decision", ("approved", "rejected", "changes_requested")),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    proposal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(ActionProposal.id), unique=True)
    admin_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(AdminUser.id), index=True)
    decision: Mapped[str] = mapped_column(String(20))
    comments: Mapped[str | None] = mapped_column(Text)
    approved_proposal_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ActionExecution(Base):
    """The execution ledger. The unique key is what stops an action running twice."""

    __tablename__ = "action_executions"
    __table_args__ = (_one_of("execution_status", EXECUTION_STATUSES),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id), index=True)
    proposal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(ActionProposal.id), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)
    execution_status: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    completed_at: Mapped[datetime | None]
    result_json: Mapped[dict[str, Any] | None]
    error_message: Mapped[str | None] = mapped_column(Text)
    # [{"at", "event", "detail"}]: claims, dispatches, reconciliations.
    history: Mapped[list[Any]] = mapped_column(JSONB, default=list)


class VerificationResult(Base):
    __tablename__ = "verification_results"
    __table_args__ = (_one_of("verification_status", ("passed", "failed")),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id), index=True)
    execution_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(ActionExecution.id), unique=True)
    verification_status: Mapped[str] = mapped_column(String(10))
    verification_details: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AdminActivity(Base):
    """Append-only history. `admin_id` is empty for things the agent or requester did."""

    __tablename__ = "admin_activity"

    id: Mapped[uuid.UUID] = _uuid_pk()
    admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey(AdminUser.id), index=True)
    ticket_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey(Ticket.id), index=True)
    activity_type: Mapped[str] = mapped_column(String(40))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class SlaEvent(Base):
    """Time spent in each ticket status. One open interval per ticket."""

    __tablename__ = "sla_events"
    __table_args__ = (
        Index(
            "uq_sla_events_one_open",
            "ticket_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(Ticket.id), index=True)
    event_type: Mapped[str] = mapped_column(String(20))  # the ticket status
    clock_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    ended_at: Mapped[datetime | None]
    duration_seconds: Mapped[int | None] = mapped_column(Integer)


class SimulatedOperation(Base):
    """Stands in for the external system that simulated actions change.

    It keeps its own record per idempotency key, as a real target with idempotency
    support would, so recovery can ask it what happened.
    """

    __tablename__ = "simulated_operations"

    idempotency_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    action_type: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(254))
    outcome: Mapped[dict[str, Any]]
    request_count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
