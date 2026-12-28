"""SLA clock, durations and the dashboard numbers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import psycopg
import pytest
from conftest import Ops
from sqlalchemy import event, text, update

from it_copilot.core import database
from it_copilot.operations import models
from it_copilot.services import admin_service, sla_service, ticket_service


def age(ops: Ops, ticket_id: Any, **delta: float) -> None:
    """Move everything about a ticket into the past."""
    shift = timedelta(**delta)
    with database.transaction() as session:
        ticket = session.get(models.Ticket, ticket_id)
        for name in (
            "created_at",
            "response_deadline",
            "sla_deadline",
            "sla_paused_since",
            "first_response_at",
        ):
            if getattr(ticket, name):
                setattr(ticket, name, getattr(ticket, name) - shift)
        session.execute(
            update(models.SlaEvent).values(started_at=models.SlaEvent.started_at - shift)
        )


def move(ticket_id: Any, status: str, **kwargs: Any) -> None:
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        ticket_service.set_status(session, ticket, status, **kwargs)


def check(ops: Ops, ticket_id: Any, expected: str) -> dict[str, Any]:
    """The Python and the SQL version of the rule must agree."""
    sla = ops.get(ticket_id)["sla"]
    with database.transaction() as session:
        listed = admin_service.list_tickets(session, page=1, page_size=9, sla_status=expected)
    assert sla["status"] == expected
    assert ticket_id in [item["id"] for item in listed["items"]]
    return sla


@pytest.mark.parametrize(
    ("priority", "response", "resolution"),
    [("P1", 15, 240), ("P2", 60, 480), ("P3", 240, 4320), ("P4", 1440, 14400)],
)
def test_default_deadlines(ops: Ops, priority: str, response: int, resolution: int) -> None:
    ops.ticket(priority=priority, start=False)
    (ticket,) = ops.rows(models.Ticket)
    assert ticket.response_deadline - ticket.created_at == timedelta(minutes=response)
    assert ticket.sla_deadline - ticket.created_at == timedelta(minutes=resolution)


def test_on_track_at_risk_breached(ops: Ops, ops_db: Any) -> None:
    ops_db(SLA_P1_MINUTES=100)
    ticket_id = ops.ticket(priority="P1", start=False)
    check(ops, ticket_id, "on_track")
    age(ops, ticket_id, minutes=79)
    check(ops, ticket_id, "on_track")
    age(ops, ticket_id, minutes=2)
    check(ops, ticket_id, "at_risk")
    age(ops, ticket_id, minutes=20)
    assert check(ops, ticket_id, "breached")["remaining_seconds"] < 0


def test_waiting_for_the_requester_pauses_the_clock(ops: Ops) -> None:
    ticket_id = ops.ticket(priority="P1", start=False)
    before = ops.get(ticket_id)["sla"]["deadline"]
    move(ticket_id, "awaiting_requester")
    with database.transaction() as session:  # it has now been waiting for ten hours
        session.execute(
            update(models.Ticket).values(sla_paused_since=models.utcnow() - timedelta(hours=10))
        )
        session.execute(
            update(models.SlaEvent)
            .where(models.SlaEvent.ended_at.is_(None))
            .values(started_at=models.utcnow() - timedelta(hours=10))
        )
    assert check(ops, ticket_id, "paused")["paused_seconds"] == pytest.approx(36000, abs=5)
    move(ticket_id, "investigating")
    detail = ops.get(ticket_id)
    assert detail["sla"]["status"] == "on_track"
    moved = detail["sla"]["deadline"] - before
    assert moved.total_seconds() == pytest.approx(36000, abs=5)
    assert detail["durations"]["waiting_requester_seconds"] == pytest.approx(36000, abs=5)
    assert detail["durations"]["investigation_seconds"] < 5


def test_a_breach_is_not_hidden_by_a_pause(ops: Ops) -> None:
    ticket_id = ops.ticket(priority="P1", start=False)
    age(ops, ticket_id, hours=5)
    move(ticket_id, "awaiting_requester")
    check(ops, ticket_id, "breached")


@pytest.mark.parametrize("pause", [False, True])
def test_approval_pause_is_a_policy(ops: Ops, ops_db: Any, pause: bool) -> None:
    ops_db(SLA_PAUSE_FOR_APPROVAL=pause)
    ticket_id = ops.ticket(start=False)
    move(ticket_id, "awaiting_approval")
    check(ops, ticket_id, "paused" if pause else "on_track")


def test_the_clock_stops_when_resolved_and_restarts_when_reopened(ops: Ops) -> None:
    ticket_id = ops.ticket(priority="P1", start=False)
    move(ticket_id, "resolved", resolution="done")
    with database.transaction() as session:
        later = models.utcnow() + timedelta(days=30)
        ticket = session.get(models.Ticket, ticket_id)
        assert sla_service.describe(ticket, later)["status"] == "on_track"
    assert ops.get(ticket_id)["durations"]["resolution_seconds"] is not None
    move(ticket_id, "open")
    with database.transaction() as session:
        ticket = session.get(models.Ticket, ticket_id)
        assert sla_service.describe(ticket, later)["status"] == "breached"


def test_first_response_ignores_internal_notes(ops: Ops) -> None:
    ticket_id = ops.ticket(start=False)

    def add(sender: str, kind: str, internal: bool = False) -> None:
        with database.transaction() as session:
            ticket_service.add_message(
                session,
                ticket_service.lock_ticket(session, ticket_id),
                sender_type=sender,
                message_type=kind,
                message="x",
                is_internal=internal,
            )

    add("staff", "note", internal=True)
    add("requester", "reply")
    add("agent", "investigation", internal=True)
    assert ops.get(ticket_id)["durations"]["first_response_seconds"] is None
    add("staff", "reply")
    assert ops.get(ticket_id)["durations"]["first_response_seconds"] is not None


def test_overview_matches_the_database(api: Any, ops: Ops) -> None:
    admin = api.staff()
    empty = admin("GET", "/api/admin/overview").json()
    assert empty["totals"]["total"] == 0 and empty["execution_success_rate"] is None
    assert empty["average_resolution_seconds"] is None and len(empty["volume"]) == 30

    solved, waiting = ops.ticket(priority="P1"), ops.ticket(category="Printer")
    ops.drain()
    ops.decide(solved, ops.user(email="b@example.com"))
    ops.drain()
    late = ops.ticket(priority="P1", start=False)
    age(ops, late, days=2)

    body = admin("GET", "/api/admin/overview").json()
    totals = body["totals"]
    assert (totals["total"], totals["open"], totals["resolved"]) == (3, 2, 1)
    assert totals["pending_approvals"] == 1 and totals["sla_breaches"] == 1
    assert body["execution_success_rate"] == 1.0 and body["executions_finished"] == 1
    assert sum(day["count"] for day in body["volume"]) == 3
    assert {c["key"]: c["count"] for c in body["by_priority"]} == {
        "P1": 2,
        "P2": 0,
        "P3": 1,
        "P4": 0,
    }
    runs = admin("GET", "/api/admin/runs").json()
    assert [r["workflow_status"] for r in runs["items"]] == ["waiting_approval", "completed"]
    assert admin("GET", "/api/admin/runs?active_only=true").json()["total"] == 1
    first = admin("GET", "/api/admin/sla").json()["items"]
    assert [item["id"] for item in first] == [str(late), str(waiting)]  # most urgent first


def test_worker_health(api: Any, ops: Ops) -> None:
    assert api.get("/health/ready").json()["worker"] == "not_running"
    ops.worker._housekeeping()
    response = api.get("/health/ready")
    assert response.status_code == 200 and response.json()["worker"] == "ok"


def test_dashboard_requests_make_few_database_trips(api: Any, ops: Ops) -> None:
    """The database can be far away, so every extra statement is a visible delay."""
    ticket_id = ops.ticket()
    ops.drain()
    staff = api.staff()
    statements: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(database.get_engine(), "before_cursor_execute", count)
    for path, limit in (
        ("/api/auth/me", 1),
        ("/api/admin/overview", 5),
        ("/api/tickets", 2),
        ("/api/admin/activity", 2),
        (f"/api/tickets/{ticket_id}", 9),
    ):
        statements.clear()
        assert staff("GET", path).status_code == 200
        assert len(statements) <= limit, (path, statements)


def test_idle_connections_are_checked_before_use(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(database, "IDLE_CHECK_S", 0)
    with database.transaction() as session:
        pid = session.scalar(text("SELECT pg_backend_pid()"))
    with psycopg.connect(database.checkpoint_url(), autocommit=True) as other:  # as Neon would
        other.execute("SELECT pg_terminate_backend(%s)", (pid,))
    with database.transaction() as session:
        assert session.scalar(text("SELECT 1")) == 1


def test_transactions_still_have_a_time_limit(ops_db: Any) -> None:
    with database.transaction() as session:
        assert session.scalar(text("SHOW statement_timeout")) == "30s"
    with database.read() as session:
        assert session.scalar(text("SHOW statement_timeout")) != "30s"  # it never leaks
