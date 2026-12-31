"""FastAPI application: API routes, web UI, error handling and security headers."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.errors import UndefinedColumn, UndefinedTable
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from it_copilot.api import admin_routes, auth_routes, operations_routes
from it_copilot.api.routes import (
    APIError,
    SlidingWindowRateLimiter,
    log_rejected_upload,
    precheck_ingest,
    router,
)
from it_copilot.core import config, database
from it_copilot.core.config import secret_value
from it_copilot.core.logging import configure_logging, get_logger
from it_copilot.operations.worker import BackgroundWorker
from it_copilot.rag.state import ProviderUnavailable
from it_copilot.rag.vectorstore import IndexDimensionMismatch
from it_copilot.services import audit
from it_copilot.services.ingestion import IngestionError
from it_copilot.services.ticket_service import ServiceError

log = get_logger(__name__)

APP_TITLE = "NovaRetail IT Support Copilot"

_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
# Swagger UI loads its assets from a CDN and uses an inline script; development only.
_DOCS_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' https://cdn.jsdelivr.net; img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)
_HTTP_ERRORS = {
    400: ("bad_request", "The request could not be processed."),
    401: ("unauthorized", "Authentication is required."),
    403: ("forbidden", "You do not have access to this resource."),
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "This method is not allowed for this endpoint."),
    413: ("file_too_large", "The request is too large."),
}


def _request_id(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    if not request_id:
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
    return request_id


@lru_cache(maxsize=1)
def asset_version() -> str:
    """Changes with the CSS, JS or icons. In their links, so old copies are never reused."""
    digest = hashlib.sha256()
    for path in ("css/style.css", "js/app.js", "js/operations.js", "img/icons.svg"):
        digest.update((config.FRONTEND_DIR / "static" / path).read_bytes())
    return digest.hexdigest()[:12]


def _apply_security_headers(request: Request, response: Response) -> None:
    is_docs = request.url.path == "/docs"
    response.headers["Content-Security-Policy"] = _DOCS_CSP if is_docs else _CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["X-Request-ID"] = _request_id(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path == "/" or request.url.path.startswith("/static/"):
        # Browsers may keep a copy but must check it first, so a deploy shows at once.
        response.headers["Cache-Control"] = "no-cache"
    if config.get_settings().is_production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    response = JSONResponse(
        status_code=status_code,
        content={"error": code, "message": message, "request_id": _request_id(request)},
        headers=headers,
    )
    _apply_security_headers(request, response)
    return response


# ---------------------------------------------------------------- lifespan


def _load_settings() -> config.Settings:
    try:
        return config.get_settings()
    except ValidationError as exc:
        problems = "; ".join(str(err["msg"]) for err in exc.errors(include_input=False))
        log.critical("Refusing to start: invalid configuration: %s", problems)
        raise RuntimeError(f"Invalid configuration: {problems}") from None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = _load_settings()  # in production this refuses to start without required keys
    configure_logging(settings.LOG_LEVEL)
    try:
        purged = audit.get_audit_log().initialize(settings.AUDIT_RETENTION_DAYS)
        log.info("Audit log ready; purged %d expired rows", purged)
    except Exception:
        log.exception("Audit database could not be initialised; chat continues without it")
    app.state.chat_limiter = SlidingWindowRateLimiter(settings.CHAT_RATE_LIMIT_PER_MINUTE)
    for name in ("OPENAI_API_KEY", "PINECONE_API_KEY", "TAVILY_API_KEY"):
        if not secret_value(getattr(settings, name)):
            log.warning("%s is not set; features that need it will return an error", name)
    if not secret_value(settings.ADMIN_API_KEY):
        log.warning("ADMIN_API_KEY is not set; /api/ingest is disabled")
    if not settings.NEON_AUTH_BASE_URL:
        log.warning("NEON_AUTH_BASE_URL is not set; anyone can use the website without an account")
    app.state.login_limiters = auth_routes.new_limiters()
    app.state.ticket_limiter = SlidingWindowRateLimiter(settings.TICKET_RATE_LIMIT_PER_MINUTE)
    worker = None
    if not database.is_configured():
        log.warning("DATABASE_URL is not set; the operations dashboard and agent are off")
    elif settings.OPERATIONS_WORKER_ENABLED:
        worker = BackgroundWorker()
        worker.start()
    try:
        yield
    finally:
        if worker:
            worker.stop()
        database.dispose()


# ---------------------------------------------------------------- app


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(APIError)
    async def _api_error(request: Request, exc: APIError) -> JSONResponse:
        return error_response(request, exc.status_code, exc.code, exc.message, exc.headers)

    @app.exception_handler(IngestionError)
    async def _ingestion_error(request: Request, exc: IngestionError) -> JSONResponse:
        log.info("Upload rejected: %s", exc.code)
        return error_response(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(ProviderUnavailable)
    async def _provider_error(request: Request, exc: ProviderUnavailable) -> JSONResponse:
        cause = type(exc.__cause__).__name__ if exc.__cause__ else "not configured"
        log.warning("Request %s: %s unavailable (%s)", _request_id(request), exc.service, cause)
        return error_response(request, 503, exc.error_code, exc.public_message)

    @app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError) -> JSONResponse:
        return error_response(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        # A unique rule stopped two people doing the same thing at once.
        log.info("Request %s: conflicting change", _request_id(request))
        return error_response(
            request, 409, "conflict", "Someone else just changed this. Reload and try again."
        )

    async def _database_error(request: Request, exc: Exception) -> JSONResponse:
        log.warning("Request %s: database error (%s)", _request_id(request), type(exc).__name__)
        return error_response(
            request,
            503,
            "database_unavailable",
            "The ticket database is unavailable. Please try again shortly.",
        )

    for database_error in (OperationalError, InterfaceError, PoolTimeout):
        app.add_exception_handler(database_error, _database_error)

    @app.exception_handler(ProgrammingError)
    async def _tables_missing(request: Request, exc: ProgrammingError) -> JSONResponse:
        if not isinstance(exc.orig, UndefinedTable | UndefinedColumn):
            return await _unhandled(request, exc)
        log.error("The database tables are missing or old. Run: uv run alembic upgrade head")
        return error_response(
            request,
            503,
            "database_not_ready",
            "The ticket database is not set up yet. An administrator must run the migrations.",
        )

    @app.exception_handler(IndexDimensionMismatch)
    async def _dimension_error(request: Request, exc: IndexDimensionMismatch) -> JSONResponse:
        log.error("Index dimension mismatch: %s", exc)
        # Admin-only endpoint; the message explains the fix and contains no secrets.
        return error_response(request, 409, "index_dimension_mismatch", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = []
        for err in exc.errors()[:5]:
            field = ".".join(str(part) for part in err.get("loc", ()) if part != "body")
            details.append(f"{field}: {err.get('msg')}" if field else str(err.get("msg")))
        message = "Invalid request. " + "; ".join(details)
        return error_response(request, 422, "validation_error", message)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _HTTP_ERRORS.get(exc.status_code, ("http_error", "Request failed."))
        return error_response(request, exc.status_code, code, message)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("Unhandled error in request %s", _request_id(request))
        return error_response(
            request, 500, "internal_error", "Something went wrong. Please try again later."
        )


def create_app() -> FastAPI:
    # Docs routes are added below so they can be switched off in production at request time;
    # reading settings here would make importing this module depend on the environment.
    app = FastAPI(
        title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    templates = Jinja2Templates(directory=config.FRONTEND_DIR / "templates")

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        _request_id(request)
        if request.method == "POST" and request.url.path == "/api/ingest":
            try:
                precheck_ingest(request)
            except APIError as exc:
                await run_in_threadpool(log_rejected_upload, _request_id(request), exc)
                return error_response(request, exc.status_code, exc.code, exc.message)
        response = await call_next(request)
        _apply_security_headers(request, response)
        return response

    _register_error_handlers(app)
    for api_router in (
        router,
        auth_routes.router,
        auth_routes.account_router,
        operations_routes.router,
        operations_routes.options_router,
        admin_routes.router,
        admin_routes.health_router,
    ):
        app.include_router(api_router)
    app.mount("/static", StaticFiles(directory=config.FRONTEND_DIR / "static"), name="static")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index(request: Request) -> Response:
        settings = config.get_settings()
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "app_title": APP_TITLE,
                "max_upload_mb": settings.MAX_UPLOAD_MB,
                "version": asset_version(),
            },
        )

    @app.get("/openapi.json", include_in_schema=False)
    def openapi_schema() -> JSONResponse:
        if config.get_settings().is_production:
            raise StarletteHTTPException(404)
        return JSONResponse(app.openapi())

    @app.get("/docs", include_in_schema=False)
    def swagger_ui() -> HTMLResponse:
        if config.get_settings().is_production:
            raise StarletteHTTPException(404)
        return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{APP_TITLE} API")

    return app


app = create_app()
