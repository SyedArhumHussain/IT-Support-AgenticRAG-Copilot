"""Ticket and operations endpoints. They record what people decide; the worker acts on it."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request

from it_copilot.api.auth_routes import TicketAccess, require, require_database, ticket_access
from it_copilot.api.routes import APIError
from it_copilot.core import config, database, security
from it_copilot.operations import schemas
from it_copilot.operations.models import CLOSED_STATUSES, AdminUser, Ticket, TicketMessage
from it_copilot.services import admin_service, operations_service, sla_service, ticket_service
from it_copilot.services.ticket_service import ServiceError

router = APIRouter(
    prefix="/api/tickets", tags=["operations"], dependencies=[Depends(require_database)]
)

Viewer = Annotated[AdminUser, Depends(require(security.VIEW))]
Manager = Annotated[AdminUser, Depends(require(security.MANAGE))]
Approver = Annotated[AdminUser, Depends(require(security.APPROVE))]
Access = Annotated[TicketAccess, Depends(ticket_access)]
SortKey = Literal[
    "ticket_number",
    "title",
    "category",
    "priority",
    "requester_name",
    "created_at",
    "sla_deadline",
    "status",
]


def _get(session: Any, ticket_id: uuid.UUID) -> Ticket:
    ticket = session.get(Ticket, ticket_id)
    if ticket is None:
        raise ticket_service.not_found()
    return ticket


def _limit_requester(request: Request, access: TicketAccess) -> None:
    if access.is_staff:
        return
    client = request.client.host if request.client else "unknown"
    retry_after = request.app.state.ticket_limiter.hit(client)
    if retry_after is not None:
        raise APIError(
            429,
            "rate_limited",
            "Too many requests. Please wait a moment and try again.",
            headers={"Retry-After": str(retry_after)},
        )


# ---------------------------------------------------------------- tickets


@router.get("", response_model=schemas.Page[schemas.TicketOut])
def list_tickets(
    _: Viewer,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(max_length=100)] = None,
    category: Annotated[str | None, Query(max_length=80)] = None,
    priority: schemas.Priority | None = None,
    status: Annotated[str | None, Query(max_length=20)] = None,
    sla_status: Literal["on_track", "at_risk", "breached", "paused"] | None = None,
    sort: SortKey = "created_at",
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.list_tickets(
            session,
            page=page,
            page_size=page_size,
            search=search,
            category=category,
            priority=priority,
            status=status,
            sla_status=sla_status,
            sort=sort,
            descending=order == "desc",
        )


@router.post("/mine", response_model=list[schemas.MyTicketOut])
def my_tickets(payload: schemas.MyTicketsIn, request: Request) -> list[Ticket]:
    """Current status of the requester's own tickets, proved by each ticket's access token."""
    _limit_requester(request, TicketAccess(None))
    with database.read() as session:
        return ticket_service.tickets_for_tokens(session, {t.id: t.token for t in payload.tickets})


@router.get("/{ticket_id}", response_model=schemas.TicketDetail)
def get_ticket(ticket_id: uuid.UUID, _: Viewer) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.ticket_detail(session, _get(session, ticket_id))


def _change_status(session: Any, ticket: Ticket, patch: schemas.TicketPatch) -> None:
    if patch.status == "open" and ticket.status not in (
        "resolved",
        "cancelled",
        "escalated",
        "rejected",
        "failed",
    ):
        raise ServiceError(409, "conflict", "Only a finished ticket can be reopened.")
    if patch.status == "resolved" and not patch.resolution:
        raise ServiceError(422, "validation_error", "Describe how the ticket was resolved.")
    operations_service.stop_run(session, ticket)  # a person is taking over
    ticket_service.set_status(session, ticket, patch.status, resolution=patch.resolution)


@router.patch("/{ticket_id}", response_model=schemas.TicketDetail)
def update_ticket(
    ticket_id: uuid.UUID, patch: schemas.TicketPatch, admin: Manager
) -> dict[str, Any]:
    sent = patch.model_fields_set
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        changes: dict[str, Any] = {}
        for name in ("title", "category", "priority", "department", "assigned_admin_id"):
            value = getattr(patch, name)
            if name not in sent or value == getattr(ticket, name):
                continue
            if value is None and name in ("title", "category", "priority"):
                raise ServiceError(422, "validation_error", f"{name} cannot be empty.")
            if name == "category":
                ticket_service.check_category(value)
            if name == "assigned_admin_id" and value is not None:
                assignee = session.get(AdminUser, value)
                if assignee is None or not assignee.is_active:
                    raise ServiceError(422, "validation_error", "Unknown staff account.")
            changes[name] = {"from": str(getattr(ticket, name) or ""), "to": str(value or "")}
            setattr(ticket, name, value)
        if "priority" in changes:
            sla_service.apply_targets(ticket)
        if patch.status and patch.status != ticket.status:
            changes["status"] = {"from": ticket.status, "to": patch.status}
            _change_status(session, ticket, patch)
        if changes:
            ticket_service.record_activity(
                session, "ticket_updated", admin_id=admin.id, ticket_id=ticket.id, changes=changes
            )
        session.flush()
        return admin_service.ticket_detail(session, ticket)


@router.get("/{ticket_id}/messages", response_model=schemas.ConversationOut)
def get_messages(ticket_id: uuid.UUID, request: Request, access: Access) -> dict[str, Any]:
    _limit_requester(request, access)
    with database.read() as session:
        return admin_service.conversation(
            session, _get(session, ticket_id), include_internal=access.is_staff
        )


@router.post("/{ticket_id}/messages", response_model=schemas.MessageOut, status_code=201)
def post_message(
    ticket_id: uuid.UUID, payload: schemas.MessageIn, request: Request, access: Access
) -> TicketMessage:
    access.require(security.MANAGE)
    _limit_requester(request, access)
    internal = payload.is_internal and access.is_staff
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        if not access.is_staff and ticket.status in CLOSED_STATUSES:
            # Nobody is working on it any more, so the message would go unread.
            raise ServiceError(
                409, "conflict", "This ticket is closed. Please raise a new ticket instead."
            )
        message = ticket_service.add_message(
            session,
            ticket,
            sender_type="staff" if access.is_staff else "requester",
            sender_id=access.admin_id,
            message_type="note" if internal else "reply",
            message=payload.message,
            is_internal=internal,
        )
        ticket_service.record_activity(
            session,
            "note_added" if internal else "reply_added",
            admin_id=access.admin_id,
            ticket_id=ticket.id,
        )
        return message


# ---------------------------------------------------------------- operations


@router.post("/{ticket_id}/operations/start", response_model=schemas.OperationsOut, status_code=202)
def start(ticket_id: uuid.UUID, request: Request, admin: Manager) -> dict[str, Any]:
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        operations_service.start_run(
            session, ticket, correlation_id=request.state.request_id, admin_id=admin.id
        )
        return admin_service.operations(session, ticket_id)


@router.get("/{ticket_id}/operations", response_model=schemas.OperationsOut)
def get_operations(ticket_id: uuid.UUID, _: Viewer) -> dict[str, Any]:
    with database.read() as session:
        _get(session, ticket_id)
        return admin_service.operations(session, ticket_id)


@router.get("/{ticket_id}/operations/history", response_model=list[schemas.RunOut])
def get_history(ticket_id: uuid.UUID, _: Viewer) -> list[Any]:
    with database.read() as session:
        _get(session, ticket_id)
        return admin_service.runs(session, ticket_id)


@router.post("/{ticket_id}/operations/respond", response_model=schemas.MessageOut, status_code=202)
def respond(
    ticket_id: uuid.UUID, payload: schemas.AnswerIn, request: Request, access: Access
) -> TicketMessage:
    """Answer the agent's question, as the requester or as IT staff."""
    access.require(security.MANAGE)
    _limit_requester(request, access)
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        return operations_service.answer_question(
            session,
            ticket,
            question_id=payload.question_id,
            answer=payload.answer,
            admin_id=access.admin_id,
        )


def _decide(
    ticket_id: uuid.UUID, payload: schemas.DecisionIn, admin: AdminUser, decision: str
) -> dict[str, Any]:
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        operations_service.decide(
            session,
            ticket,
            admin,
            proposal_id=payload.proposal_id,
            proposal_version=payload.proposal_version,
            decision=decision,
            comments=payload.comments,
        )
        session.flush()
        return admin_service.operations(session, ticket_id)


@router.post(
    "/{ticket_id}/operations/approve", response_model=schemas.OperationsOut, status_code=202
)
def approve(ticket_id: uuid.UUID, payload: schemas.DecisionIn, admin: Approver) -> dict[str, Any]:
    return _decide(ticket_id, payload, admin, "approved")


@router.post(
    "/{ticket_id}/operations/reject", response_model=schemas.OperationsOut, status_code=202
)
def reject(ticket_id: uuid.UUID, payload: schemas.RejectIn, admin: Approver) -> dict[str, Any]:
    """Reject, or send the proposal back for more investigation with `request_changes`."""
    decision = "changes_requested" if payload.request_changes else "rejected"
    return _decide(ticket_id, payload, admin, decision)


@router.post(
    "/{ticket_id}/operations/resume", response_model=schemas.OperationsOut, status_code=202
)
def resume(ticket_id: uuid.UUID, admin: Manager) -> dict[str, Any]:
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        operations_service.resume_run(session, ticket, admin.id)
        session.flush()
        return admin_service.operations(session, ticket_id)


# ---------------------------------------------------------------- public form options

options_router = APIRouter(prefix="/api/ticket-options", tags=["operations"])


@options_router.get("")
def ticket_options() -> dict[str, Any]:
    """What the public ticket form may offer. Holds nothing sensitive."""
    enabled = database.is_configured()
    return {
        "tracking": enabled,
        "categories": config.get_settings().TICKET_CATEGORIES if enabled else [],
    }
