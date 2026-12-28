"""Durable worker: PostgreSQL is the queue, a lease marks who is working on a run.

    uv run python -m it_copilot.operations.worker     # as its own process

The web app also runs one in a thread unless OPERATIONS_WORKER_ENABLED=false.

What a run needs next is worked out from its checkpoint plus the database, never from
memory. A killed worker simply stops renewing its lease, and another one picks the run up.
"""

from __future__ import annotations

import os
import signal
import socket
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from it_copilot.core import config, database
from it_copilot.core.logging import configure_logging, get_logger
from it_copilot.operations import observability
from it_copilot.operations.graph import build_graph
from it_copilot.operations.models import (
    ActionApproval,
    ActionProposal,
    AdminSession,
    OperationsRun,
    TicketMessage,
    WorkerHeartbeat,
    utcnow,
)
from it_copilot.operations.nodes import RunStopped
from it_copilot.rag.state import ProviderUnavailable
from it_copilot.services import ticket_service

log = get_logger(__name__)

POLL_SECONDS = 1.0
HOUSEKEEPING_SECONDS = 15.0
MAX_ATTEMPTS = 5
BACKOFF_SECONDS = (5, 20, 60, 180)
WAITING = {"question": "waiting_requester", "approval": "waiting_approval"}


@contextmanager
def open_checkpointer() -> Iterator[PostgresSaver]:
    with ConnectionPool(
        database.checkpoint_url(),
        min_size=0,
        max_size=4,
        open=True,
        check=ConnectionPool.check_connection,  # Neon closes idle connections
        kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
    ) as pool:
        yield PostgresSaver(pool)


def find_resume(session: Session, waiting: dict[str, str]) -> tuple[str, float] | None:
    """The stored answer or decision the graph is waiting for, and how long that took."""
    wanted = uuid.UUID(waiting["id"])
    if waiting["kind"] == "question":
        found = session.scalar(select(TicketMessage).where(TicketMessage.in_reply_to == wanted))
        asked = session.get_one(TicketMessage, wanted)
    else:
        found = session.scalar(select(ActionApproval).where(ActionApproval.proposal_id == wanted))
        asked = session.get_one(ActionProposal, wanted)
    if found is None:
        return None
    return str(found.id), (found.created_at - asked.created_at).total_seconds()


class Worker:
    def __init__(self, checkpointer: PostgresSaver, worker_id: str | None = None) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()[:40]}:{uuid.uuid4().hex[:12]}"
        self.graph = build_graph(checkpointer)
        self.lease = timedelta(seconds=config.get_settings().OPERATIONS_LEASE_SECONDS)

    # ------------------------------------------------------------ queue

    def claim(self) -> uuid.UUID | None:
        """Take one run that needs work and that nobody holds a valid lease on."""
        now = utcnow()
        with database.transaction() as session:
            run = session.scalar(
                select(OperationsRun)
                .where(
                    OperationsRun.needs_work,
                    OperationsRun.next_attempt_at <= now,
                    or_(
                        OperationsRun.lease_expires_at.is_(None),
                        OperationsRun.lease_expires_at < now,
                    ),
                )
                .order_by(OperationsRun.next_attempt_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return None
            if run.lease_owner is not None:  # its last owner never released it
                run.recoveries += 1
                observability.event("recovered", run=run.id, attempt=run.attempts + 1)
            run.attempts += 1
            run.lease_owner = self.worker_id
            run.lease_expires_at = now + self.lease
            run.workflow_status = "running"
            return run.id

    @contextmanager
    def _keep_lease(self, run_id: uuid.UUID) -> Iterator[None]:
        """Renew the lease while a step runs, since a model call can outlast it."""
        done = threading.Event()

        def renew() -> None:
            while not done.wait(self.lease.total_seconds() / 3):
                try:
                    with database.transaction() as session:
                        session.execute(
                            update(OperationsRun)
                            .where(
                                OperationsRun.id == run_id,
                                OperationsRun.lease_owner == self.worker_id,
                            )
                            .values(lease_expires_at=utcnow() + self.lease)
                        )
                except Exception:
                    log.warning("Could not renew the lease for run %s", run_id)

        thread = threading.Thread(target=renew, name="lease-renewal", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=5)

    @contextmanager
    def _owned(self, run_id: uuid.UUID) -> Iterator[tuple[Session, OperationsRun]]:
        """Lock ticket then run, and make sure this worker still owns the run."""
        with database.transaction() as session:
            ticket_id = session.get_one(OperationsRun, run_id).ticket_id
            ticket_service.lock_ticket(session, ticket_id)
            run = session.get_one(
                OperationsRun, run_id, with_for_update=True, populate_existing=True
            )
            if run.lease_owner != self.worker_id:
                raise RunStopped
            yield session, run

    @staticmethod
    def _release(run: OperationsRun, status: str, *, needs_work: bool = False) -> None:
        if run.workflow_status != "cancelled":
            run.workflow_status = status
        run.needs_work = needs_work and run.workflow_status != "cancelled"
        run.lease_owner = None
        run.lease_expires_at = None

    # ------------------------------------------------------------ one run

    def _waiting_for(self, thread: dict[str, Any]) -> dict[str, str] | None:
        interrupts = self.graph.get_state(thread).interrupts
        return interrupts[0].value if interrupts else None

    def _next_input(self, thread: dict[str, Any], run: OperationsRun) -> tuple[bool, Any]:
        """(is there anything to do, graph input). None as input means "carry on"."""
        snapshot = self.graph.get_state(thread)
        if not snapshot.values and not snapshot.next:
            return True, {"ticket_id": str(run.ticket_id), "run_id": str(run.id)}
        if snapshot.interrupts:
            waiting = snapshot.interrupts[0].value
            with database.transaction() as session:
                found = find_resume(session, waiting)
            if found is None:
                return False, None
            observability.event(
                f"{waiting['kind']}_answered", run=run.id, waited_seconds=int(found[1])
            )
            return True, Command(resume=found[0])
        return bool(snapshot.next), None

    def process(self, run_id: uuid.UUID) -> None:
        with database.transaction() as session:
            run = session.get_one(OperationsRun, run_id)
        thread = {"configurable": {"thread_id": run.graph_thread_id}}
        try:
            if run.attempts > MAX_ATTEMPTS:  # it keeps taking its worker down
                raise RuntimeError("Too many interrupted attempts")
            with (
                self._keep_lease(run_id),
                observability.span("workflow", "agent", run=run_id, correlation=run.correlation_id),
            ):
                proceed, graph_input = self._next_input(thread, run)
                if proceed:
                    # "sync": each step is checkpointed before the next one starts.
                    self.graph.invoke(graph_input, thread, durability="sync")
                self._settle(run_id, self._waiting_for(thread))
        except RunStopped:
            log.info("Run %s was stopped or taken over", run_id)
            self._abandon(run_id)
        except Exception as exc:
            self._retry_or_fail(run_id, exc)

    def _settle(self, run_id: uuid.UUID, waiting: dict[str, str] | None) -> None:
        """Record that the graph paused or finished."""
        with self._owned(run_id) as (session, run):
            run.attempts = 0
            run.error_message = None
            if waiting is None:
                self._release(run, "completed")
                run.completed_at = utcnow()
                return
            # The answer may already be there. Checking under the lock means it is never missed.
            answered = find_resume(session, waiting) is not None
            self._release(run, WAITING[waiting["kind"]], needs_work=answered)
            run.next_attempt_at = utcnow()

    def _abandon(self, run_id: uuid.UUID) -> None:
        with database.transaction() as session:
            session.execute(
                update(OperationsRun)
                .where(
                    OperationsRun.id == run_id,
                    OperationsRun.lease_owner == self.worker_id,
                    OperationsRun.workflow_status == "cancelled",
                )
                .values(needs_work=False, lease_owner=None, lease_expires_at=None)
            )

    def _retry_or_fail(self, run_id: uuid.UUID, exc: Exception) -> None:
        outage = isinstance(exc, ProviderUnavailable)
        message = exc.public_message if outage else "The workflow hit an unexpected error."
        log.warning("Run %s: %s", run_id, type(exc).__name__, exc_info=not outage)
        with self._owned(run_id) as (session, run):
            run.error_message = message
            if run.attempts < MAX_ATTEMPTS:
                delay = BACKOFF_SECONDS[min(run.attempts, len(BACKOFF_SECONDS)) - 1]
                run.next_attempt_at = utcnow() + timedelta(seconds=delay)
                observability.event(
                    "retry_scheduled", run=run_id, attempt=run.attempts, delay_seconds=delay
                )
                self._release(run, "queued", needs_work=True)
                return
            self._release(run, "failed")
            run.completed_at = utcnow()
            ticket = ticket_service.lock_ticket(session, run.ticket_id)
            ticket_service.set_status(session, ticket, "failed")
            ticket_service.record_activity(
                session, "workflow_failed", ticket_id=ticket.id, error=message
            )

    def run_once(self) -> bool:
        """Process one run. Returns False when there was nothing to do."""
        run_id = self.claim()
        if run_id is None:
            return False
        self.process(run_id)
        return True

    # ------------------------------------------------------------ loop

    def _housekeeping(self) -> None:
        now = utcnow()
        beat = insert(WorkerHeartbeat).values(worker_id=self.worker_id, last_seen_at=now)
        with database.transaction() as session:
            session.execute(
                beat.on_conflict_do_update(
                    index_elements=[WorkerHeartbeat.worker_id], set_={"last_seen_at": now}
                )
            )
            session.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.last_seen_at < now - timedelta(days=1)
                )
            )
            session.execute(delete(AdminSession).where(AdminSession.expires_at < now))

    def run_forever(self, stop: threading.Event) -> None:
        log.info("Operations worker %s started", self.worker_id)
        next_housekeeping: datetime | None = None
        while not stop.is_set():
            try:
                if next_housekeeping is None or utcnow() >= next_housekeeping:
                    self._housekeeping()
                    next_housekeeping = utcnow() + timedelta(seconds=HOUSEKEEPING_SECONDS)
                if self.run_once():
                    continue
                pause = POLL_SECONDS
            except Exception as exc:  # e.g. the database is unreachable: wait, then carry on
                log.warning("Worker error: %s", type(exc).__name__)
                pause = 10.0
            stop.wait(pause)
        observability.flush()
        log.info("Operations worker %s stopped", self.worker_id)


def run_worker(stop: threading.Event) -> None:
    """Set up the checkpoint tables, then work until `stop` is set."""
    while not stop.is_set():
        try:
            with open_checkpointer() as checkpointer:
                checkpointer.setup()  # LangGraph's own migrations; safe to repeat
                Worker(checkpointer).run_forever(stop)
            return
        except Exception as exc:
            log.warning("Worker could not start: %s. Retrying.", type(exc).__name__)
            stop.wait(10.0)


class BackgroundWorker:
    """The worker as a thread inside the web app."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=run_worker, args=(self._stop,), name="operations-worker", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Waits briefly. A step cut off here is recovered like any other interruption."""
        self._stop.set()
        self._thread.join(timeout=10)


def main() -> None:
    configure_logging(config.get_settings().LOG_LEVEL)
    stop = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())
    log.info("Worker process %d", os.getpid())
    run_worker(stop)


if __name__ == "__main__":
    main()
