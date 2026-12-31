"""Read models for the dashboard, plus staff accounts and sessions. All numbers come from SQL."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from it_copilot.core import config, security
from it_copilot.operations import schemas, tools
from it_copilot.operations.models import (
    ACTIVE_WORKFLOWS,
    PRIORITIES,
    ActionApproval,
    ActionExecution,
    ActionProposal,
    AdminActivity,
    AdminSession,
    AdminUser,
    OperationsRun,
    Ticket,
    TicketMessage,
    VerificationResult,
    utcnow,
)
from it_copilot.services import operations_service, sla_service
from it_copilot.services.ticket_service import ServiceError, record_activity

VOLUME_DAYS = 30

# ---------------------------------------------------------------- accounts and sessions


def authenticate(session: Session, email: str, password: str) -> AdminUser | None:
    user = session.scalar(select(AdminUser).where(AdminUser.email == email))
    valid = security.verify_password(password, user.password_hash if user else security.DUMMY_HASH)
    return user if user and valid and user.is_active else None


def active_user(session: Session, email: str) -> AdminUser | None:
    return session.scalar(select(AdminUser).where(AdminUser.email == email, AdminUser.is_active))


def open_session(session: Session, user: AdminUser) -> str:
    token = security.new_token()
    now = utcnow()
    hours = config.get_settings().SESSION_HOURS
    session.add(
        AdminSession(
            token_hash=security.hash_token(token),
            admin_id=user.id,
            created_at=now,
            expires_at=now + timedelta(hours=hours),
        )
    )
    user.last_login_at = now
    record_activity(session, "signed_in", admin_id=user.id)
    return token


def user_for_token(session: Session, token: str) -> AdminUser | None:
    """Looked up on every request, so disabling an account or role change works at once."""
    return session.scalar(
        select(AdminUser)
        .join(AdminSession, AdminSession.admin_id == AdminUser.id)
        .where(
            AdminSession.token_hash == security.hash_token(token),
            AdminSession.expires_at > utcnow(),
            AdminUser.is_active,
        )
    )


def close_session(session: Session, token: str) -> None:
    stored = session.get(AdminSession, security.hash_token(token))
    if stored:
        record_activity(session, "signed_out", admin_id=stored.admin_id)
        session.delete(stored)


def create_user(
    session: Session,
    *,
    email: str,
    name: str,
    role: str,
    password: str,
    created_by: uuid.UUID | None = None,
) -> AdminUser:
    if session.scalar(select(AdminUser.id).where(AdminUser.email == email)):
        raise ServiceError(409, "conflict", "An account with this email already exists.")
    user = AdminUser(
        email=email, name=name, role=role, password_hash=security.hash_password(password)
    )
    session.add(user)
    session.flush()
    record_activity(session, "user_created", admin_id=created_by, user=email, role=role)
    return user


def update_user(
    session: Session, user_id: uuid.UUID, patch: schemas.UserPatch, admin: AdminUser
) -> AdminUser:
    # Locking every active admin stops two admins from removing each other at the same time.
    admins = session.scalars(
        select(AdminUser)
        .where(AdminUser.role == "admin", AdminUser.is_active)
        .order_by(AdminUser.id)
        .with_for_update()
    ).all()
    user = session.get(AdminUser, user_id)
    if user is None:
        raise ServiceError(404, "not_found", "The account was not found.")
    loses_admin = (patch.role not in (None, "admin")) or patch.is_active is False
    if loses_admin and [other.id for other in admins] == [user.id]:
        raise ServiceError(409, "conflict", "At least one active Admin account is required.")
    changes: dict[str, Any] = {}
    if patch.role and patch.role != user.role:
        user.role = changes["role"] = patch.role
    if patch.is_active is not None and patch.is_active != user.is_active:
        user.is_active = changes["is_active"] = patch.is_active
    if patch.password:
        user.password_hash = security.hash_password(patch.password)
        changes["password"] = "changed"  # noqa: S105 - a marker, not a password
    if patch.password or patch.is_active is False:
        for stored in session.scalars(select(AdminSession).where(AdminSession.admin_id == user.id)):
            session.delete(stored)  # sign the account out everywhere
    if changes:
        record_activity(
            session, "user_updated", admin_id=admin.id, user=user.email, changes=changes
        )
    return user


def list_users(session: Session) -> list[AdminUser]:
    return list(session.scalars(select(AdminUser).order_by(AdminUser.name)))


# ---------------------------------------------------------------- tickets


def _latest_run_status() -> Any:
    return (
        select(OperationsRun.workflow_status)
        .where(OperationsRun.ticket_id == Ticket.id)
        .order_by(OperationsRun.started_at.desc())
        .limit(1)
        .correlate(Ticket)
        .scalar_subquery()
    )


def ticket_out(ticket: Ticket, agent_status: str | None, admin_name: str | None) -> dict[str, Any]:
    fields = {
        name: getattr(ticket, name)
        for name in schemas.TicketOut.model_fields
        if name not in ("agent_status", "assigned_admin_name", "sla")
    }
    return {
        **fields,
        "agent_status": agent_status,
        "assigned_admin_name": admin_name,
        "sla": sla_service.describe(ticket),
    }


def _page(session: Session, query: Select[Any], page: int, page_size: int) -> tuple[list[Any], int]:
    skipped = (page - 1) * page_size
    rows = list(session.execute(query.limit(page_size).offset(skipped)).all())
    if 0 < len(rows) < page_size:  # the last page: the total is known without asking
        return rows, skipped + len(rows)
    total = session.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    return rows, total


SORT_COLUMNS = {
    "ticket_number": Ticket.ticket_number,
    "title": func.lower(Ticket.title),
    "category": Ticket.category,
    "priority": Ticket.priority,
    "requester_name": func.lower(Ticket.requester_name),
    "created_at": Ticket.created_at,
    "sla_deadline": Ticket.sla_deadline,
    "status": Ticket.status,
}


def list_tickets(
    session: Session,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    category: str | None = None,
    priority: str | None = None,
    status: str | None = None,
    sla_status: str | None = None,
    open_only: bool = False,
    sort: str = "created_at",
    descending: bool = True,
) -> dict[str, Any]:
    query = select(Ticket, _latest_run_status(), AdminUser.name).outerjoin(
        AdminUser, AdminUser.id == Ticket.assigned_admin_id
    )
    if search:
        query = query.where(
            or_(
                Ticket.ticket_number.icontains(search, autoescape=True),
                Ticket.title.icontains(search, autoescape=True),
                Ticket.description.icontains(search, autoescape=True),
            )
        )
    for column, value in (
        (Ticket.category, category),
        (Ticket.priority, priority),
        (Ticket.status, status),
    ):
        if value:
            query = query.where(column == value)
    if sla_status:
        query = query.where(sla_service.status_expression(utcnow()) == sla_status)
    if open_only:
        query = query.where(Ticket.closed_at.is_(None))
    column = SORT_COLUMNS[sort]
    query = query.order_by(column.desc() if descending else column.asc(), Ticket.id)
    rows, total = _page(session, query, page, page_size)
    return {
        "items": [ticket_out(*row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def messages(
    session: Session, ticket_id: uuid.UUID, *, include_internal: bool
) -> list[dict[str, Any]]:
    query = (
        select(TicketMessage, AdminUser.name)
        .outerjoin(AdminUser, AdminUser.id == TicketMessage.sender_id)
        .where(TicketMessage.ticket_id == ticket_id)
        .order_by(TicketMessage.created_at, TicketMessage.id)
    )
    if not include_internal:
        query = query.where(TicketMessage.is_internal.is_(False))
    return [
        {**schemas.MessageOut.model_validate(message).model_dump(), "sender_name": name}
        for message, name in session.execute(query)
    ]


def conversation(session: Session, ticket: Ticket, *, include_internal: bool) -> dict[str, Any]:
    question = operations_service.pending_question(
        session, operations_service.latest_run(session, ticket.id)
    )
    return {
        "ticket_number": ticket.ticket_number,
        "title": ticket.title,
        "status": ticket.status,
        "priority": ticket.priority,
        "created_at": ticket.created_at,
        "closed_at": ticket.closed_at,
        "resolution": ticket.resolution,
        "pending_question_id": question.id if question else None,
        "messages": messages(session, ticket.id, include_internal=include_internal),
    }


# ---------------------------------------------------------------- operations


def _proposal_query() -> Select[Any]:
    return (
        select(
            ActionProposal,
            ActionApproval,
            AdminUser.name,
            ActionExecution,
            VerificationResult,
            Ticket,
        )
        .join(Ticket, Ticket.id == ActionProposal.ticket_id)
        .outerjoin(ActionApproval, ActionApproval.proposal_id == ActionProposal.id)
        .outerjoin(AdminUser, AdminUser.id == ActionApproval.admin_id)
        .outerjoin(ActionExecution, ActionExecution.proposal_id == ActionProposal.id)
        .outerjoin(VerificationResult, VerificationResult.execution_id == ActionExecution.id)
    )


def _execution_out(
    execution: ActionExecution, verification: VerificationResult | None
) -> dict[str, Any]:
    return {
        **schemas.ExecutionOut.model_validate(execution).model_dump(),
        "verification_status": verification.verification_status if verification else None,
        "verification_details": verification.verification_details if verification else None,
    }


def _proposal_out(row: Any) -> dict[str, Any]:
    proposal, approval, admin_name, execution, verification, ticket = row
    fields = {
        name: getattr(proposal, name)
        for name in schemas.ProposalOut.model_fields
        if name not in ("approval", "execution", "approval_required")
    }
    return {
        **fields,
        "approval": {
            "admin_name": admin_name,
            "decision": approval.decision,
            "comments": approval.comments,
            "approved_proposal_version": approval.approved_proposal_version,
            "created_at": approval.created_at,
        }
        if approval
        else None,
        "execution": _execution_out(execution, verification) if execution else None,
        "ticket_number": ticket.ticket_number,
        "ticket_title": ticket.title,
    }


def proposals(session: Session, ticket_id: uuid.UUID) -> list[dict[str, Any]]:
    query = (
        _proposal_query()
        .where(ActionProposal.ticket_id == ticket_id)
        .order_by(ActionProposal.created_at.desc())
    )
    return [_proposal_out(row) for row in session.execute(query)]


def operations(session: Session, ticket_id: uuid.UUID) -> dict[str, Any]:
    run = operations_service.latest_run(session, ticket_id)
    return _operations(session, run, proposals(session, ticket_id))


def _operations(
    session: Session, run: OperationsRun | None, all_proposals: list[dict[str, Any]]
) -> dict[str, Any]:
    question = operations_service.pending_question(session, run)
    pending = next((p for p in all_proposals if p["approval_status"] == "pending"), None)
    return {
        "run": schemas.RunOut.model_validate(run) if run else None,
        "pending_question": schemas.MessageOut.model_validate(question) if question else None,
        "pending_proposal": pending,
    }


def runs(session: Session, ticket_id: uuid.UUID) -> list[OperationsRun]:
    return list(
        session.scalars(
            select(OperationsRun)
            .where(OperationsRun.ticket_id == ticket_id)
            .order_by(OperationsRun.started_at.desc())
        )
    )


def list_runs(
    session: Session, *, page: int, page_size: int, active_only: bool = False
) -> dict[str, Any]:
    """Workflows that are still going come first, then the most recent."""
    active = OperationsRun.workflow_status.in_(ACTIVE_WORKFLOWS)
    query = (
        select(OperationsRun, Ticket)
        .join(Ticket, Ticket.id == OperationsRun.ticket_id)
        .order_by(active.desc(), OperationsRun.updated_at.desc(), OperationsRun.id)
    )
    if active_only:
        query = query.where(active)
    rows, total = _page(session, query, page, page_size)
    items = [
        {
            **schemas.RunOut.model_validate(run).model_dump(),
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "ticket_title": ticket.title,
            "ticket_status": ticket.status,
        }
        for run, ticket in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def ticket_detail(session: Session, ticket: Ticket) -> dict[str, Any]:
    run = operations_service.latest_run(session, ticket.id)
    all_proposals = proposals(session, ticket.id)
    assignee = (
        session.get(AdminUser, ticket.assigned_admin_id) if ticket.assigned_admin_id else None
    )
    return {
        **ticket_out(
            ticket, run.workflow_status if run else None, assignee.name if assignee else None
        ),
        "description": ticket.description,
        "resolution": ticket.resolution,
        "durations": sla_service.durations(session, ticket),
        "messages": messages(session, ticket.id, include_internal=True),
        "operations": _operations(session, run, all_proposals),
        "proposals": all_proposals,
        "activity": activity(session, page=1, page_size=100, ticket_id=ticket.id)["items"],
    }


def approval_queue(session: Session) -> list[dict[str, Any]]:
    query = (
        _proposal_query()
        .where(ActionProposal.approval_status == "pending")
        .order_by(ActionProposal.created_at)
        .limit(200)
    )
    return [_proposal_out(row) for row in session.execute(query)]


def executions(
    session: Session, *, page: int, page_size: int, status: str | None = None
) -> dict[str, Any]:
    query = (
        select(
            ActionExecution, VerificationResult, Ticket.ticket_number, ActionProposal.action_type
        )
        .join(Ticket, Ticket.id == ActionExecution.ticket_id)
        .join(ActionProposal, ActionProposal.id == ActionExecution.proposal_id)
        .outerjoin(VerificationResult, VerificationResult.execution_id == ActionExecution.id)
        .order_by(ActionExecution.started_at.desc(), ActionExecution.id)
    )
    if status:
        query = query.where(ActionExecution.execution_status == status)
    rows, total = _page(session, query, page, page_size)
    items = [
        {
            **_execution_out(execution, verification),
            "ticket_id": execution.ticket_id,
            "ticket_number": number,
            "action_type": action_type,
        }
        for execution, verification, number, action_type in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def activity(
    session: Session, *, page: int, page_size: int, ticket_id: uuid.UUID | None = None
) -> dict[str, Any]:
    query = (
        select(AdminActivity, AdminUser.name, Ticket.ticket_number)
        .outerjoin(AdminUser, AdminUser.id == AdminActivity.admin_id)
        .outerjoin(Ticket, Ticket.id == AdminActivity.ticket_id)
        .order_by(AdminActivity.created_at.desc(), AdminActivity.id)
    )
    if ticket_id:
        query = query.where(AdminActivity.ticket_id == ticket_id)
    rows, total = _page(session, query, page, page_size)
    items = [
        {
            **schemas.ActivityOut.model_validate(entry).model_dump(),
            "admin_name": name,
            "ticket_number": number,
        }
        for entry, name, number in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


# ---------------------------------------------------------------- overview


def _seconds_since_created(column: Any) -> Any:
    return func.sum(func.extract("epoch", column - Ticket.created_at))


def overview(session: Session) -> dict[str, Any]:
    now = utcnow()
    # One query for everything about tickets: each extra query is another trip to the database.
    groups = session.execute(
        select(
            Ticket.status,
            Ticket.priority,
            Ticket.category,
            func.count(),
            func.count().filter(sla_service.status_expression(now) == "breached"),
            _seconds_since_created(Ticket.first_response_at),
            func.count(Ticket.first_response_at),
            _seconds_since_created(Ticket.resolved_at),
            func.count(Ticket.resolved_at),
        ).group_by(Ticket.status, Ticket.priority, Ticket.category)
    ).all()
    by_status, by_priority, by_category = Counter(), Counter(), Counter()
    for status, priority, category, count, *_ in groups:
        by_status[status] += count
        by_priority[priority] += count
        by_category[category] += count
    breaches = sum(row[4] for row in groups)

    def average(seconds: int, counted: int) -> float | None:
        total_count = sum(row[counted] for row in groups)
        return (
            float(sum(row[seconds] or 0 for row in groups)) / total_count if total_count else None
        )

    execution_counts = {
        status: count
        for status, count in session.execute(
            select(ActionExecution.execution_status, func.count()).group_by(
                ActionExecution.execution_status
            )
        )
    }
    finished = sum(execution_counts.get(s, 0) for s in ("succeeded", "failed", "uncertain"))
    passed, pending = session.execute(
        select(
            select(func.count())
            .select_from(VerificationResult)
            .where(VerificationResult.verification_status == "passed")
            .scalar_subquery(),
            select(func.count())
            .select_from(ActionProposal)
            .where(ActionProposal.approval_status == "pending")
            .scalar_subquery(),
        )
    ).one()
    first_day = (now - timedelta(days=VOLUME_DAYS - 1)).date()
    day = func.date(func.timezone("UTC", Ticket.created_at))
    per_day = {
        str(key): count
        for key, count in session.execute(
            select(day, func.count()).where(day >= first_day).group_by(day)
        )
    }
    days = [str(first_day + timedelta(days=offset)) for offset in range(VOLUME_DAYS)]
    total = sum(by_status.values())
    closed = by_status.get("resolved", 0) + by_status.get("cancelled", 0)

    def ranked(counts: dict[str, int]) -> list[dict[str, Any]]:
        return [
            {"key": key, "count": count}
            for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        ]

    return {
        "totals": {
            "total": total,
            "open": total - closed,
            "investigating": by_status.get("investigating", 0),
            "awaiting_requester": by_status.get("awaiting_requester", 0),
            "pending_approvals": pending,
            "executing": execution_counts.get("dispatching", 0),
            "resolved": by_status.get("resolved", 0),
            "escalated": by_status.get("escalated", 0),
            "sla_breaches": breaches,
        },
        "average_first_response_seconds": average(5, 6),
        "average_resolution_seconds": average(7, 8),
        # Success means the action ran and its check passed.
        "execution_success_rate": passed / finished if finished else None,
        "executions_finished": finished,
        "volume": [{"key": key, "count": per_day.get(key, 0)} for key in days],
        "by_category": ranked(by_category),
        "by_priority": [{"key": p, "count": by_priority.get(p, 0)} for p in PRIORITIES],
        "by_status": ranked(by_status),
    }


def settings_out() -> dict[str, Any]:
    settings = config.get_settings()
    return {
        "categories": settings.TICKET_CATEGORIES,
        "sla_policies": [
            {
                "priority": priority,
                "response_minutes": getattr(settings, f"SLA_{priority}_RESPONSE_MINUTES"),
                "resolution_minutes": getattr(settings, f"SLA_{priority}_MINUTES"),
            }
            for priority in PRIORITIES
        ],
        "at_risk_percent": settings.SLA_AT_RISK_PERCENT,
        "pause_for_requester": settings.SLA_PAUSE_FOR_REQUESTER,
        "pause_for_approval": settings.SLA_PAUSE_FOR_APPROVAL,
        "simulated_actions_enabled": settings.SIMULATED_ACTIONS_ENABLED,
        "auto_start": settings.OPERATIONS_AUTO_START,
        "actions": [
            {
                "action_type": action.action_type,
                "label": action.label,
                "description": action.description,
                "risk": action.base_risk,
            }
            for action in tools.REGISTRY.values()
        ],
    }
