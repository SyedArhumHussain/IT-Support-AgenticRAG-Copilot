"""SQLite log of chat decisions and document uploads, plus support tickets.

Audit failures are logged and never break a chat or upload response. Questions are redacted
here, so no caller can store one unredacted.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from it_copilot.core import config
from it_copilot.core.logging import get_logger
from it_copilot.rag.nodes import redact

log = get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    request_id TEXT NOT NULL,
    question TEXT NOT NULL,
    source_used TEXT NOT NULL,
    trace TEXT NOT NULL,
    latency_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_created_at ON decisions (created_at);
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    request_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uploads_created_at ON uploads (created_at);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    request_id TEXT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    issue TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
);
"""


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            yield connection

    def initialize(self, retention_days: int) -> int:
        """Create the tables and delete decision and upload rows older than the retention period."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            deleted = connection.execute(
                "DELETE FROM decisions WHERE created_at < ?", (cutoff,)
            ).rowcount
            deleted += connection.execute(
                "DELETE FROM uploads WHERE created_at < ?", (cutoff,)
            ).rowcount
        return deleted

    def record(
        self,
        *,
        request_id: str,
        question: str,
        source_used: str,
        trace: list[str],
        latency_ms: int,
    ) -> None:
        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO decisions "
                    "(created_at, request_id, question, source_used, trace, latency_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        datetime.now(UTC).isoformat(),
                        request_id,
                        redact(question),
                        source_used,
                        json.dumps(trace),
                        latency_ms,
                    ),
                )
        except Exception:
            log.exception("Audit write failed for request %s", request_id)

    def record_upload(self, *, request_id: str, file_name: str, result: str) -> None:
        """Store one upload. `result` is "success" or the API error code."""
        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO uploads (created_at, request_id, file_name, result) "
                    "VALUES (?, ?, ?, ?)",
                    (datetime.now(UTC).isoformat(), request_id, file_name, result),
                )
        except Exception:
            log.exception("Upload audit write failed for request %s", request_id)

    def create_ticket(self, *, request_id: str, first_name: str, last_name: str, issue: str) -> int:
        """Store a support ticket and return its number. Failures propagate: a ticket must not
        be reported as received unless it was saved. Tickets are never purged by retention."""
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            cursor = connection.execute(
                "INSERT INTO tickets (created_at, request_id, first_name, last_name, issue) "
                "VALUES (?, ?, ?, ?, ?)",
                (datetime.now(UTC).isoformat(), request_id, first_name, last_name, issue),
            )
            return int(cursor.lastrowid)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_uploads(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM uploads ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]


@lru_cache(maxsize=1)
def get_audit_log() -> AuditLog:
    return AuditLog(config.AUDIT_DB_PATH)
