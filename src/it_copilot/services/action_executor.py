"""Runs approved actions through the execution ledger.

Order of events: claim in the ledger -> commit -> call the target -> commit the result.
If the process dies after the claim, the row stays `dispatching`. The next attempt then
asks the target what happened before it does anything (see `_settle`). The ledger alone
cannot give exactly-once effects; that needs the target to recognise the key too.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from it_copilot.core import database, security
from it_copilot.core.logging import get_logger
from it_copilot.operations import observability, tools
from it_copilot.operations.models import (
    ACTIVE_WORKFLOWS,
    ActionApproval,
    ActionExecution,
    ActionProposal,
    AdminUser,
    OperationsRun,
    Ticket,
    VerificationResult,
    utcnow,
)

log = get_logger(__name__)


class NotAuthorized(Exception):
    """The action failed a check and was not run."""


def idempotency_key(proposal: ActionProposal) -> str:
    return f"{proposal.id}:v{proposal.proposal_version}"


def has_unconfirmed_attempt(session: Session, ticket_id: uuid.UUID, action_type: str) -> bool:
    """Whether this action was sent for this ticket before and nobody knows if it ran."""
    found = session.scalar(
        select(ActionExecution.id)
        .join(ActionProposal, ActionProposal.id == ActionExecution.proposal_id)
        .where(
            ActionExecution.ticket_id == ticket_id,
            ActionExecution.execution_status == "uncertain",
            ActionProposal.action_type == action_type,
        )
        .limit(1)
    )
    return found is not None


def validate_authorization(session: Session, proposal: ActionProposal) -> tools.Action:
    """Every condition an action must meet, read fresh from the database."""
    action = tools.get_action(proposal.action_type)
    if action is None:
        raise NotAuthorized("This action is not available.")
    run = session.get_one(OperationsRun, proposal.operations_run_id)
    if run.workflow_status not in ACTIVE_WORKFLOWS:
        raise NotAuthorized("The workflow is no longer active.")
    ticket = session.get_one(Ticket, proposal.ticket_id)
    latest = session.scalar(
        select(ActionProposal.id)
        .where(ActionProposal.operations_run_id == run.id)
        .order_by(ActionProposal.proposal_version.desc())
        .limit(1)
    )
    if latest != proposal.id:
        raise NotAuthorized("A newer proposal replaced this one.")
    approval = session.scalar(
        select(ActionApproval).where(ActionApproval.proposal_id == proposal.id)
    )
    if (
        approval is None
        or approval.decision != "approved"
        or approval.approved_proposal_version != proposal.proposal_version
        or proposal.approval_status != "approved"
    ):
        raise NotAuthorized("The action has not been approved.")
    # The ticket may have changed since the approval, so the risk is worked out again.
    risk = tools.assess_risk(
        action,
        priority=ticket.priority,
        category=ticket.category,
        unconfirmed_before=has_unconfirmed_attempt(session, ticket.id, action.action_type),
    )
    approver = session.get_one(AdminUser, approval.admin_id)
    if risk.blocked:
        raise NotAuthorized("Policy blocks this action for this ticket.")
    if not approver.is_active or not security.has_permission(
        approver.role, risk.required_permission
    ):
        raise NotAuthorized("The approver is not allowed to approve this action.")
    return action


def _event(name: str, detail: str = "") -> dict[str, str]:
    return {"at": utcnow().isoformat(), "event": name, "detail": detail}


def _lock(session: Session, key: str) -> ActionExecution:
    return session.scalars(
        select(ActionExecution).where(ActionExecution.idempotency_key == key).with_for_update()
    ).one()


def _claim(proposal_id: uuid.UUID) -> bool:
    """Authorize and record the intent to run. Only one caller can ever get True."""
    with database.transaction() as session:
        proposal = session.get_one(ActionProposal, proposal_id)
        validate_authorization(session, proposal)
        claimed = session.scalar(
            insert(ActionExecution)
            .values(
                id=uuid.uuid4(),
                ticket_id=proposal.ticket_id,
                proposal_id=proposal.id,
                idempotency_key=idempotency_key(proposal),
                execution_status="dispatching",
                started_at=utcnow(),
                history=[_event("claimed")],
            )
            .on_conflict_do_nothing(index_elements=[ActionExecution.idempotency_key])
            .returning(ActionExecution.id)
        )
        return claimed is not None


def _finish(
    key: str, status: str, event: str, *, result: Any = None, error: str | None = None
) -> ActionExecution:
    with database.transaction() as session:
        execution = _lock(session, key)
        if execution.execution_status == "dispatching":  # a settled result never changes
            execution.execution_status = status
            execution.completed_at = utcnow()
            execution.result_json = result
            execution.error_message = error
            execution.history = [*execution.history, _event(event, error or "")]
        return execution


def _note(key: str, event: str, detail: str = "") -> None:
    with database.transaction() as session:
        execution = _lock(session, key)
        execution.history = [*execution.history, _event(event, detail)]


_UNKNOWN = "The target system could not confirm whether the action ran. Check it by hand."


def _settle(proposal: ActionProposal, action: tools.Action, key: str) -> ActionExecution:
    """An earlier attempt stopped part-way. Find out what happened before doing anything.

    Asking is always allowed. Sending the action again needs a fresh authorization check.
    """
    try:
        outcome = action.lookup(key)
    except Exception as exc:
        log.warning("lookup raised %s key=%s", type(exc).__name__, key)
        return _finish(key, "uncertain", "outcome_unknown", error=_UNKNOWN)
    if outcome is not None:
        observability.event("execution_reconciled", key=key)
        return _finish(key, "succeeded", "reconciled", result=outcome)
    try:
        with database.transaction() as session:
            validate_authorization(session, session.get_one(ActionProposal, proposal.id))
    except NotAuthorized as exc:
        return _finish(key, "failed", "not_retried", error=f"The action never ran. {exc}")
    observability.event("execution_retried", key=key)
    _note(key, "retried", "The target has no record of the earlier attempt.")
    return _dispatch(action, key, proposal.target)


def _dispatch(action: tools.Action, key: str, target: str) -> ActionExecution:
    try:
        result = action.dispatch(key, target)
    except tools.ActionRefused:
        return _finish(key, "failed", "refused", error="The target system refused the action.")
    except Exception as exc:
        # The call may still have reached the target, or may arrive late.
        log.warning("dispatch raised %s key=%s", type(exc).__name__, key)
        try:
            result = action.lookup(key)
        except Exception:
            result = None
        if result is None:
            return _finish(key, "uncertain", "outcome_unknown", error=_UNKNOWN)
        return _finish(key, "succeeded", "reconciled", result=result)
    return _finish(key, "succeeded", "completed", result=result)


def execute(proposal_id: uuid.UUID) -> ActionExecution:
    """Run an approved proposal once. Calling it again returns or settles the same execution."""
    with database.transaction() as session:
        proposal = session.get_one(ActionProposal, proposal_id)
    key = idempotency_key(proposal)
    action = tools.REGISTRY.get(proposal.action_type)
    if action is None:
        raise NotAuthorized("This action is not available.")
    with database.transaction() as session:
        existing = session.scalar(
            select(ActionExecution).where(ActionExecution.idempotency_key == key)
        )
    if existing is None and _claim(proposal_id):
        return _dispatch(action, key, proposal.target)
    with database.transaction() as session:
        execution = _lock(session, key)
    if execution.execution_status != "dispatching":
        return execution
    return _settle(proposal, action, key)


def verify(execution_id: uuid.UUID) -> VerificationResult:
    """Check the result with the action's own tool and store the evidence once."""
    with database.transaction() as session:
        stored = session.scalar(
            select(VerificationResult).where(VerificationResult.execution_id == execution_id)
        )
        if stored:
            return stored
        execution = session.get_one(ActionExecution, execution_id)
        proposal = session.get_one(ActionProposal, execution.proposal_id)
    action = tools.get_action(proposal.action_type)
    if execution.execution_status != "succeeded" or action is None:
        passed, details = False, {"reason": f"The execution is {execution.execution_status}."}
    else:
        try:
            passed, details = action.verify(execution.idempotency_key, proposal.target)
        except Exception as exc:
            log.warning("verification raised %s", type(exc).__name__)
            passed, details = False, {"reason": "The verification check could not be completed."}
    with database.transaction() as session:
        session.execute(
            insert(VerificationResult)
            .values(
                id=uuid.uuid4(),
                ticket_id=execution.ticket_id,
                execution_id=execution_id,
                verification_status="passed" if passed else "failed",
                verification_details=details,
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=[VerificationResult.execution_id])
        )
        return session.scalars(
            select(VerificationResult).where(VerificationResult.execution_id == execution_id)
        ).one()
