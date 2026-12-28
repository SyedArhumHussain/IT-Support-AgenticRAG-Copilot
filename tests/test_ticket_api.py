"""Ticket creation, lists, the requester's view and the workflow over HTTP."""

from __future__ import annotations

import re
import threading
from typing import Any

import pytest
from conftest import Ops, investigation
from sqlalchemy import make_url, text

from it_copilot.core import database
from it_copilot.operations import models
from it_copilot.services import ticket_service

BASIC = {"first_name": "Sara", "last_name": "Khan", "issue": "My VPN will not connect.\nSince 9."}
FULL = {
    **BASIC,
    "title": "VPN down",
    "category": "Network / VPN",
    "priority": "P2",
    "email": "sara@example.com",
    "department": "Finance",
}


def assert_error(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message", "request_id"} and body["error"] == code
    return body


def create(api: Any, **fields: Any) -> dict[str, Any]:
    response = api.post("/api/tickets", json={**FULL, **fields})
    assert response.status_code == 200, response.text
    return response.json()


def test_the_original_form_still_works(api: Any) -> None:
    body = api.post("/api/tickets", json=BASIC).json()
    assert set(body) == {"request_id", "ticket_id", "ticket_number", "access_token"}
    assert re.fullmatch(r"IT-\d{4}-000001", body["ticket_number"])
    ticket = api.staff()("GET", f"/api/tickets/{body['ticket_id']}").json()
    assert ticket["title"] == "My VPN will not connect."
    assert ticket["category"] == "Other" and ticket["priority"] == "P3"
    assert ticket["requester_name"] == "Sara Khan" and ticket["status"] == "open"


def test_creation_does_not_wait_for_the_agent(api: Any, ops: Ops) -> None:
    create(api)
    assert ops.model.calls == []
    (run,) = ops.rows(models.OperationsRun)
    assert run.workflow_status == "queued" and run.needs_work


def test_auto_start_can_be_switched_off(api: Any, ops: Ops, ops_db: Any) -> None:
    ops_db(OPERATIONS_AUTO_START=False)
    ticket_id = create(api)["ticket_id"]
    assert ops.rows(models.OperationsRun) == []
    staff = api.staff("it_support")
    assert staff("POST", f"/api/tickets/{ticket_id}/operations/start").status_code == 202
    again = staff("POST", f"/api/tickets/{ticket_id}/operations/start")
    assert_error(again, 409, "conflict")


def test_ticket_numbers_are_unique_under_load(ops: Ops) -> None:
    numbers: list[str] = []

    def make() -> None:
        for _ in range(5):
            with database.transaction() as session:
                ticket, _ = ticket_service.create_ticket(
                    session, requester_name="A", description="Something is broken."
                )
                numbers.append(ticket.ticket_number)

    threads = [threading.Thread(target=make) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(int(number[-6:]) for number in numbers) == list(range(1, 41))


@pytest.mark.parametrize(
    "change",
    [{"category": "Nonsense"}, {"priority": "P9"}, {"email": "nope"}, {"title": "x" * 161}],
)
def test_invalid_fields(api: Any, ops: Ops, change: dict[str, str]) -> None:
    assert_error(api.post("/api/tickets", json={**FULL, **change}), 422, "validation_error")
    assert ops.rows(models.Ticket) == []


def test_custom_categories(api: Any, ops_db: Any) -> None:
    ops_db(TICKET_CATEGORIES=["Tills", "Radios"])
    assert api.get("/api/ticket-options").json() == {
        "tracking": True,
        "categories": ["Tills", "Radios"],
    }
    assert create(api, category="Tills")["ticket_number"]
    assert_error(api.post("/api/tickets", json=FULL), 422, "validation_error")
    assert api.post("/api/tickets", json=BASIC).status_code == 200


def test_database_outage_is_a_503_and_not_a_false_success(api: Any, ops_db: Any) -> None:
    ops_db(DATABASE_URL="postgresql://nobody:hidden-pw@127.0.0.1:1/none")
    database.dispose()
    response = api.post("/api/tickets", json=FULL)
    assert_error(response, 503, "database_unavailable")
    assert "hidden-pw" not in response.text
    assert api.get("/health").json() == {"status": "ok"}
    ready = api.get("/health/ready")
    assert ready.status_code == 503 and ready.json()["database"] == "unavailable"


def test_missing_migrations_are_reported_clearly(api: Any, ops_db: Any, pg_schema: str) -> None:
    with (
        database.get_engine()
        .connect()
        .execution_options(isolation_level="AUTOCOMMIT") as connection
    ):
        connection.execute(text("DROP DATABASE IF EXISTS unmigrated"))
        connection.execute(text("CREATE DATABASE unmigrated"))
    database.dispose()
    url = make_url(pg_schema).set(database="unmigrated")
    ops_db(DATABASE_URL=url.render_as_string(hide_password=False))
    assert_error(api.post("/api/tickets", json=FULL), 503, "database_not_ready")
    assert api.get("/health/ready").json()["database"] == "needs_migration"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("ep-a-1-pooler.c-2.us-east-2.aws.neon.tech", "ep-a-1.c-2.us-east-2.aws.neon.tech"),
        ("ep-a-1.us-east-2.aws.neon.tech", "ep-a-1.us-east-2.aws.neon.tech"),
        ("db-pooler.example.com", "db-pooler.example.com"),
    ],
)
def test_migrations_skip_the_neon_pooler(use_settings: Any, host: str, expected: str) -> None:
    use_settings(DATABASE_URL=f"postgresql://u:p@{host}/app?sslmode=require")
    url = database.migration_url()
    assert (url.host, url.database, url.query["sslmode"]) == (expected, "app", "require")


def test_list_filters_sorting_and_pages(api: Any) -> None:
    create(api, title="VPN down", priority="P1")
    create(api, title="Printer jam 100%", category="Printer", priority="P3")
    create(api, title="Another printer", category="Printer", priority="P4")
    get = api.staff("viewer")

    def titles(query: str) -> list[str]:
        response = get("GET", f"/api/tickets?{query}")
        assert response.status_code == 200, response.text
        return [item["title"] for item in response.json()["items"]]

    assert titles("") == ["Another printer", "Printer jam 100%", "VPN down"]
    assert titles("category=Printer&priority=P4") == ["Another printer"]
    assert titles("search=000001") == ["VPN down"]
    assert titles("search=100%25") == ["Printer jam 100%"]  # % is not a wildcard
    assert titles("sort=priority&order=asc")[0] == "VPN down"
    assert titles("status=resolved") == [] and len(titles("status=open")) == 3
    assert len(titles("sla_status=on_track")) == 3 and titles("sla_status=breached") == []
    page = get("GET", "/api/tickets?page=2&page_size=2").json()
    assert (page["total"], page["page"], len(page["items"])) == (3, 2, 1)
    assert "access_token" not in str(page) and "access_token_hash" not in str(page)
    assert_error(get("GET", "/api/tickets?sort=password"), 422, "validation_error")
    assert_error(get("GET", "/api/tickets?page_size=1000"), 422, "validation_error")


# ---------------------------------------------------------------- requester


def test_requester_sees_only_their_own_public_messages(api: Any, ops: Ops) -> None:
    ops.model.investigations = [investigation("ask", "Which error?"), investigation("propose")]
    mine, other = create(api), create(api)
    path = f"/api/tickets/{mine['ticket_id']}"
    headers = {"X-Ticket-Token": mine["access_token"]}
    ops.drain()
    api.staff()("POST", f"{path}/messages", json={"message": "secret note", "is_internal": True})

    body = api.get(f"{path}/messages", headers=headers).json()
    assert [m["message_type"] for m in body["messages"]] == ["question"]
    assert "secret note" not in str(body)
    question = body["pending_question_id"]

    wrong = {"X-Ticket-Token": other["access_token"]}
    assert_error(api.get(f"{path}/messages", headers=wrong), 404, "not_found")
    assert_error(api.get(f"{path}/messages"), 401, "unauthorized")
    assert_error(api.get(path, headers=headers), 401, "unauthorized")  # staff detail
    assert_error(
        api.post(f"{path}/operations/approve", headers=headers, json={}), 401, "unauthorized"
    )

    answer = {"question_id": question, "answer": "Error 809"}
    assert api.post(f"{path}/operations/respond", headers=headers, json=answer).status_code == 202
    again = api.post(f"{path}/operations/respond", headers=headers, json=answer)
    assert_error(again, 409, "conflict")
    ops.drain()
    detail = ops.get(mine["ticket_id"])
    assert detail["status"] == "awaiting_approval"
    reply = next(m for m in detail["messages"] if m["message_type"] == "answer")
    assert reply["sender_type"] == "requester" and reply["message"] == "Error 809"


def test_requester_cannot_post_internal_notes(api: Any) -> None:
    ticket = create(api)
    response = api.post(
        f"/api/tickets/{ticket['ticket_id']}/messages",
        headers={"X-Ticket-Token": ticket["access_token"]},
        json={"message": "hello", "is_internal": True},
    )
    assert response.status_code == 201
    assert response.json()["is_internal"] is False
    assert response.json()["sender_type"] == "requester"


def test_requester_sees_when_a_ticket_is_completed(api: Any) -> None:
    done, still_open, foreign = create(api), create(api, title="Printer"), create(api)
    path = f"/api/tickets/{done['ticket_id']}"
    headers = {"X-Ticket-Token": done["access_token"]}
    keys = [{"id": t["ticket_id"], "token": t["access_token"]} for t in (done, still_open)]
    keys.append({"id": foreign["ticket_id"], "token": done["access_token"]})  # wrong code
    staff = api.staff("it_support")
    patch = {"status": "resolved", "resolution": "Replaced the cable."}
    assert staff("PATCH", path, json=patch).status_code == 200

    found = api.post("/api/tickets/mine", json={"tickets": keys}).json()
    mine = {ticket["id"]: ticket for ticket in found}
    assert set(mine) == {done["ticket_id"], still_open["ticket_id"]}
    assert set(found[0]) == {"id", "title", "status", "closed_at"}
    assert mine[done["ticket_id"]]["status"] == "resolved" and mine[done["ticket_id"]]["closed_at"]
    assert mine[still_open["ticket_id"]]["closed_at"] is None

    body = api.get(f"{path}/messages", headers=headers).json()
    assert body["resolution"] == "Replaced the cable." and body["closed_at"]
    late = {"message": "One more thing"}
    refused = api.post(f"{path}/messages", headers=headers, json=late)
    assert "new ticket" in assert_error(refused, 409, "conflict")["message"]
    assert staff("POST", f"{path}/messages", json=late).status_code == 201

    assert staff("PATCH", path, json={"status": "open"}).status_code == 200
    assert api.post(f"{path}/messages", headers=headers, json=late).status_code == 201


def test_my_tickets_limits(api: Any) -> None:
    assert api.post("/api/tickets/mine", json={"tickets": []}).json() == []
    ticket = create(api)
    key = {"id": ticket["ticket_id"], "token": ticket["access_token"]}
    response = api.post("/api/tickets/mine", json={"tickets": [key] * 51})
    assert_error(response, 422, "validation_error")


# ---------------------------------------------------------------- workflow over HTTP


def test_approve_over_http_then_execute(api: Any, ops: Ops) -> None:
    path = f"/api/tickets/{create(api)['ticket_id']}"
    ops.drain()
    admin = api.staff()
    (item,) = admin("GET", "/api/admin/approvals").json()
    decision = {"proposal_id": item["id"], "proposal_version": item["proposal_version"]}
    stale = {**decision, "proposal_version": 7}
    assert_error(admin("POST", f"{path}/operations/approve", json=stale), 409, "conflict")
    assert admin("POST", f"{path}/operations/approve", json=decision).status_code == 202
    assert ops.rows(models.ActionExecution) == []  # the request itself runs nothing
    assert_error(admin("POST", f"{path}/operations/approve", json=decision), 409, "conflict")
    ops.drain()
    assert admin("GET", path).json()["status"] == "resolved"
    (execution,) = admin("GET", "/api/admin/executions").json()["items"]
    assert execution["execution_status"] == "succeeded"
    assert execution["verification_status"] == "passed"
    assert len(admin("GET", f"{path}/operations/history").json()) == 1


def test_reject_needs_a_reason(api: Any, ops: Ops) -> None:
    path = f"/api/tickets/{create(api)['ticket_id']}"
    ops.drain()
    admin = api.staff()
    pending = admin("GET", f"{path}/operations").json()["pending_proposal"]
    decision = {"proposal_id": pending["id"], "proposal_version": 1}
    assert_error(admin("POST", f"{path}/operations/reject", json=decision), 422, "validation_error")
    decision["comments"] = "Not needed"
    assert admin("POST", f"{path}/operations/reject", json=decision).status_code == 202
    ops.drain()
    assert admin("GET", path).json()["status"] == "rejected"


def test_editing_a_ticket(api: Any, ops: Ops) -> None:
    path = f"/api/tickets/{create(api, priority='P4')['ticket_id']}"
    staff = api.staff("it_support")
    me = staff("GET", "/api/auth/me").json()["user"]["id"]
    before = staff("GET", path).json()
    changed = staff("PATCH", path, json={"priority": "P1", "assigned_admin_id": me}).json()
    assert changed["priority"] == "P1" and changed["assigned_admin_name"] == "it_support"
    assert changed["sla"]["deadline"] < before["sla"]["deadline"]
    entry = next(a for a in changed["activity"] if a["activity_type"] == "ticket_updated")
    assert entry["details"]["changes"]["priority"] == {"from": "P4", "to": "P1"}

    for bad in ({"status": "executing"}, {"ticket_number": "X"}, {"category": "Nope"}):
        assert_error(staff("PATCH", path, json=bad), 422, "validation_error")
    assert_error(staff("PATCH", path, json={"status": "resolved"}), 422, "validation_error")
    done = staff("PATCH", path, json={"status": "resolved", "resolution": "Fixed by phone."})
    assert done.json()["status"] == "resolved" and done.json()["agent_status"] == "cancelled"
    reopened = staff("PATCH", path, json={"status": "open"}).json()
    assert reopened["status"] == "open" and reopened["resolved_at"] is None
