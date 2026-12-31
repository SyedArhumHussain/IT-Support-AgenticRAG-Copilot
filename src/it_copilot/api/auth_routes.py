"""Website accounts, staff login, and the dependencies that protect every endpoint.

The browser holds a random session token in an HttpOnly, SameSite=Strict cookie; the
database holds only its hash. Requests that change anything also need the CSRF header.

Website accounts live in Neon Auth (managed Better Auth). The browser talks only to this app,
which calls Neon Auth and keeps its session token in a second HttpOnly cookie. An account whose
VERIFIED email belongs to active staff also gets a staff session; roles stay in `admin_users`.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Callable
from functools import lru_cache
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response

from it_copilot.api.routes import APIError, SlidingWindowRateLimiter
from it_copilot.core import config, database, security
from it_copilot.core.logging import get_logger
from it_copilot.operations import schemas
from it_copilot.operations.models import AdminUser
from it_copilot.services import admin_service, ticket_service

log = get_logger(__name__)

COOKIE = "itops_session"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# Slows password guessing: per address, and per account from any address.
LOGIN_ATTEMPTS_PER_ADDRESS = 20
LOGIN_ATTEMPTS_PER_ACCOUNT = 10
LOGIN_WINDOW_S = 900.0


def require_database() -> None:
    if not database.is_configured():
        raise APIError(
            503,
            "operations_not_configured",
            "The operations dashboard is not configured (DATABASE_URL is missing).",
        )


router = APIRouter(prefix="/api/auth", tags=["auth"], dependencies=[Depends(require_database)])


def new_limiters() -> tuple[SlidingWindowRateLimiter, SlidingWindowRateLimiter]:
    return (
        SlidingWindowRateLimiter(LOGIN_ATTEMPTS_PER_ADDRESS, LOGIN_WINDOW_S),
        SlidingWindowRateLimiter(LOGIN_ATTEMPTS_PER_ACCOUNT, LOGIN_WINDOW_S),
    )


def optional_user(request: Request) -> AdminUser | None:
    """The signed-in user, if any. A valid cookie without the CSRF header is refused."""
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    with database.read() as session:
        user = admin_service.user_for_token(session, token)
    if user and request.method not in SAFE_METHODS:
        sent = request.headers.get("x-csrf-token", "")
        if not security.tokens_match(sent, security.csrf_token(token)):
            raise APIError(
                403, "csrf_failed", "Your session could not be confirmed. Reload the page."
            )
    return user


def require(permission: str) -> Callable[..., AdminUser]:
    """Dependency: signed in, and the role stored in the database has this permission."""

    def check(
        _: Annotated[None, Depends(require_database)],
        user: Annotated[AdminUser | None, Depends(optional_user)],
    ) -> AdminUser:
        if user is None:
            raise APIError(401, "unauthorized", "Sign in to continue.")
        if not security.has_permission(user.role, permission):
            raise APIError(403, "forbidden", "Your role does not allow this.")
        return user

    return check


def _session_out(user: AdminUser, token: str) -> dict[str, Any]:
    return {
        "user": user,
        "permissions": sorted(security.ROLE_PERMISSIONS[user.role]),
        "csrf_token": security.csrf_token(token),
    }


def _limit_attempts(request: Request, email: str) -> str:
    by_address, by_account = request.app.state.login_limiters
    address = request.client.host if request.client else "unknown"
    for limiter, key in ((by_address, address), (by_account, email)):
        if (retry_after := limiter.hit(key)) is not None:
            raise APIError(
                429,
                "rate_limited",
                "Too many sign-in attempts. Please wait and try again.",
                headers={"Retry-After": str(retry_after)},
            )
    return address


def _set_cookie(response: Response, name: str, value: str) -> None:
    settings = config.get_settings()
    response.set_cookie(
        name,
        value,
        max_age=settings.SESSION_HOURS * 3600,
        httponly=True,
        samesite="strict",
        secure=settings.is_production,
        path="/api",
    )


@router.post("/login", response_model=schemas.SessionOut)
def login(payload: schemas.LoginIn, request: Request, response: Response) -> dict[str, Any]:
    address = _limit_attempts(request, payload.email)
    with database.transaction() as session:
        user = admin_service.authenticate(session, payload.email, payload.password)
        if user is None:
            log.warning("Failed sign-in from %s", address)
            raise APIError(401, "invalid_credentials", "The email or password is incorrect.")
        token = admin_service.open_session(session, user)
    _set_cookie(response, COOKIE, token)
    return _session_out(user, token)


@router.get("/me", response_model=schemas.SessionOut)
def me(
    request: Request, user: Annotated[AdminUser, Depends(require(security.VIEW))]
) -> dict[str, Any]:
    return _session_out(user, request.cookies[COOKIE])


@router.post("/logout", status_code=204)
def logout(request: Request, _: Annotated[AdminUser, Depends(require(security.VIEW))]) -> Response:
    with database.transaction() as session:
        admin_service.close_session(session, request.cookies[COOKIE])
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path="/api")
    return response


class TicketAccess:
    """Who is asking about a ticket: signed-in staff, or the requester with its token."""

    def __init__(self, user: AdminUser | None) -> None:
        self.user = user

    @property
    def is_staff(self) -> bool:
        return self.user is not None

    @property
    def admin_id(self) -> uuid.UUID | None:
        return self.user.id if self.user else None

    def require(self, permission: str) -> None:
        if self.user and not security.has_permission(self.user.role, permission):
            raise APIError(403, "forbidden", "Your role does not allow this.")


def ticket_access(
    ticket_id: uuid.UUID,
    _: Annotated[None, Depends(require_database)],
    user: Annotated[AdminUser | None, Depends(optional_user)],
    x_ticket_token: Annotated[str | None, Header()] = None,
) -> TicketAccess:
    """An explicit ticket token wins, so the requester view stays limited even for staff."""
    from it_copilot.operations.models import Ticket

    if x_ticket_token:
        with database.read() as session:
            ticket = session.get(Ticket, ticket_id)
        expected = ticket.access_token_hash if ticket else ""
        if security.tokens_match(security.hash_token(x_ticket_token), expected):
            return TicketAccess(None)
        raise APIError(404, "not_found", "The ticket was not found.")
    if user is None:
        raise APIError(401, "unauthorized", "Sign in to continue.")
    return TicketAccess(user)


# ---------------------------------------------------------------- website accounts (Neon Auth)

account_router = APIRouter(prefix="/api/account", tags=["account"])

ACCOUNT_COOKIE = "loriva_account"
NEON_COOKIE = "__Secure-neon-auth.session_token"
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9._~%+/=-]{16,1024}")
# A session is checked with Neon at most this often, so a ban or remote sign-out takes this long.
ACCOUNT_CACHE_S = 60.0
ACCOUNT_CACHE_MAX = 5000
_account_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_account_lock = threading.Lock()


def accounts_enabled() -> bool:
    return bool(config.get_settings().NEON_AUTH_BASE_URL)


def require_accounts() -> None:
    if not accounts_enabled():
        raise APIError(503, "accounts_not_configured", "Website accounts are not configured.")


@lru_cache(maxsize=1)
def get_auth_client() -> httpx.Client:
    # One client serves everybody, so its jar must refuse cookies: a stored session would be
    # sent with the next person's request.
    jar = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
    return httpx.Client(timeout=config.NEON_AUTH_TIMEOUT_S, cookies=jar)


def _neon(method: str, path: str, cookie: str | None = None, body: Any = None) -> httpx.Response:
    """Call Neon Auth. Outages and its own rate limit become errors here; other 4xx are returned."""
    base = config.get_settings().NEON_AUTH_BASE_URL.rstrip("/")
    parts = urlsplit(base)
    # Better Auth requires an Origin it trusts; its own address always is.
    headers = {"Origin": f"{parts.scheme}://{parts.netloc}"}
    if cookie:
        headers["Cookie"] = f"{NEON_COOKIE}={cookie}"
    try:
        response = get_auth_client().request(method, base + path, headers=headers, json=body)
    except httpx.HTTPError as exc:
        log.warning("Neon Auth is unreachable (%s)", type(exc).__name__)
        raise _auth_unavailable() from exc
    if response.status_code == 429:
        raise APIError(
            429,
            "rate_limited",
            "Too many sign-in attempts. Please wait and try again.",
            headers={"Retry-After": "10"},
        )
    if response.status_code >= 500 or response.status_code in (404, 405):
        log.warning("Neon Auth answered HTTP %d", response.status_code)
        raise _auth_unavailable()
    return response


def _auth_unavailable() -> APIError:
    return APIError(503, "auth_unavailable", "Sign-in is unavailable. Please try again shortly.")


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise _auth_unavailable() from None
    return data if isinstance(data, dict) else {}


def _new_session(response: httpx.Response) -> str | None:
    """The signed session token Neon Auth set. Read from the header to keep it exactly as sent."""
    for header in response.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        value = rest.split(";", 1)[0]
        if name.strip() == NEON_COOKIE and _COOKIE_VALUE.fullmatch(value):
            return value
    return None


def _account_out(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "email": str(user.get("email") or "").lower(),
        "name": str(user.get("name") or ""),
        "email_verified": user.get("emailVerified") is True,
    }


def _forget(cookie: str | None) -> None:
    if cookie:
        with _account_lock:
            _account_cache.pop(security.hash_token(cookie), None)


def current_account(request: Request) -> dict[str, Any] | None:
    cookie = request.cookies.get(ACCOUNT_COOKIE, "")
    if not accounts_enabled() or not _COOKIE_VALUE.fullmatch(cookie):
        return None
    key, now = security.hash_token(cookie), time.monotonic()
    with _account_lock:
        cached = _account_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    response = _neon("GET", "/get-session", cookie)
    # An ended session is answered with 200 and `null`.
    user = _json(response).get("user") if response.is_success else None
    if not user or user.get("banned"):
        _forget(cookie)
        return None
    account = _account_out(user)
    with _account_lock:
        if len(_account_cache) >= ACCOUNT_CACHE_MAX:
            _account_cache.clear()
        _account_cache[key] = (now + ACCOUNT_CACHE_S, account)
    return account


def _staff_session(request: Request) -> tuple[AdminUser, str] | None:
    token = request.cookies.get(COOKIE)
    if not token or not database.is_configured():
        return None
    with database.read() as session:
        user = admin_service.user_for_token(session, token)
    return (user, token) if user else None


def require_account(request: Request) -> str | None:
    """Every visitor needs an account or a staff session. Does nothing when accounts are off."""
    if not accounts_enabled():
        return None
    if account := current_account(request):
        return account["email"]
    if staff := _staff_session(request):
        return staff[0].email
    raise APIError(401, "sign_in_required", "Sign in to continue.")


def _signed_in(
    request: Request,
    response: Response,
    account: dict[str, Any],
    cookie: str,
    activity: str,
    password: str | None = None,
) -> dict[str, Any]:
    """Set the cookies. Anyone can sign up with any address, so staff access needs a verified
    email, or `password` matching the staff account's own password."""
    staff = None
    if database.is_configured():
        with database.transaction() as session:
            if old := request.cookies.get(COOKIE):  # never keep the previous person's access
                admin_service.close_session(session, old)
            ticket_service.record_activity(session, activity, user=account["email"])
            user = None
            if account["email_verified"]:
                user = admin_service.active_user(session, account["email"])
            elif password:
                user = admin_service.authenticate(session, account["email"], password)
            if user:
                token = admin_service.open_session(session, user)
                staff = _session_out(user, token)
    if staff:
        _set_cookie(response, COOKIE, token)
    else:
        response.delete_cookie(COOKIE, path="/api")
    _set_cookie(response, ACCOUNT_COOKIE, cookie)
    return {"required": True, "account": account, "staff": staff}


@account_router.get("", response_model=schemas.AccountOut)
def account_status(request: Request) -> dict[str, Any]:
    """Who is signed in, if anyone, and whether the website needs an account at all."""
    staff = _staff_session(request)
    return {
        "required": accounts_enabled(),
        "account": current_account(request),
        "staff": _session_out(*staff) if staff else None,
    }


@account_router.post(
    "/signup",
    response_model=schemas.AccountOut,
    status_code=201,
    dependencies=[Depends(require_accounts)],
)
def sign_up(payload: schemas.SignUpIn, request: Request, response: Response) -> dict[str, Any]:
    _limit_attempts(request, payload.email)
    answer = _neon("POST", "/sign-up/email", body=payload.model_dump())
    data = _json(answer)
    if not answer.is_success:
        if str(data.get("code", "")).startswith("USER_ALREADY_EXISTS"):
            raise APIError(409, "account_exists", "An account with this email already exists.")
        raise APIError(
            422, "validation_error", "The account could not be created. Check your details."
        )
    cookie = _new_session(answer)
    if not cookie:  # only if the Neon project is changed to require verification first
        raise APIError(403, "verification_required", "Confirm your email address, then sign in.")
    return _signed_in(
        request, response, _account_out(data.get("user") or {}), cookie, "website_sign_up"
    )


@account_router.post(
    "/login", response_model=schemas.AccountOut, dependencies=[Depends(require_accounts)]
)
def sign_in(payload: schemas.LoginIn, request: Request, response: Response) -> dict[str, Any]:
    address = _limit_attempts(request, payload.email)
    answer = _neon("POST", "/sign-in/email", body=payload.model_dump())
    cookie = _new_session(answer)
    if not answer.is_success or not cookie:
        log.warning("Failed website sign-in from %s", address)
        raise APIError(401, "invalid_credentials", "The email or password is incorrect.")
    return _signed_in(
        request,
        response,
        _account_out(_json(answer).get("user") or {}),
        cookie,
        "website_sign_in",
        payload.password,
    )


def _own_account(request: Request) -> dict[str, Any]:
    account = current_account(request)
    if account is None:
        raise APIError(401, "sign_in_required", "Sign in to continue.")
    _limit_attempts(request, account["email"])
    return account


@account_router.post(
    "/verification-code", status_code=204, dependencies=[Depends(require_accounts)]
)
def send_code(request: Request) -> Response:
    """Email a code to the signed-in account's own address."""
    account = _own_account(request)
    body = {"email": account["email"], "type": "email-verification"}
    if not _neon("POST", "/email-otp/send-verification-otp", body=body).is_success:
        raise _auth_unavailable()
    return Response(status_code=204)


@account_router.post(
    "/verify", response_model=schemas.AccountOut, dependencies=[Depends(require_accounts)]
)
def verify_email(payload: schemas.CodeIn, request: Request, response: Response) -> dict[str, Any]:
    account = _own_account(request)
    old = request.cookies[ACCOUNT_COOKIE]
    body = {"email": account["email"], "otp": payload.code}
    answer = _neon("POST", "/email-otp/verify-email", old, body)
    if not answer.is_success:
        raise APIError(422, "invalid_code", "The code is wrong or has expired.")
    _forget(old)
    return _signed_in(
        request,
        response,
        {**account, "email_verified": True},
        _new_session(answer) or old,
        "email_verified",
    )


@account_router.post("/logout", status_code=204)
def sign_out(request: Request) -> Response:
    """End the website session and any staff session. SameSite=Strict keeps other sites out."""
    if (token := request.cookies.get(COOKIE)) and database.is_configured():
        with database.transaction() as session:
            admin_service.close_session(session, token)
    cookie = request.cookies.get(ACCOUNT_COOKIE, "")
    if accounts_enabled() and _COOKIE_VALUE.fullmatch(cookie):
        _neon("POST", "/sign-out", cookie, {})
        _forget(cookie)
    response = Response(status_code=204)
    for name in (COOKIE, ACCOUNT_COOKIE):
        response.delete_cookie(name, path="/api")
    return response
