"""What people can do to a workflow: start it, answer it, decide on it, retry or stop it.

Each call only writes to PostgreSQL and flags the run. The worker does the rest, so a
request never waits for the agent and nothing is lost if the server stops.
Lock order everywhere: ticket, then run.
"""

from __future__ import annotations

import uuid

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, aliased

from it_copilot.core import security
from it_copilot.operations.models import (
    ACTIVE_WORKFLOWS,
    ActionApproval,
    ActionProposal,
    AdminUser,
    OperationsRun,
    Ticket,
    TicketMessage,
    utcnow,
)
from it_copilot.services import ticket_service
from it_copilot.services.ticket_service import ServiceError

BUSY_STATUSES = ("approved", "executing", "verifying")


def _conflict(message: str) -> ServiceError:
    return ServiceError(409, "conflict", message)


def latest_run(
    session: Session, ticket_id: uuid.UUID, *, lock: bool = False
) -> OperationsRun | None:
    query = (
        select(OperationsRun)
        .where(OperationsRun.ticket_id == ticket_id)
        .order_by(OperationsRun.started_at.desc())
        .limit(1)
    )
    return session.scalar(query.with_for_update() if lock else query)


def _wake(run: OperationsRun) -> None:
    run.needs_work = True
    run.next_attempt_at = utcnow()


def start_run(
    session: Session, ticket: Ticket, *, correlation_id: str, admin_id: uuid.UUID | None = None
) -> OperationsRun:
    """The ticket must be locked. A ticket has at most one active run (also a unique index)."""
    if ticket.status in ("resolved", "cancelled"):
        raise _conflict("This ticket is closed. Reopen it first.")
    current = latest_run(session, ticket.id)
    if current and current.workflow_status in ACTIVE_WORKFLOWS:
        raise _conflict("The agent is already working on this ticket.")
    run_id = uuid.uuid4()
    run = OperationsRun(
        id=run_id,
        ticket_id=ticket.id,
        graph_thread_id=f"ticket-{run_id}",
        correlation_id=correlation_id,
    )
    session.add(run)
    session.flush()
    ticket_service.record_activity(
        session, "agent_started", admin_id=admin_id, ticket_id=ticket.id, run_id=str(run_id)
    )
    return run


def pending_question(session: Session, run: OperationsRun | None) -> TicketMessage | None:
    if run is None or run.workflow_status not in ACTIVE_WORKFLOWS:
        return None
    reply = aliased(TicketMessage)
    row = session.execute(
        select(TicketMessage, exists().where(reply.in_reply_to == TicketMessage.id))
        .where(TicketMessage.operations_run_id == run.id, TicketMessage.message_type == "question")
        .order_by(TicketMessage.created_at.desc())
        .limit(1)
    ).first()
    return row[0] if row and not row[1] else None


def answer_question(
    session: Session,
    ticket: Ticket,
    *,
    question_id: uuid.UUID,
    answer: str,
    admin_id: uuid.UUID | None,
) -> TicketMessage:
    run = latest_run(session, ticket.id, lock=True)
    question = pending_question(session, run)
    if run is None or question is None or question.id != question_id:
        raise _conflict("This question is no longer waiting for an answer.")
    message = ticket_service.add_message(
        session,
        ticket,
        sender_type="staff" if admin_id else "requester",
        sender_id=admin_id,
        message_type="answer",
        message=answer,
        run_id=run.id,
        in_reply_to=question.id,
    )
    ticket_service.record_activity(
        session, "question_answered", admin_id=admin_id, ticket_id=ticket.id
    )
    _wake(run)
    return message


def decide(
    session: Session,
    ticket: Ticket,
    admin: AdminUser,
    *,
    proposal_id: uuid.UUID,
    proposal_version: int,
    decision: str,
    comments: str | None,
) -> ActionApproval:
    """Record a decision on exactly the proposal version the administrator was shown."""
    run = latest_run(session, ticket.id, lock=True)
    proposal = session.get(ActionProposal, proposal_id, with_for_update=True)
    if (
        run is None
        or run.workflow_status not in ACTIVE_WORKFLOWS
        or proposal is None
        or proposal.operations_run_id != run.id
        or proposal.approval_status != "pending"
        or proposal.proposal_version != proposal_version
    ):
        raise _conflict("This proposal is no longer waiting for a decision.")
    if not security.has_permission(admin.role, proposal.required_permission):
        raise ServiceError(
            403, "forbidden", f"Your role cannot decide on {proposal.risk_level} risk actions."
        )
    approval = ActionApproval(
        proposal_id=proposal.id,
        admin_id=admin.id,
        decision=decision,
        comments=comments,
        approved_proposal_version=proposal.proposal_version,
    )
    session.add(approval)
    proposal.approval_status = decision
    ticket_service.record_activity(
        session,
        f"proposal_{decision}",
        admin_id=admin.id,
        ticket_id=ticket.id,
        proposal_id=str(proposal.id),
        proposal_version=proposal.proposal_version,
        action_type=proposal.action_type,
        risk_level=proposal.risk_level,
    )
    _wake(run)
    return approval


def resume_run(session: Session, ticket: Ticket, admin_id: uuid.UUID) -> OperationsRun:
    """Try a failed or backing-off run again from its last checkpoint."""
    run = latest_run(session, ticket.id, lock=True)
    if run is None or not (
        run.workflow_status == "failed" or (run.workflow_status == "queued" and run.needs_work)
    ):
        raise _conflict("There is no stopped workflow to resume.")
    if run.workflow_status == "failed":
        ticket_service.set_status(session, ticket, "investigating")
    run.workflow_status = "queued"
    run.completed_at = None
    run.error_message = None
    run.attempts = 0
    _wake(run)
    ticket_service.record_activity(
        session, "workflow_resumed", admin_id=admin_id, ticket_id=ticket.id
    )
    return run


def stop_run(session: Session, ticket: Ticket) -> None:
    """Cancel the active run because a person took over. Never while an action is running."""
    if ticket.status in BUSY_STATUSES:
        raise _conflict("An approved action is in progress. Wait for it to finish.")
    run = latest_run(session, ticket.id, lock=True)
    if run is None or run.workflow_status not in ACTIVE_WORKFLOWS:
        return
    proposal = session.scalar(
        select(ActionProposal)
        .where(ActionProposal.operations_run_id == run.id)
        .order_by(ActionProposal.proposal_version.desc())
        .limit(1)
    )
    if proposal and ticket.status == "awaiting_approval":
        if proposal.approval_status == "approved":
            raise _conflict("An approved action is about to run. Wait for it to finish.")
        if proposal.approval_status == "pending":
            proposal.approval_status = "withdrawn"
    run.workflow_status = "cancelled"
    run.needs_work = False
    run.completed_at = utcnow()
