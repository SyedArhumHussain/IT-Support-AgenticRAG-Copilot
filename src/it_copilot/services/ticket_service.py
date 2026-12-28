"""Tickets in PostgreSQL. Callers own the transaction."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from it_copilot.core import config, security
from it_copilot.operations.models import (
    CLOSED_STATUSES,
    AdminActivity,
    Ticket,
    TicketCounter,
    TicketMessage,
    utcnow,
)
from it_copilot.services import sla_service

DEFAULT_CATEGORY = "Other"
DEFAULT_PRIORITY = "P3"


class ServiceError(Exception):
    """A request the rules do not allow. `message` is safe to show."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def not_found() -> ServiceError:
    return ServiceError(404, "not_found", "The ticket was not found.")


def next_ticket_number(session: Session) -> str:
    """The row lock on the year's counter makes concurrent numbers unique and gap-free."""
    year = utcnow().year
    statement = (
        insert(TicketCounter)
        .values(year=year, last_value=1)
        .on_conflict_do_update(
            index_elements=[TicketCounter.year], set_={"last_value": TicketCounter.last_value + 1}
        )
        .returning(TicketCounter.last_value)
    )
    return f"IT-{year}-{session.scalar(statement):06d}"


def check_category(category: str) -> str:
    if category not in config.get_settings().TICKET_CATEGORIES:
        raise ServiceError(422, "validation_error", "Unknown ticket category.")
    return category


def default_category() -> str:
    categories = config.get_settings().TICKET_CATEGORIES
    return DEFAULT_CATEGORY if DEFAULT_CATEGORY in categories else categories[-1]


def make_title(description: str) -> str:
    first_line = description.strip().splitlines()[0].strip()
    return first_line if len(first_line) <= 120 else first_line[:117].rstrip() + "..."


def create_ticket(
    session: Session,
    *,
    requester_name: str,
    description: str,
    title: str | None = None,
    category: str | None = None,
    priority: str = DEFAULT_PRIORITY,
    requester_email: str | None = None,
    department: str | None = None,
) -> tuple[Ticket, str]:
    """Returns the ticket and the requester's access token, which is stored only as a hash."""
    token = security.new_token()
    now = utcnow()
    ticket = Ticket(
        id=uuid.uuid4(),
        ticket_number=next_ticket_number(session),
        title=title or make_title(description),
        description=description,
        category=check_category(category) if category else default_category(),
        priority=priority,
        status="open",
        requester_name=requester_name,
        requester_email=requester_email,
        department=department,
        access_token_hash=security.hash_token(token),
        created_at=now,
        updated_at=now,
        sla_paused_seconds=0,
    )
    sla_service.apply_targets(ticket)
    session.add(ticket)
    session.flush()
    sla_service.record_status(session, ticket, now)
    record_activity(session, "ticket_created", ticket_id=ticket.id)
    return ticket, token


def tickets_for_tokens(session: Session, tokens: dict[uuid.UUID, str]) -> list[Ticket]:
    """The tickets whose access token matches. Any other ID is left out without saying why."""
    if not tokens:
        return []
    return [
        ticket
        for ticket in session.scalars(select(Ticket).where(Ticket.id.in_(tokens)))
        if security.tokens_match(security.hash_token(tokens[ticket.id]), ticket.access_token_hash)
    ]


def lock_ticket(session: Session, ticket_id: uuid.UUID) -> Ticket:
    ticket = session.scalar(select(Ticket).where(Ticket.id == ticket_id).with_for_update())
    if ticket is None:
        raise not_found()
    return ticket


def set_status(
    session: Session, ticket: Ticket, status: str, *, resolution: str | None = None
) -> None:
    """The only place a ticket's status changes. The ticket row must be locked."""
    if ticket.status == status:
        return
    now = utcnow()
    ticket.status = status
    ticket.closed_at = now if status in CLOSED_STATUSES else None
    ticket.resolved_at = now if status == "resolved" else None
    ticket.resolution = resolution if status == "resolved" else None
    ticket.updated_at = now
    sla_service.record_status(session, ticket, now)


def add_message(
    session: Session,
    ticket: Ticket,
    *,
    sender_type: str,
    message_type: str,
    message: str,
    message_id: uuid.UUID | None = None,
    sender_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    in_reply_to: uuid.UUID | None = None,
    is_internal: bool = False,
) -> TicketMessage:
    """Add a message. With a fixed `message_id`, adding it again returns the stored one."""
    message_id = message_id or uuid.uuid4()
    now = utcnow()
    session.execute(
        insert(TicketMessage)
        .values(
            id=message_id,
            ticket_id=ticket.id,
            operations_run_id=run_id,
            sender_type=sender_type,
            sender_id=sender_id,
            message_type=message_type,
            message=message,
            is_internal=is_internal,
            in_reply_to=in_reply_to,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[TicketMessage.id])
    )
    contacts_requester = sender_type in ("staff", "agent") and message_type in ("question", "reply")
    if contacts_requester and not is_internal and ticket.first_response_at is None:
        ticket.first_response_at = now
    ticket.updated_at = now
    return session.get_one(TicketMessage, message_id)


def record_activity(
    session: Session,
    activity_type: str,
    *,
    admin_id: uuid.UUID | None = None,
    ticket_id: uuid.UUID | None = None,
    **details: Any,
) -> None:
    session.add(
        AdminActivity(
            admin_id=admin_id, ticket_id=ticket_id, activity_type=activity_type, details=details
        )
    )
