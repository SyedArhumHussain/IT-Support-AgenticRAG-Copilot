"""Staff login, and the dependencies that protect every operations endpoint.

The browser holds a random session token in an HttpOnly, SameSite=Strict cookie; the
database holds only its hash. Requests that change anything also need the CSRF header.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response

from it_copilot.api.routes import APIError, SlidingWindowRateLimiter
from it_copilot.core import config, database, security
from it_copilot.core.logging import get_logger
from it_copilot.operations import schemas
from it_copilot.operations.models import AdminUser
from it_copilot.services import admin_service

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


@router.post("/login", response_model=schemas.SessionOut)
def login(payload: schemas.LoginIn, request: Request, response: Response) -> dict[str, Any]:
    by_address, by_account = request.app.state.login_limiters
    address = request.client.host if request.client else "unknown"
    for limiter, key in ((by_address, address), (by_account, payload.email)):
        if (retry_after := limiter.hit(key)) is not None:
            raise APIError(
                429,
                "rate_limited",
                "Too many sign-in attempts. Please wait and try again.",
                headers={"Retry-After": str(retry_after)},
            )
    with database.transaction() as session:
        user = admin_service.authenticate(session, payload.email, payload.password)
        if user is None:
            log.warning("Failed sign-in from %s", address)
            raise APIError(401, "invalid_credentials", "The email or password is incorrect.")
        token = admin_service.open_session(session, user)
    settings = config.get_settings()
    response.set_cookie(
        COOKIE,
        token,
        max_age=settings.SESSION_HOURS * 3600,
        httponly=True,
        samesite="strict",
        secure=settings.is_production,
        path="/api",
    )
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
