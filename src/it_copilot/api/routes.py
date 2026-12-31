"""HTTP endpoints: /health, /api/chat and /api/ingest.

Chat and ingest are plain `def` handlers because the work is blocking; FastAPI runs them
in its thread pool.
"""

from __future__ import annotations

import math
import re
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Header, Request, UploadFile
from pydantic import BaseModel, StringConstraints, field_validator

from it_copilot.core import config, database
from it_copilot.core.config import secret_value
from it_copilot.core.logging import get_logger
from it_copilot.rag import graph as graph_module
from it_copilot.rag import vectorstore
from it_copilot.rag.state import ProviderUnavailable
from it_copilot.services import audit
from it_copilot.services.ingestion import (
    IngestionError,
    display_name,
    extension_of,
    ingest_file,
    safe_filename,
    temporary_upload,
)

log = get_logger(__name__)
router = APIRouter()

# Multipart framing around the file adds a little to the request size.
MULTIPART_OVERHEAD_BYTES = 64 * 1024


class APIError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}


# ---------------------------------------------------------------- schemas


class ChatRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=2, max_length=2000)
    ]


class CitationOut(BaseModel):
    id: int
    title: str
    url: str
    type: Literal["private_kb", "web"]


class ChatResponse(BaseModel):
    request_id: str
    answer: str
    source_used: Literal["private_kb", "web_search", "direct", "insufficient_evidence"]
    trace: list[str]
    citations: list[CitationOut]
    final_query: str
    warning: str | None = None


_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


class TicketRequest(BaseModel):
    first_name: _Name
    last_name: _Name
    issue: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)]
    # Optional, and stored only when PostgreSQL is configured.
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)] | None = None
    category: Annotated[str, StringConstraints(max_length=80)] | None = None
    priority: Literal["P1", "P2", "P3", "P4"] = "P3"
    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)] | None = None
    department: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = (
        None
    )

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str | None) -> str | None:
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email address.")
        return value or None


class TicketResponse(BaseModel):
    request_id: str
    ticket_id: int | uuid.UUID
    # Only with PostgreSQL. The access token is shown once and lets the requester reply.
    ticket_number: str | None = None
    access_token: str | None = None


class IngestResponse(BaseModel):
    request_id: str
    doc_id: str
    source: str
    chunks: int
    removed_stale: int


# ---------------------------------------------------------------- rate limiting


class SlidingWindowRateLimiter:
    """In-memory sliding window per key. Idle keys are swept so memory stays bounded."""

    def __init__(
        self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = clock()

    def hit(self, key: str) -> int | None:
        """Record a request. Returns None if allowed, else seconds until a slot frees up."""
        now = self._clock()
        cutoff = now - self.window_s
        with self._lock:
            if now - self._last_sweep >= self.window_s:
                self._sweep(cutoff)
                self._last_sweep = now
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, math.ceil(hits[0] + self.window_s - now))
            hits.append(now)
            return None

    def _sweep(self, cutoff: float) -> None:
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= cutoff]:
            del self._hits[key]

    def __len__(self) -> int:
        return len(self._hits)


_limiter_lock = threading.Lock()


def _chat_limiter(request: Request) -> SlidingWindowRateLimiter:
    state = request.app.state
    if getattr(state, "chat_limiter", None) is None:
        with _limiter_lock:
            if getattr(state, "chat_limiter", None) is None:
                limit = config.get_settings().CHAT_RATE_LIMIT_PER_MINUTE
                state.chat_limiter = SlidingWindowRateLimiter(limit)
    return state.chat_limiter


def enforce_chat_rate_limit(request: Request) -> None:
    # request.client.host only: uvicorn applies X-Forwarded-For itself, and only from
    # proxies listed in FORWARDED_ALLOW_IPS. Parsing the header here would let clients spoof it.
    client_ip = request.client.host if request.client else "unknown"
    retry_after = _chat_limiter(request).hit(client_ip)
    if retry_after is not None:
        raise APIError(
            429,
            "rate_limited",
            "Too many requests. Please wait a moment and try again.",
            headers={"Retry-After": str(retry_after)},
        )


# ---------------------------------------------------------------- website accounts


def require_account(request: Request) -> str | None:
    """Signed in to the website, if accounts are on. Returns the account's email."""
    from it_copilot.api import auth_routes  # it imports this module

    return auth_routes.require_account(request)


# ---------------------------------------------------------------- admin checks


def require_admin_key(provided: str | None) -> None:
    expected = secret_value(config.get_settings().ADMIN_API_KEY)
    if not expected:
        raise APIError(
            403, "ingest_disabled", "Document upload is disabled: no admin key is configured."
        )
    if not provided or not secrets.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise APIError(401, "unauthorized", "A valid admin key is required.")


def precheck_ingest(request: Request) -> None:
    """Runs in middleware before the body is read, so bad uploads never hit the disk."""
    require_admin_key(request.headers.get("x-admin-key"))
    max_bytes = config.get_settings().max_upload_bytes
    declared = request.headers.get("content-length")
    if declared is None or not declared.isdigit():
        raise APIError(411, "length_required", "The upload must include a Content-Length.")
    if int(declared) > max_bytes + MULTIPART_OVERHEAD_BYTES:
        limit_mb = config.get_settings().MAX_UPLOAD_MB
        raise APIError(413, "file_too_large", f"The file is larger than the {limit_mb} MB limit.")


# ---------------------------------------------------------------- upload log


def _upload_error_code(exc: Exception) -> str:
    if isinstance(exc, APIError | IngestionError):
        return exc.code
    if isinstance(exc, ProviderUnavailable):
        return exc.error_code
    if isinstance(exc, vectorstore.IndexDimensionMismatch):
        return "index_dimension_mismatch"
    return "internal_error"


def log_rejected_upload(request_id: str, exc: APIError) -> None:
    """Log an upload stopped by `precheck_ingest`; its file name was never read.

    Callers without a valid key go to the server log only, so they cannot fill the database.
    """
    if exc.status_code in (401, 403):
        log.warning("Upload %s refused: %s", request_id, exc.code)
        return
    audit.get_audit_log().record_upload(request_id=request_id, file_name="", result=exc.code)


# ---------------------------------------------------------------- endpoints


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/api/chat", response_model=ChatResponse)
def chat(
    payload: ChatRequest,
    request: Request,
    _: None = Depends(enforce_chat_rate_limit),
    __: str | None = Depends(require_account),
) -> ChatResponse:
    request_id: str = request.state.request_id
    started = time.perf_counter()
    result = graph_module.graph.invoke({"question": payload.question})
    latency_ms = int((time.perf_counter() - started) * 1000)

    trace = list(result.get("trace") or [])
    source_used = result.get("source_used") or "insufficient_evidence"
    try:
        audit.get_audit_log().record(
            request_id=request_id,
            question=payload.question,
            source_used=source_used,
            trace=trace,
            latency_ms=latency_ms,
        )
    except Exception:
        log.exception("Audit logging failed for request %s", request_id)

    log.info("chat %s source=%s latency_ms=%d", request_id, source_used, latency_ms)
    return ChatResponse(
        request_id=request_id,
        answer=result.get("answer") or "",
        source_used=source_used,
        trace=trace,
        citations=[CitationOut(**citation) for citation in result.get("citations") or []],
        final_query=result.get("current_query") or payload.question,
        warning=result.get("warning"),
    )


def _create_operations_ticket(payload: TicketRequest, request_id: str) -> dict[str, Any]:
    from it_copilot.services import operations_service, ticket_service

    with database.transaction() as session:
        ticket, token = ticket_service.create_ticket(
            session,
            requester_name=f"{payload.first_name} {payload.last_name}",
            description=payload.issue,
            title=payload.title or None,
            category=payload.category or None,
            priority=payload.priority,
            requester_email=payload.email,
            department=payload.department or None,
        )
        # Same transaction: a ticket is never saved without its queued agent run.
        if config.get_settings().OPERATIONS_AUTO_START:
            operations_service.start_run(session, ticket, correlation_id=request_id)
    log.info("ticket %s created (request %s)", ticket.ticket_number, request_id)
    return {"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "access_token": token}


@router.post("/api/tickets", response_model=TicketResponse, response_model_exclude_none=True)
def create_ticket(
    payload: TicketRequest,
    request: Request,
    _: None = Depends(enforce_chat_rate_limit),
    account_email: str | None = Depends(require_account),
) -> TicketResponse:
    request_id: str = request.state.request_id
    if account_email:  # who is signed in, not what the form says
        payload.email = account_email
    if database.is_configured():
        return TicketResponse(
            request_id=request_id, **_create_operations_ticket(payload, request_id)
        )
    ticket_id = audit.get_audit_log().create_ticket(
        request_id=request_id,
        first_name=payload.first_name,
        last_name=payload.last_name,
        issue=payload.issue,
    )
    log.info("ticket %d created (request %s)", ticket_id, request_id)  # no personal data logged
    return TicketResponse(request_id=request_id, ticket_id=ticket_id)


@router.post("/api/ingest", response_model=IngestResponse)
def ingest(
    request: Request,
    file: Annotated[UploadFile, File(description="PDF, TXT, MD or DOCX document")],
    x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
) -> IngestResponse:
    require_admin_key(x_admin_key)
    request_id: str = request.state.request_id
    outcome = "internal_error"
    try:
        filename = safe_filename(file.filename)
        suffix = extension_of(filename)
        max_bytes = config.get_settings().max_upload_bytes
        with temporary_upload(file.file, suffix, max_bytes) as path:
            result = ingest_file(path, filename, vectorstore.get_knowledge_base())
        outcome = "success"
    except Exception as exc:
        outcome = _upload_error_code(exc)
        raise
    finally:
        audit.get_audit_log().record_upload(
            request_id=request_id, file_name=display_name(file.filename), result=outcome
        )
    log.info(
        "ingest %s doc_id=%s chunks=%d removed_stale=%d",
        request_id,
        result.doc_id,
        result.chunks,
        result.removed_stale,
    )
    return IngestResponse(
        request_id=request_id,
        doc_id=result.doc_id,
        source=result.source,
        chunks=result.chunks,
        removed_stale=result.removed_stale,
    )
