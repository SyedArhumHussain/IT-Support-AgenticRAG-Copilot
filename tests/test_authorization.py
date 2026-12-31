"""Login, sessions, CSRF and what each role may do. Checked on the server for every endpoint."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import PASSWORD, Ops, Staff
from fastapi.testclient import TestClient
from sqlalchemy import update

from it_copilot.api import auth_routes
from it_copilot.core import database, security
from it_copilot.main import app, asset_version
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
        ("GET", "/api/account"),  # website accounts: covered at the end of this file
        ("POST", "/api/account/signup"),
        ("POST", "/api/account/login"),
        ("POST", "/api/account/logout"),
        ("POST", "/api/account/verification-code"),
        ("POST", "/api/account/verify"),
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


# ---------------------------------------------------------------- website accounts (Neon Auth)

SIGN_UP = {"email": "Sam@Example.com", "name": "Sam", "password": PASSWORD}
TICKET = {"first_name": "Sam", "last_name": "Lee", "issue": "The VPN times out at home."}


class FakeNeonAuth:
    """The few Better Auth endpoints the app uses, behind the app's real HTTP client."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, str] = {}
        self.requests: list[httpx.Request] = []
        self.status: int | None = None  # answer everything with this error

    def _user(self, email: str) -> dict[str, Any]:
        return {k: v for k, v in self.users[email].items() if k != "password"}

    def _open(self, email: str) -> httpx.Response:
        value = f"session{len(self.sessions):020d}.sig%2Bnature%3D"
        self.sessions[value] = email
        cookie = f"{auth_routes.NEON_COOKIE}={value}; Path=/; HttpOnly; Secure; SameSite=None"
        return httpx.Response(
            200, json={"token": "t", "user": self._user(email)}, headers={"Set-Cookie": cookie}
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status:
            return httpx.Response(self.status, json={"message": "internal detail"})
        assert request.headers["origin"] == "https://auth.test"
        path = request.url.path.removeprefix("/db/auth")
        body = json.loads(request.content or b"{}")
        cookie = request.headers.get("cookie", "").removeprefix(auth_routes.NEON_COOKIE + "=")
        if path == "/sign-up/email":
            if body["email"] in self.users:
                return httpx.Response(422, json={"code": "USER_ALREADY_EXISTS_USE_ANOTHER_EMAIL"})
            self.users[body["email"]] = {**body, "emailVerified": False, "banned": False}
            return self._open(body["email"])
        if path == "/sign-in/email":
            if self.users.get(body["email"], {}).get("password") != body["password"]:
                return httpx.Response(401, json={"code": "INVALID_EMAIL_OR_PASSWORD"})
            return self._open(body["email"])
        if path == "/get-session":
            email = self.sessions.get(cookie)
            body = {"user": self._user(email)} if email else None
            return httpx.Response(200, content=json.dumps(body))
        if path == "/email-otp/send-verification-otp":
            return httpx.Response(200, json={"success": True})
        if path == "/email-otp/verify-email":
            if body["otp"] != "123456":
                return httpx.Response(400, json={"code": "INVALID_OTP"})
            self.users[body["email"]]["emailVerified"] = True
            return httpx.Response(200, json={"status": True})
        assert path == "/sign-out"
        self.sessions.pop(cookie, None)
        return httpx.Response(200, json={"success": True})


ACCOUNTS = {"NEON_AUTH_BASE_URL": "https://auth.test/db/auth"}


@pytest.fixture
def neon(monkeypatch: pytest.MonkeyPatch) -> FakeNeonAuth:
    fake = FakeNeonAuth()
    monkeypatch.setattr(auth_routes.get_auth_client(), "_transport", httpx.MockTransport(fake))
    return fake


@pytest.fixture
def site(neon: FakeNeonAuth, api: Any, ops_db: Any) -> Iterator[Any]:
    ops_db(**ACCOUNTS, OPERATIONS_AUTO_START=False)
    yield api


def test_the_website_needs_an_account(site: Any) -> None:
    for path, body in (("/api/chat", {"question": "hello"}), ("/api/tickets", TICKET)):
        response = site.post(path, json=body)
        assert response.status_code == 401 and response.json()["error"] == "sign_in_required"
    assert site.get("/api/account").json() == {"required": True, "account": None, "staff": None}
    site.cookies.set(auth_routes.ACCOUNT_COOKIE, "x" * 40, path="/api")
    assert site.post("/api/tickets", json=TICKET).status_code == 401


def test_sign_up_use_the_website_and_sign_out(site: Any, ops: Ops) -> None:
    response = site.post("/api/account/signup", json=SIGN_UP)
    assert response.status_code == 201 and PASSWORD not in response.text
    cookie = response.headers.get_list("set-cookie")[-1]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    account = {"email": "sam@example.com", "name": "Sam", "email_verified": False}
    assert site.get("/api/account").json()["account"] == account

    # The ticket belongs to the signed-in person, whatever the form says.
    forged = {**TICKET, "email": "boss@example.com"}
    assert site.post("/api/tickets", json=forged).status_code == 200
    assert ops.rows(models.Ticket)[0].requester_email == "sam@example.com"
    assert site.get("/api/tickets").status_code == 401  # not staff

    token = site.cookies[auth_routes.ACCOUNT_COOKIE]
    assert site.post("/api/account/logout").status_code == 204
    site.cookies.set(auth_routes.ACCOUNT_COOKIE, token, path="/api")  # a copied cookie is dead
    assert site.post("/api/tickets", json=TICKET).status_code == 401
    activity = {row.activity_type: row.details for row in ops.rows(models.AdminActivity)}
    assert activity["website_sign_up"] == {"user": "sam@example.com"}


def test_sign_up_and_sign_in_errors(site: Any, neon: FakeNeonAuth) -> None:
    for bad in ({"password": "short"}, {"email": "nope"}, {"name": " "}):
        assert site.post("/api/account/signup", json={**SIGN_UP, **bad}).status_code == 422
    assert not neon.requests
    site.post("/api/account/signup", json=SIGN_UP)
    again = site.post("/api/account/signup", json=SIGN_UP)
    assert again.status_code == 409 and again.json()["error"] == "account_exists"
    wrong = {"email": "sam@example.com", "password": "wrong-password"}
    for _ in range(auth_routes.LOGIN_ATTEMPTS_PER_ACCOUNT - 2):
        assert site.post("/api/account/login", json=wrong).status_code == 401
    assert site.post("/api/account/login", json=wrong).status_code == 429


def test_staff_access_needs_a_verified_email(site: Any, ops: Ops) -> None:
    """Anyone can sign up with an admin's address, so that alone must give nothing."""
    ops.user()
    body = site.post("/api/account/signup", json={**SIGN_UP, "email": "admin@example.com"}).json()
    assert body["staff"] is None and auth_routes.COOKIE not in site.cookies
    assert site.get("/api/tickets").status_code == 401

    assert site.post("/api/account/verification-code").status_code == 204
    assert site.post("/api/account/verify", json={"code": "000000"}).status_code == 422
    assert site.get("/api/tickets").status_code == 401
    verified = site.post("/api/account/verify", json={"code": "123456"}).json()
    assert verified["staff"]["user"]["role"] == "admin"
    assert site.get("/api/tickets").status_code == 200

    # The next person on this browser does not inherit the staff session.
    assert site.post("/api/account/signup", json=SIGN_UP).json()["staff"] is None
    assert site.get("/api/tickets").status_code == 401
    assert not ops.rows(models.AdminSession)

    # Signing in again is enough once verified, until the staff account is disabled.
    login = {"email": "admin@example.com", "password": PASSWORD}
    assert site.post("/api/account/login", json=login).json()["staff"]
    with database.transaction() as session:
        session.execute(update(models.AdminUser).values(is_active=False))
    assert site.get("/api/tickets").status_code == 401
    assert site.post("/api/account/login", json=login).json()["staff"] is None


def test_sign_in_with_the_staff_password_opens_the_dashboard(site: Any, ops: Ops) -> None:
    ops.user()
    login = {"email": "admin@example.com", "password": PASSWORD}
    site.post("/api/account/signup", json={**SIGN_UP, "email": login["email"]})
    assert site.post("/api/account/login", json=login).json()["staff"]["user"]["role"] == "admin"


def test_staff_password_also_opens_the_website(site: Any, ops: Ops) -> None:
    ops.user()
    site.post("/api/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert site.post("/api/tickets", json=TICKET).status_code == 200


def test_sessions_never_mix_and_neon_is_not_asked_every_time(site: Any, neon: FakeNeonAuth) -> None:
    site.post("/api/account/signup", json=SIGN_UP)
    with TestClient(app) as other:  # same server, no cookie
        assert other.get("/api/account").json()["account"] is None
        other.post("/api/account/login", json={"email": "x@example.com", "password": "wrong"})
    assert "cookie" not in neon.requests[-1].headers
    assert not auth_routes.get_auth_client().cookies.jar
    before = len(neon.requests)
    for _ in range(3):
        site.get("/api/account")
    assert len(neon.requests) == before + 1


def test_neon_auth_outage(site: Any, neon: FakeNeonAuth) -> None:
    site.post("/api/account/signup", json=SIGN_UP)
    auth_routes._account_cache.clear()
    neon.status = 500
    response = site.post("/api/tickets", json=TICKET)  # closed, never open, during an outage
    assert response.status_code == 503 and response.json()["error"] == "auth_unavailable"
    assert "internal detail" not in response.text
    neon.status = 429
    assert site.get("/api/account").headers["Retry-After"]


def test_accounts_work_without_a_database(neon: FakeNeonAuth, use_settings: Any) -> None:
    use_settings(**ACCOUNTS)
    with TestClient(app) as client:
        assert client.post("/api/tickets", json=TICKET).status_code == 401
        assert client.post("/api/account/signup", json=SIGN_UP).status_code == 201
        assert client.post("/api/tickets", json=TICKET).status_code == 200


def test_browsers_get_new_files_after_a_deploy(use_settings: Any) -> None:
    use_settings()
    with TestClient(app) as client:
        page = client.get("/")
        assert page.headers["Cache-Control"] == "no-cache"
        links = re.findall(
            r'(?:src|href|data-icons)="(/static/[^"#]+\.(?:js|css|svg)[^"#]*)', page.text
        )
        assert len(set(links)) == 4 and all(f"?v={asset_version()}" in link for link in links)
        for link in set(links):
            response = client.get(link)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-cache" and response.headers["ETag"]


def test_accounts_are_off_by_default(use_settings: Any) -> None:
    use_settings()
    with TestClient(app) as client:
        assert client.get("/api/account").json()["required"] is False
        assert client.post("/api/account/signup", json=SIGN_UP).status_code == 503
        assert client.post("/api/tickets", json=TICKET).status_code == 200
