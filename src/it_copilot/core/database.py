"""PostgreSQL access for the operations features. Nothing connects at import."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

import psycopg
from psycopg.pq import ExecStatus
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.orm import Session, sessionmaker

from it_copilot.core import config
from it_copilot.core.config import secret_value

CONNECT_TIMEOUT_S = 10
STATEMENT_TIMEOUT_MS = 30_000
IDLE_CHECK_S = 30.0


class DatabaseNotConfigured(RuntimeError):
    pass


def is_configured() -> bool:
    return bool(secret_value(config.get_settings().DATABASE_URL))


def database_url() -> str:
    url = secret_value(config.get_settings().DATABASE_URL)
    if not url:
        raise DatabaseNotConfigured("DATABASE_URL is missing")
    return url


def checkpoint_url() -> str:
    """Plain libpq URL for the LangGraph checkpointer."""
    settings = config.get_settings()
    url = secret_value(settings.LANGGRAPH_CHECKPOINT_DATABASE_URL) or database_url()
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def migration_url() -> URL:
    """The same database without Neon's connection pooler, which migrations should not use.

    Worked out from DATABASE_URL, so migrations can never reach a different database.
    """
    url = make_url(database_url()).set(drivername="postgresql+psycopg")
    if url.host and url.host.endswith(".neon.tech"):
        url = url.set(host=url.host.replace("-pooler.", ".", 1))
    return url


def _remember_use(_connection: Any, record: Any) -> None:
    record.info["last_used"] = time.monotonic()


def _check_if_idle(connection: Any, record: Any, _proxy: Any) -> None:
    """Neon closes connections when it suspends, so one that sat idle is tested first.

    SQLAlchemy's own pre-ping tests on every use, which costs a full round trip each time.
    """
    last_used = record.info.get("last_used")
    if last_used is None or time.monotonic() - last_used < IDLE_CHECK_S:
        return
    try:
        connection.execute("SELECT 1")
        connection.rollback()
    except psycopg.Error as exc:
        raise DisconnectionError from exc  # the pool replaces it


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    engine = create_engine(
        make_url(database_url()).set(drivername="postgresql+psycopg"),
        pool_size=config.get_settings().DATABASE_POOL_SIZE,
        max_overflow=5,
        pool_timeout=10,
        pool_recycle=280,
        hide_parameters=True,  # never put ticket text in error logs
        # No server-side prepared statements: Neon's pooled endpoint shares connections.
        connect_args={"connect_timeout": CONNECT_TIMEOUT_S, "prepare_threshold": None},
    )
    event.listen(engine, "checkin", _remember_use)
    event.listen(engine, "checkout", _check_if_idle)
    return engine


@lru_cache(maxsize=1)
def _session_factory() -> sessionmaker[Session]:
    return sessionmaker(get_engine(), expire_on_commit=False)


@contextmanager
def transaction() -> Iterator[Session]:
    """One transaction: commits on success, rolls back on any error."""
    with _session_factory()() as session, session.begin():
        connection = session.connection().connection.driver_connection
        limit = f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"
        # One message, so one round trip. psycopg would send its own BEGIN separately.
        opened = connection.pgconn.exec_(f"BEGIN; {limit}".encode())
        if opened.status != ExecStatus.COMMAND_OK:
            session.execute(text(limit))  # raises the usual error for a broken connection
        yield session


@contextmanager
def read() -> Iterator[Session]:
    """For queries that change nothing: one round trip each, with no BEGIN or COMMIT.

    Each query sees the latest data, so several of them are not one consistent snapshot.
    """
    engine = get_engine().execution_options(isolation_level="AUTOCOMMIT")
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        yield session


def ping() -> None:
    with transaction() as session:
        session.execute(text("SELECT 1"))


def dispose() -> None:
    if get_engine.cache_info().currsize:
        get_engine().dispose()
    get_engine.cache_clear()
    _session_factory.cache_clear()
