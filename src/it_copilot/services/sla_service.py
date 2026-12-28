"""SLA rules. Every ticket status is a timed interval; some of them pause the clock.

Response time, waiting time, investigation time and resolution time are kept apart:
* response    = creation -> first message the requester can see from staff or the agent
* resolution  = creation -> resolved or cancelled
* the rest    = time spent in the matching ticket status
The clock runs 24/7. Pausing moves the resolution deadline later by the paused time.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, String, and_, case, func, literal, select
from sqlalchemy.orm import Session

from it_copilot.core import config
from it_copilot.operations.models import CLOSED_STATUSES, SlaEvent, Ticket, utcnow

SLA_STATUSES = ("on_track", "at_risk", "breached", "paused")

# Dashboard duration name -> ticket statuses that count towards it.
DURATION_GROUPS = {
    "waiting_requester_seconds": ("awaiting_requester",),
    "waiting_approval_seconds": ("awaiting_approval",),
    "investigation_seconds": ("investigating",),
    "execution_seconds": ("approved", "executing", "verifying"),
}


def targets(priority: str) -> tuple[timedelta, timedelta]:
    """(first response, resolution) targets."""
    settings = config.get_settings()
    return (
        timedelta(minutes=getattr(settings, f"SLA_{priority}_RESPONSE_MINUTES")),
        timedelta(minutes=getattr(settings, f"SLA_{priority}_MINUTES")),
    )


def apply_targets(ticket: Ticket) -> None:
    """Set the deadlines from the current priority, keeping time already paused."""
    response, resolution = targets(ticket.priority)
    ticket.response_deadline = ticket.created_at + response
    ticket.sla_target_seconds = int(resolution.total_seconds())
    ticket.sla_deadline = (
        ticket.created_at + resolution + timedelta(seconds=ticket.sla_paused_seconds)
    )


def pauses_clock(status: str) -> bool:
    settings = config.get_settings()
    return (status == "awaiting_requester" and settings.SLA_PAUSE_FOR_REQUESTER) or (
        status == "awaiting_approval" and settings.SLA_PAUSE_FOR_APPROVAL
    )


def record_status(session: Session, ticket: Ticket, now: datetime) -> None:
    """Close the open interval and start one for the ticket's current status."""
    current = session.scalar(
        select(SlaEvent).where(SlaEvent.ticket_id == ticket.id, SlaEvent.ended_at.is_(None))
    )
    if current:
        current.ended_at = now
        current.duration_seconds = max(0, int((now - current.started_at).total_seconds()))
        session.flush()  # frees the "one open interval" slot
    if ticket.sla_paused_since:
        paused = max(0, int((now - ticket.sla_paused_since).total_seconds()))
        ticket.sla_paused_seconds += paused
        ticket.sla_deadline += timedelta(seconds=paused)
        ticket.sla_paused_since = None
    if ticket.status in CLOSED_STATUSES:
        return
    paused_now = pauses_clock(ticket.status)
    ticket.sla_paused_since = now if paused_now else None
    session.add(
        SlaEvent(
            ticket_id=ticket.id, event_type=ticket.status, clock_paused=paused_now, started_at=now
        )
    )


def status_expression(now: datetime) -> ColumnElement[str]:
    """SLA status in SQL, so lists can filter on it. A breach is never hidden by a pause."""
    clock = func.coalesce(Ticket.closed_at, Ticket.sla_paused_since, literal(now))
    warn_seconds = Ticket.sla_target_seconds * (100 - config.get_settings().SLA_AT_RISK_PERCENT)
    remaining = func.extract("epoch", Ticket.sla_deadline - clock)
    return case(
        (clock > Ticket.sla_deadline, "breached"),
        (and_(Ticket.closed_at.is_(None), Ticket.sla_paused_since.is_not(None)), "paused"),
        (and_(Ticket.closed_at.is_(None), remaining * 100 <= warn_seconds), "at_risk"),
        else_="on_track",
    ).cast(String)


def describe(ticket: Ticket, now: datetime | None = None) -> dict[str, object]:
    now = now or utcnow()
    clock = ticket.closed_at or ticket.sla_paused_since or now
    remaining = (ticket.sla_deadline - clock).total_seconds()
    at_risk_percent = config.get_settings().SLA_AT_RISK_PERCENT
    if remaining < 0:
        status = "breached"
    elif ticket.closed_at is None and ticket.sla_paused_since:
        status = "paused"
    elif ticket.closed_at is None and remaining * 100 <= ticket.sla_target_seconds * (
        100 - at_risk_percent
    ):
        status = "at_risk"
    else:
        status = "on_track"
    paused = ticket.sla_paused_seconds
    if ticket.sla_paused_since and ticket.closed_at is None:
        paused += int((now - ticket.sla_paused_since).total_seconds())
    return {
        "status": status,
        "deadline": ticket.sla_deadline,
        "response_deadline": ticket.response_deadline,
        "response_breached": (ticket.first_response_at or ticket.closed_at or now)
        > ticket.response_deadline,
        "remaining_seconds": int(remaining),
        "elapsed_seconds": int(((ticket.closed_at or now) - ticket.created_at).total_seconds()),
        "paused_seconds": paused,
        "target_seconds": ticket.sla_target_seconds,
    }


def durations(session: Session, ticket: Ticket) -> dict[str, int | None]:
    now = utcnow()
    totals = dict.fromkeys(DURATION_GROUPS, 0)
    for event in session.scalars(select(SlaEvent).where(SlaEvent.ticket_id == ticket.id)):
        seconds = int(((event.ended_at or now) - event.started_at).total_seconds())
        for name, statuses in DURATION_GROUPS.items():
            if event.event_type in statuses:
                totals[name] += seconds

    def since_created(moment: datetime | None) -> int | None:
        return int((moment - ticket.created_at).total_seconds()) if moment else None

    return {
        "first_response_seconds": since_created(ticket.first_response_at),
        "resolution_seconds": since_created(ticket.resolved_at),
        **totals,
    }
