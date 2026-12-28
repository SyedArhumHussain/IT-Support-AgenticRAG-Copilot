"""Login, sessions, CSRF and what each role may do. Checked on the server for every endpoint."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from conftest import PASSWORD, Ops, Staff
from sqlalchemy import update

from it_copilot.api import auth_routes
from it_copilot.core import database, security
from it_copilot.main import app
from it_copilot.operations import models

ID = uuid.uuid4()
DECISION = {"proposal_id": str(ID), "proposal_version": 1, "comments": "x"}
# endpoint -> the roles that get past authorization
EVERYONE = {"admin", "it_support", "approver", "viewer"}
ENDPOINTS: list[tuple[str, str, Any, set[str]]] = [
    ("GET", "/api/tickets", None, EVERYONE),
    ("GET", f"/api/tickets/{ID}", None, EVERYONE),
    ("GET", f"/api/tickets/{ID}/messages", None, EVERYONE),
    ("GET", f"/api/tickets/{ID}/operations", None, EVERYONE),
    ("GET", f"/api/tickets/{ID}/operations/history", None, EVERYONE),
    ("GET", "/api/admin/overview", None, EVERYONE),
    ("GET", "/api/admin/approvals", None, EVERYONE),
    ("GET", "/api/admin/executions", None, EVERYONE),
    ("GET", "/api/admin/activity", None, EVERYONE),
    ("GET", "/api/admin/runs", None, EVERYONE),
    ("GET", "/api/admin/sla", None, EVERYONE),
    ("GET", "/api/admin/settings", None, EVERYONE),
    ("GET", "/api/admin/staff", None, EVERYONE),
    ("PATCH", f"/api/tickets/{ID}", {"priority": "P1"}, {"admin", "it_support"}),
    ("POST", f"/api/tickets/{ID}/messages", {"message": "x"}, {"admin", "it_support"}),
    ("POST", f"/api/tickets/{ID}/operations/start", None, {"admin", "it_support"}),
    ("POST", f"/api/tickets/{ID}/operations/resume", None, {"admin", "it_support"}),
    (
        "POST",
        f"/api/tickets/{ID}/operations/respond",
        {"question_id": str(ID), "answer": "x"},
        {"admin", "it_support"},
    ),
    ("POST", f"/api/tickets/{ID}/operations/approve", DECISION, {"admin", "approver"}),
    ("POST", f"/api/tickets/{ID}/operations/reject", DECISION, {"admin", "approver"}),
    ("GET", "/api/admin/users", None, {"admin"}),
    ("PATCH", f"/api/admin/users/{ID}", {"is_active": False}, {"admin"}),
]


def test_every_endpoint_by_role(api: Any) -> None:
    for method, path, body, allowed in ENDPOINTS:
        assert api.request(method, path, json=body).status_code == 401, (method, path)
        for role in EVERYONE:
            status = api.staff(role)(method, path, json=body).status_code
            if role in allowed:
                assert status in (200, 404), (role, method, path, status)
            else:
                assert status == 403, (role, method, path, status)


def test_every_operations_route_is_in_the_table(api: Any) -> None:
    """A new endpoint cannot be added without deciding who may use it."""
    public = {
        ("POST", "/api/tickets"),
        ("GET", "/api/ticket-options"),
        ("POST", "/api/chat"),
        ("POST", "/api/ingest"),
        ("POST", "/api/auth/login"),
        ("GET", "/api/auth/me"),
        ("POST", "/api/auth/logout"),
        ("POST", "/api/admin/users"),  # covered by test_user_management
        ("POST", "/api/tickets/mine"),  # needs access codes; covered in test_ticket_api
    }
    covered = {(method, path.replace(str(ID), "{id}")) for method, path, _, _ in ENDPOINTS}
    for path, methods in app.openapi()["paths"].items():
        if path.startswith("/api/"):
            plain = path.replace("{ticket_id}", "{id}").replace("{user_id}", "{id}")
            for method in methods:
                assert (method.upper(), plain) in covered | public


def test_cookie_and_stored_values(api: Any, ops: Ops, ops_db: Any) -> None:
    ops.user()
    login = {"email": "ADMIN@example.com ", "password": PASSWORD}
    response = api.post("/api/auth/login", json=login)
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Secure" not in cookie
    token = response.cookies[auth_routes.COOKIE]
    (stored,) = ops.rows(models.AdminSession)
    (user,) = ops.rows(models.AdminUser)
    assert token != stored.token_hash and PASSWORD not in user.password_hash
    assert "password" not in response.text
    ops_db(APP_ENV="production")
    assert "Secure" in api.post("/api/auth/login", json=login).headers["set-cookie"]


def test_changes_need_the_csrf_header(api: Any) -> None:
    admin = api.staff()
    path = f"/api/tickets/{ID}/operations/start"
    for headers in ({}, {"X-CSRF-Token": "wrong"}):
        response = admin("POST", path, headers=headers)
        assert response.status_code == 403 and response.json()["error"] == "csrf_failed"
    assert admin("GET", "/api/tickets", headers={}).status_code == 200


def test_bad_logins_look_the_same_and_are_limited(api: Any, ops: Ops) -> None:
    ops.user()
    wrong = [
        api.post("/api/auth/login", json={"email": email, "password": "wrong-password"})
        for email in ("admin@example.com", "nobody@example.com")
    ]
    assert [r.status_code for r in wrong] == [401, 401]
    assert wrong[0].json()["message"] == wrong[1].json()["message"]
    for _ in range(auth_routes.LOGIN_ATTEMPTS_PER_ACCOUNT):
        last = api.post(
            "/api/auth/login", json={"email": "admin@example.com", "password": "wrong-password"}
        )
    assert last.status_code == 429 and int(last.headers["Retry-After"]) > 0


def test_sessions_end(api: Any, ops: Ops) -> None:
    admin, viewer = api.staff(), api.staff("viewer")
    assert admin("POST", "/api/auth/logout").status_code == 204
    assert admin("GET", "/api/tickets").status_code == 401

    with database.transaction() as session:
        session.execute(update(models.AdminSession).values(expires_at=models.utcnow()))
    assert viewer("GET", "/api/tickets").status_code == 401


def test_a_role_change_applies_to_open_sessions(api: Any, ops: Ops) -> None:
    approver = api.staff("approver")
    with database.transaction() as session:
        session.execute(update(models.AdminUser).values(role="viewer"))
    path = f"/api/tickets/{ID}/operations/approve"
    assert approver("POST", path, json=DECISION).status_code == 403


def test_user_management(api: Any, ops: Ops) -> None:
    admin = api.staff()
    new = {"email": "New@Example.com", "name": "New", "role": "viewer", "password": PASSWORD}
    assert api.staff("it_support")("POST", "/api/admin/users", json=new).status_code == 403
    created = admin("POST", "/api/admin/users", json=new)
    assert created.status_code == 201 and created.json()["email"] == "new@example.com"
    assert admin("POST", "/api/admin/users", json=new).status_code == 409
    weak = {**new, "email": "a@b.co", "password": "short"}
    assert admin("POST", "/api/admin/users", json=weak).status_code == 422

    signed_in = Staff(app, "new@example.com")
    path = f"/api/admin/users/{created.json()['id']}"
    assert admin("PATCH", path, json={"is_active": False}).json()["is_active"] is False
    assert signed_in("GET", "/api/tickets").status_code == 401

    me = admin("GET", "/api/auth/me").json()["user"]["id"]
    for change in ({"role": "viewer"}, {"is_active": False}):  # never lock everyone out
        assert admin("PATCH", f"/api/admin/users/{me}", json=change).status_code == 409
    activity = admin("GET", "/api/admin/activity").text
    assert "user_created" in activity and PASSWORD not in activity


def test_operations_are_off_without_a_database(use_settings: Any) -> None:
    from fastapi.testclient import TestClient

    use_settings()
    with TestClient(app) as client:
        for path in ("/api/tickets", "/api/admin/overview", "/api/auth/me"):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["error"] == "operations_not_configured"
        assert client.get("/health/ready").json()["database"] == "not_configured"
        assert client.get("/api/ticket-options").json() == {"tracking": False, "categories": []}


@pytest.mark.parametrize("stored", ["", "scrypt$1$2", "plain", "scrypt$x$8$3$AA==$AA=="])
def test_password_hashing(stored: str) -> None:
    hashed = security.hash_password(PASSWORD)
    assert security.verify_password(PASSWORD, hashed)
    assert not security.verify_password(PASSWORD + "x", hashed)
    assert hashed != security.hash_password(PASSWORD)
    assert not security.verify_password(PASSWORD, stored)
    assert not security.verify_password(PASSWORD, security.DUMMY_HASH)
