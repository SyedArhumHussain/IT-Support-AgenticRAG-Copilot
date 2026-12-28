"""Steps of the operations graph.

A step can run twice if the server stops before its checkpoint is saved. So every write uses
an ID derived from the run and the round: repeating a step finds the row already there.
Steps that wait for a person do nothing but wait: no side effects before `interrupt()`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from functools import wraps
from typing import Any

from langgraph.types import interrupt
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from it_copilot.core import config, database, security
from it_copilot.operations import prompts, tools
from it_copilot.operations.models import (
    ACTIVE_WORKFLOWS,
    ActionApproval,
    ActionExecution,
    ActionProposal,
    AdminUser,
    OperationsRun,
    Ticket,
    TicketMessage,
    utcnow,
)
from it_copilot.operations.observability import span
from it_copilot.operations.state import Investigation, OperationsState, Proposal
from it_copilot.rag.nodes import invoke_structured
from it_copilot.services import action_executor, ticket_service

Update = dict[str, Any]
MAX_HISTORY = 20  # earlier messages and actions shown to the model


class RunStopped(Exception):
    """The run was cancelled, or another worker owns it now."""


def _open(session: Session, state: OperationsState) -> tuple[OperationsRun, Ticket]:
    """Lock the ticket, then the run. Every writer uses this order, so they cannot deadlock."""
    ticket = ticket_service.lock_ticket(session, uuid.UUID(state["ticket_id"]))
    run = session.get_one(OperationsRun, uuid.UUID(state["run_id"]), with_for_update=True)
    if run.workflow_status not in ACTIVE_WORKFLOWS:
        raise RunStopped
    return run, ticket


def _fixed_id(state: OperationsState, name: str) -> uuid.UUID:
    return uuid.uuid5(uuid.UUID(state["run_id"]), name)


def step(function: Callable[[OperationsState], Update]) -> Callable[[OperationsState], Update]:
    """Record when a step starts and finishes, as evidence for the dashboard."""
    name = function.__name__

    @wraps(function)
    def run_step(state: OperationsState) -> Update:
        started: datetime = utcnow()
        with database.transaction() as session:
            run, _ = _open(session, state)
            run.current_step = name
        with span(name, run=state["run_id"], ticket=state["ticket_id"]):
            update = function(state)
        finished = utcnow()
        with database.transaction() as session:
            run = session.get_one(OperationsRun, uuid.UUID(state["run_id"]), with_for_update=True)
            entry = {
                "step": name,
                "started_at": started.isoformat(),
                "duration_ms": int((finished - started).total_seconds() * 1000),
            }
            run.step_history = [*run.step_history, entry]
        return update

    return run_step


# ---------------------------------------------------------------- investigation


@step
def receive_ticket(state: OperationsState) -> Update:
    with database.transaction() as session:
        _open(session, state)  # fails early if the ticket or run is gone
    return {"questions_asked": 0, "proposals_made": 0, "notes": []}


def _history(session: Session, state: OperationsState, ticket: Ticket) -> list[str]:
    """What happened on this ticket outside this run's own notes, oldest first.

    Staff-only notes are left out, because the agent's questions are visible to the requester.
    """
    run_id = uuid.UUID(state["run_id"])
    entries: list[tuple[datetime, str]] = []
    messages = session.scalars(
        select(TicketMessage).where(
            TicketMessage.ticket_id == ticket.id,
            TicketMessage.is_internal.is_(False),
            TicketMessage.message_type.in_(("question", "answer", "reply")),
            TicketMessage.operations_run_id.is_distinct_from(run_id),
        )
    )
    for message in messages:
        entries.append(
            (message.created_at, f"Earlier {message.message_type}: {message.message[:1000]}")
        )
    executions = session.execute(
        select(ActionExecution, ActionProposal.action_type)
        .join(ActionProposal, ActionProposal.id == ActionExecution.proposal_id)
        .where(ActionExecution.ticket_id == ticket.id, ActionProposal.operations_run_id != run_id)
    )
    for execution, action_type in executions:
        entries.append(
            (
                execution.started_at,
                f"Earlier action {action_type}: {execution.execution_status}.",
            )
        )
    entries.sort(key=lambda entry: entry[0])
    return [text for _, text in entries[-MAX_HISTORY:]]


def _ask_model(schema: Any, system: str, state: OperationsState, **extra: str) -> Any:
    with database.transaction() as session:
        ticket = session.get_one(Ticket, uuid.UUID(state["ticket_id"]))
        history = _history(session, state, ticket)
    user = prompts.ticket_user(
        title=ticket.title,
        description=ticket.description,
        category=ticket.category,
        priority=ticket.priority,
        notes=[*history, *(state.get("notes") or [])],
        **extra,
    )
    model = config.get_settings().OPENAI_CHAT_MODEL
    with span("llm", "generation", schema=schema.__name__, model=model, run=state["run_id"]):
        return invoke_structured(schema, system, user)


@step
def investigate(state: OperationsState) -> Update:
    with database.transaction() as session:
        _, ticket = _open(session, state)
        ticket_service.set_status(session, ticket, "investigating")
    settings = config.get_settings()
    asked, proposed = state.get("questions_asked", 0), state.get("proposals_made", 0)
    result: Investigation | None = _ask_model(Investigation, prompts.INVESTIGATE_SYSTEM, state)

    if result is None:
        return {
            "decision": "escalate",
            "escalation_reason": "The agent could not produce a usable analysis.",
        }
    decision, reason = result.next_step, "None of the available actions fits this issue."
    if decision == "ask" and (asked >= settings.OPERATIONS_MAX_QUESTIONS or not result.question):
        decision, reason = "escalate", "The agent could not get the information it needs."
    elif decision == "propose" and proposed >= settings.OPERATIONS_MAX_PROPOSALS:
        decision, reason = "escalate", "Several proposals did not solve the issue."

    with database.transaction() as session:
        run, ticket = _open(session, state)
        ticket.recommended_priority = result.recommended_priority
        ticket_service.add_message(
            session,
            ticket,
            message_id=_fixed_id(state, f"investigation:{asked}:{proposed}"),
            sender_type="agent",
            message_type="investigation",
            message=result.findings,
            run_id=run.id,
            is_internal=True,
        )
    return {
        "decision": decision,
        "findings": result.findings,
        "question": result.question,
        "escalation_reason": reason,
    }


# ---------------------------------------------------------------- asking a person


@step
def request_information(state: OperationsState) -> Update:
    """Store the question. The next step waits for the answer."""
    number = state.get("questions_asked", 0) + 1
    with database.transaction() as session:
        run, ticket = _open(session, state)
        message = ticket_service.add_message(
            session,
            ticket,
            message_id=_fixed_id(state, f"question:{number}"),
            sender_type="agent",
            message_type="question",
            message=state["question"],
            run_id=run.id,
        )
        ticket_service.set_status(session, ticket, "awaiting_requester")
        return {"question_id": str(message.id), "questions_asked": number}


@step
def analyze_response(state: OperationsState) -> Update:
    """Wait for the answer, then add it to the notes. The text is read from the database."""
    answer_id = interrupt({"kind": "question", "id": state["question_id"]})
    with database.transaction() as session:
        question = session.get_one(TicketMessage, uuid.UUID(state["question_id"]))
        answer = session.get_one(TicketMessage, uuid.UUID(answer_id))
        if answer.in_reply_to != question.id:
            raise ValueError("The answer belongs to another question")
        return {"notes": [f"Question asked: {question.message}\nAnswer: {answer.message}"]}


# ---------------------------------------------------------------- proposing


@step
def propose_action(state: OperationsState) -> Update:
    result: Proposal | None = _ask_model(
        Proposal, prompts.PROPOSE_SYSTEM, state, findings=state.get("findings", "")
    )
    if result is None or tools.get_action(result.action_type) is None:
        return {
            "decision": "escalate",
            "escalation_reason": "None of the available actions fits this issue.",
        }
    return {
        "decision": "propose",
        "action_type": result.action_type,
        "problem_summary": result.problem_summary,
        "reason": result.reason,
    }


def _target(ticket: Ticket) -> str:
    """Actions apply to the requester. The model never chooses who or what is affected."""
    return ticket.requester_email or ticket.requester_name


@step
def risk_assessment(state: OperationsState) -> Update:
    """Rate the action with fixed rules and store the proposal."""
    action = tools.get_action(state["action_type"])
    if action is None:
        return {"risk_blocked": True, "escalation_reason": "Actions are switched off."}
    version = state.get("proposals_made", 0) + 1
    with database.transaction() as session:
        run, ticket = _open(session, state)
        risk = tools.assess_risk(
            action,
            priority=ticket.priority,
            category=ticket.category,
            unconfirmed_before=action_executor.has_unconfirmed_attempt(
                session, ticket.id, action.action_type
            ),
        )
        proposal_id = _fixed_id(state, f"proposal:{version}")
        session.execute(
            insert(ActionProposal)
            .values(
                id=proposal_id,
                ticket_id=ticket.id,
                operations_run_id=run.id,
                proposal_version=version,
                action_type=action.action_type,
                target=_target(ticket),
                problem_summary=state["problem_summary"],
                findings=state.get("findings", ""),
                action_description=f"{action.label} (simulated). {action.description}",
                reason=state["reason"],
                expected_result=action.expected_result,
                impact=action.impact,
                verification_plan=action.verification_plan,
                risk_level=risk.level,
                risk_reason=risk.reason,
                required_permission=risk.required_permission,
                approval_status="blocked" if risk.blocked else "pending",
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=[ActionProposal.id])
        )
        if not risk.blocked:
            ticket_service.set_status(session, ticket, "awaiting_approval")
    return {
        "proposal_id": str(proposal_id),
        "proposals_made": version,
        "risk_blocked": risk.blocked,
        "escalation_reason": "Policy blocks this action because its risk is critical.",
    }


@step
def human_approval(state: OperationsState) -> Update:
    """Wait for a decision. The resume value only wakes the graph: the decision is read from
    the database and its author's permission is checked again. Nothing is executed here."""
    interrupt({"kind": "approval", "id": state["proposal_id"]})
    with database.transaction() as session:
        _, ticket = _open(session, state)
        proposal = session.get_one(ActionProposal, uuid.UUID(state["proposal_id"]))
        approval = session.query(ActionApproval).filter_by(proposal_id=proposal.id).one()
        admin = session.get_one(AdminUser, approval.admin_id)
        allowed = admin.is_active and security.has_permission(
            admin.role, proposal.required_permission
        )
        if not allowed or approval.approved_proposal_version != proposal.proposal_version:
            return {
                "approval": "invalid",
                "escalation_reason": "The approval was not valid when the workflow resumed.",
            }
        comment = approval.comments or "no comment"
        if approval.decision == "approved":
            ticket_service.set_status(session, ticket, "approved")
        elif approval.decision == "rejected":
            ticket_service.set_status(session, ticket, "rejected")
        return {
            "approval": approval.decision,
            "notes": [
                f"An administrator marked the action {proposal.action_type} as "
                f"{approval.decision}: {comment}"
            ],
        }


# ---------------------------------------------------------------- executing


@step
def execute_action(state: OperationsState) -> Update:
    with database.transaction() as session:
        _, ticket = _open(session, state)
        ticket_service.set_status(session, ticket, "executing")
    try:
        with span("action", "tool", action=state["action_type"], run=state["run_id"]) as result:
            execution = action_executor.execute(uuid.UUID(state["proposal_id"]))
            result["execution_status"] = execution.execution_status
    except action_executor.NotAuthorized as exc:
        return {"execution_id": "", "escalation_reason": f"The action was not run. {exc}"}
    return {
        "execution_id": str(execution.id) if execution.execution_status != "uncertain" else "",
        "escalation_reason": execution.error_message or "",
    }


@step
def verify_result(state: OperationsState) -> Update:
    with database.transaction() as session:
        _, ticket = _open(session, state)
        ticket_service.set_status(session, ticket, "verifying")
    result = action_executor.verify(uuid.UUID(state["execution_id"]))
    if result.verification_status == "passed":
        return {"verified": True}
    reason = result.verification_details.get("reason") or (
        "The system was not in the expected state after the action."
    )
    return {
        "verified": False,
        "notes": [f"The action {state['action_type']} was tried and did not work. {reason}"],
        "escalation_reason": f"The last action did not pass its check. {reason}",
    }


# ---------------------------------------------------------------- endings


@step
def resolve(state: OperationsState) -> Update:
    action = tools.REGISTRY[state["action_type"]]
    text = f"{action.label} completed and passed its check. (Simulated action.)"
    with database.transaction() as session:
        run, ticket = _open(session, state)
        ticket_service.add_message(
            session,
            ticket,
            message_id=_fixed_id(state, "resolved"),
            sender_type="agent",
            message_type="status",
            message=text,
            run_id=run.id,
        )
        ticket_service.set_status(session, ticket, "resolved", resolution=text)
    return {}


@step
def escalate(state: OperationsState) -> Update:
    reason = state.get("escalation_reason") or "This issue needs a person."
    with database.transaction() as session:
        run, ticket = _open(session, state)
        ticket_service.add_message(
            session,
            ticket,
            message_id=_fixed_id(state, "escalated"),
            sender_type="agent",
            message_type="status",
            message=f"Escalated to the IT team. {reason}",
            run_id=run.id,
        )
        ticket_service.set_status(session, ticket, "escalated")
    return {}


# ---------------------------------------------------------------- routing


def after_investigate(state: OperationsState) -> str:
    return {"ask": "request_information", "propose": "propose_action"}.get(
        state["decision"], "escalate"
    )


def after_propose(state: OperationsState) -> str:
    return "risk_assessment" if state["decision"] == "propose" else "escalate"


def after_risk(state: OperationsState) -> str:
    return "escalate" if state["risk_blocked"] else "human_approval"


def after_approval(state: OperationsState) -> str:
    return {
        "approved": "execute_action",
        "changes_requested": "investigate",
        "rejected": "end",
    }.get(state["approval"], "escalate")


def after_execute(state: OperationsState) -> str:
    return "verify_result" if state["execution_id"] else "escalate"


def after_verify(state: OperationsState) -> str:
    if state["verified"]:
        return "resolve"
    if state["proposals_made"] >= config.get_settings().OPERATIONS_MAX_PROPOSALS:
        return "escalate"
    return "investigate"
