"""Dashboard endpoints. All read-only except staff accounts, which need the Admin role."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError

from it_copilot.api.auth_routes import require, require_database
from it_copilot.core import database, security
from it_copilot.operations import schemas
from it_copilot.operations.models import AdminUser, WorkerHeartbeat, utcnow
from it_copilot.services import admin_service

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_database)])
health_router = APIRouter()

Viewer = Annotated[AdminUser, Depends(require(security.VIEW))]
Administrator = Annotated[AdminUser, Depends(require(security.ADMINISTER))]
PageNumber = Annotated[int, Query(ge=1, le=10_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]
# A model call can keep the worker busy for a while, so this is generous.
WORKER_STALE_AFTER = timedelta(minutes=5)


@router.get("/overview", response_model=schemas.OverviewOut)
def overview(_: Viewer) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.overview(session)


@router.get("/approvals", response_model=list[schemas.ApprovalQueueItem])
def approvals(_: Viewer) -> list[dict[str, Any]]:
    with database.read() as session:
        return admin_service.approval_queue(session)


@router.get("/runs", response_model=schemas.Page[schemas.RunListItem])
def runs(
    _: Viewer, page: PageNumber = 1, page_size: PageSize = 20, active_only: bool = False
) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.list_runs(
            session, page=page, page_size=page_size, active_only=active_only
        )


@router.get("/executions", response_model=schemas.Page[schemas.ExecutionListItem])
def executions(
    _: Viewer,
    page: PageNumber = 1,
    page_size: PageSize = 20,
    status: Literal["dispatching", "succeeded", "failed", "uncertain"] | None = None,
) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.executions(session, page=page, page_size=page_size, status=status)


@router.get("/activity", response_model=schemas.Page[schemas.ActivityOut])
def activity(_: Viewer, page: PageNumber = 1, page_size: PageSize = 30) -> dict[str, Any]:
    with database.read() as session:
        return admin_service.activity(session, page=page, page_size=page_size)


@router.get("/sla", response_model=schemas.Page[schemas.TicketOut])
def sla(
    _: Viewer,
    page: PageNumber = 1,
    page_size: PageSize = 20,
    sla_status: Literal["on_track", "at_risk", "breached", "paused"] | None = None,
) -> dict[str, Any]:
    """Open tickets, the ones closest to their deadline first."""
    with database.read() as session:
        return admin_service.list_tickets(
            session,
            page=page,
            page_size=page_size,
            sla_status=sla_status,
            open_only=True,
            sort="sla_deadline",
            descending=False,
        )


@router.get("/settings", response_model=schemas.SettingsOut)
def settings(_: Viewer) -> dict[str, Any]:
    return admin_service.settings_out()


@router.get("/staff")
def staff(_: Viewer) -> list[dict[str, str]]:
    """Active accounts for the "assigned to" list: names and IDs only."""
    with database.read() as session:
        return [
            {"id": str(user.id), "name": user.name}
            for user in admin_service.list_users(session)
            if user.is_active
        ]


@router.get("/users", response_model=list[schemas.UserOut])
def users(_: Administrator) -> list[AdminUser]:
    with database.read() as session:
        return admin_service.list_users(session)


@router.post("/users", response_model=schemas.UserOut, status_code=201)
def create_user(payload: schemas.UserIn, admin: Administrator) -> AdminUser:
    with database.transaction() as session:
        return admin_service.create_user(session, **payload.model_dump(), created_by=admin.id)


@router.patch("/users/{user_id}", response_model=schemas.UserOut)
def update_user(user_id: uuid.UUID, patch: schemas.UserPatch, admin: Administrator) -> AdminUser:
    with database.transaction() as session:
        return admin_service.update_user(session, user_id, patch, admin)


@health_router.get("/health/ready")
def ready(response: Response) -> dict[str, str]:
    """Database and worker state. `/health` stays a plain liveness check."""
    if not database.is_configured():
        return {"status": "ok", "database": "not_configured", "worker": "not_configured"}
    try:
        with database.read() as session:
            last_seen = session.scalar(select(func.max(WorkerHeartbeat.last_seen_at)))
    except ProgrammingError:  # connected, but the tables are missing
        response.status_code = 503
        return {"status": "unavailable", "database": "needs_migration", "worker": "unknown"}
    except Exception:
        response.status_code = 503
        return {"status": "unavailable", "database": "unavailable", "worker": "unknown"}
    alive = last_seen is not None and utcnow() - last_seen < WORKER_STALE_AFTER
    if not alive:
        response.status_code = 503
    return {
        "status": "ok" if alive else "degraded",
        "database": "ok",
        "worker": "ok" if alive else "not_running",
    }
