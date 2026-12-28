"""Operations graph state and structured model outputs.

The state holds IDs and what the next step needs. PostgreSQL holds the records.
"""

from __future__ import annotations

import operator
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict


class OperationsInput(TypedDict):
    ticket_id: str
    run_id: str


class OperationsState(TypedDict, total=False):
    ticket_id: str
    run_id: str
    decision: str  # ask | propose | escalate
    findings: str
    question: str
    action_type: str
    problem_summary: str
    reason: str
    question_id: str
    questions_asked: int
    proposals_made: int
    proposal_id: str
    approval: str  # approved | rejected | changes_requested | invalid
    risk_blocked: bool
    execution_id: str
    verified: bool
    escalation_reason: str
    # Facts for the next investigation: answers, approver comments, failed attempts.
    notes: Annotated[list[str], operator.add]


ActionType = Literal[
    "vpn_session_reset",
    "account_unlock",
    "printer_service_restart",
    "password_reset_request",
    "app_health_check",
    "none",
]


class Investigation(BaseModel):
    """What the ticket tells us and what should happen next."""

    model_config = ConfigDict(extra="forbid")
    findings: str = Field(
        description="Short summary of what the ticket and answers say. No claims about systems "
        "that nobody has checked."
    )
    next_step: Literal["ask", "propose", "escalate"] = Field(
        description="'ask' if one missing fact decides what to do, 'propose' if a listed action "
        "fits, 'escalate' if no listed action fits."
    )
    question: str = Field(description="One clear question for the requester, or empty.")
    recommended_priority: Literal["P1", "P2", "P3", "P4"]


class Proposal(BaseModel):
    """The action to put to an administrator."""

    model_config = ConfigDict(extra="forbid")
    action_type: ActionType = Field(description="One of the listed actions, or 'none'.")
    problem_summary: str = Field(description="The problem in one or two sentences.")
    reason: str = Field(description="Why this action fits what the ticket says.")
