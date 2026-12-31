"""Request and response bodies for the operations, admin and login endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

T = TypeVar("T")
Priority = Literal["P1", "P2", "P3", "P4"]
Role = Literal["admin", "it_support", "approver", "viewer"]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    ),
]
Password = Annotated[str, StringConstraints(min_length=12, max_length=256)]


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------- requests


class LoginIn(BaseModel):
    email: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class SignUpIn(BaseModel):
    email: Email
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    password: Annotated[str, StringConstraints(min_length=12, max_length=128)]


class CodeIn(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{4,10}$")]


class TicketPatch(BaseModel):
    """Only the fields that are sent are changed."""

    model_config = ConfigDict(extra="forbid")
    title: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
        | None
    ) = None
    category: str | None = None
    priority: Priority | None = None
    department: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = (
        None
    )
    assigned_admin_id: uuid.UUID | None = None
    # The other statuses belong to the workflow and cannot be set by hand.
    status: Literal["open", "resolved", "escalated", "cancelled"] | None = None
    resolution: LongText | None = None


class TicketKey(BaseModel):
    id: uuid.UUID
    token: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class MyTicketsIn(BaseModel):
    """The tickets one browser holds access codes for. Sent in the body, never in the URL."""

    tickets: Annotated[list[TicketKey], Field(max_length=50)]


class MessageIn(BaseModel):
    message: LongText
    is_internal: bool = False


class AnswerIn(BaseModel):
    question_id: uuid.UUID
    answer: LongText


class DecisionIn(BaseModel):
    """Names the exact proposal version that was reviewed."""

    proposal_id: uuid.UUID
    proposal_version: Annotated[int, Field(ge=1)]
    comments: LongText | None = None


class RejectIn(DecisionIn):
    comments: LongText  # a reason is required
    request_changes: bool = False


class UserIn(BaseModel):
    email: Email
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    role: Role
    password: Password


class UserPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role | None = None
    is_active: bool | None = None
    password: Password | None = None


# ---------------------------------------------------------------- responses


class UserOut(Out):
    id: uuid.UUID
    email: str
    name: str
    role: str
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None


class SessionOut(BaseModel):
    user: UserOut
    permissions: list[str]
    csrf_token: str


class WebsiteAccount(BaseModel):
    email: str
    name: str
    email_verified: bool


class AccountOut(BaseModel):
    required: bool
    account: WebsiteAccount | None = None
    staff: SessionOut | None = None  # only for a verified email that belongs to active staff


class SlaOut(BaseModel):
    status: str
    deadline: datetime
    response_deadline: datetime
    response_breached: bool
    remaining_seconds: int
    elapsed_seconds: int
    paused_seconds: int
    target_seconds: int


class TicketOut(Out):
    id: uuid.UUID
    ticket_number: str
    title: str
    category: str
    priority: str
    recommended_priority: str | None
    status: str
    agent_status: str | None = None
    requester_name: str
    requester_email: str | None
    department: str | None
    assigned_admin_id: uuid.UUID | None
    assigned_admin_name: str | None = None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    sla: SlaOut


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class MessageOut(Out):
    id: uuid.UUID
    sender_type: str
    sender_name: str | None = None
    message_type: str
    message: str
    is_internal: bool
    in_reply_to: uuid.UUID | None
    created_at: datetime


class MyTicketOut(Out):
    id: uuid.UUID
    title: str
    status: str
    closed_at: datetime | None


class ConversationOut(BaseModel):
    """What the requester may see, and what staff see plus internal messages."""

    ticket_number: str
    title: str
    status: str
    priority: str
    created_at: datetime
    closed_at: datetime | None
    resolution: str | None
    pending_question_id: uuid.UUID | None
    messages: list[MessageOut]


class RunOut(Out):
    id: uuid.UUID
    workflow_status: str
    current_step: str | None
    step_history: list[dict[str, Any]]
    started_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    error_message: str | None
    attempts: int
    recoveries: int
    next_attempt_at: datetime


class RunListItem(RunOut):
    ticket_id: uuid.UUID
    ticket_number: str
    ticket_title: str
    ticket_status: str


class ApprovalOut(Out):
    admin_name: str
    decision: str
    comments: str | None
    approved_proposal_version: int
    created_at: datetime


class ExecutionOut(Out):
    id: uuid.UUID
    execution_status: str
    started_at: datetime
    completed_at: datetime | None
    result_json: dict[str, Any] | None
    error_message: str | None
    history: list[dict[str, Any]]
    verification_status: str | None = None
    verification_details: dict[str, Any] | None = None


class ProposalOut(Out):
    id: uuid.UUID
    ticket_id: uuid.UUID
    proposal_version: int
    action_type: str
    target: str
    problem_summary: str
    findings: str
    action_description: str
    reason: str
    expected_result: str
    impact: str
    verification_plan: str
    risk_level: str
    risk_reason: str
    required_permission: str
    approval_required: bool = True
    approval_status: str
    created_at: datetime
    approval: ApprovalOut | None = None
    execution: ExecutionOut | None = None


class ApprovalQueueItem(ProposalOut):
    ticket_number: str
    ticket_title: str


class ExecutionListItem(ExecutionOut):
    ticket_id: uuid.UUID
    ticket_number: str
    action_type: str


class OperationsOut(BaseModel):
    run: RunOut | None
    pending_question: MessageOut | None
    pending_proposal: ProposalOut | None


class ActivityOut(Out):
    id: uuid.UUID
    activity_type: str
    details: dict[str, Any]
    admin_name: str | None = None
    ticket_id: uuid.UUID | None
    ticket_number: str | None = None
    created_at: datetime


class TicketDetail(TicketOut):
    description: str
    resolution: str | None
    durations: dict[str, int | None]
    messages: list[MessageOut]
    operations: OperationsOut
    proposals: list[ProposalOut]
    activity: list[ActivityOut]


class Count(BaseModel):
    key: str
    count: int


class OverviewOut(BaseModel):
    totals: dict[str, int]
    average_first_response_seconds: float | None
    average_resolution_seconds: float | None
    execution_success_rate: float | None
    executions_finished: int
    volume: list[Count]
    by_category: list[Count]
    by_priority: list[Count]
    by_status: list[Count]


class SlaPolicy(BaseModel):
    priority: str
    response_minutes: int
    resolution_minutes: int


class SettingsOut(BaseModel):
    categories: list[str]
    sla_policies: list[SlaPolicy]
    at_risk_percent: int
    pause_for_requester: bool
    pause_for_approval: bool
    simulated_actions_enabled: bool
    auto_start: bool
    actions: list[dict[str, str]]
