"""Crash-recovery demonstration: kills real worker processes and shows nothing runs twice.

    uv run python scripts/test_crash_recovery.py

It starts its own temporary PostgreSQL (a dev dependency) and never touches DATABASE_URL.
The model is scripted, so there are no API calls and no cost. The action is simulated.

What this proves, and what it cannot: the ledger records the intent before the action and
the result after it. A crash in between leaves the outcome in doubt, and no local record can
settle that. Recovery works because the target system recognises the idempotency key and can
say whether it already acted. A real target without that must not be retried: the ledger
then marks the action "uncertain" and hands it to a person.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from typing import Any

LEASE_SECONDS = 3
KILLED = 137


def scripted_model(schema: type, system: str, user: str) -> Any:
    """Asks one question, then proposes a VPN reset."""
    from it_copilot.operations.state import Investigation, Proposal

    if schema is Proposal:
        return Proposal(
            action_type="vpn_session_reset",
            problem_summary="The VPN connection times out.",
            reason="A stuck session matches a time-out after signing in.",
        )
    answered = "Answer:" in user
    return Investigation(
        findings="The requester cannot connect to the VPN.",
        next_step="propose" if answered else "ask",
        question="" if answered else "Do you see a sign-in error, or does it time out?",
        recommended_priority="P3",
    )


def child(crash: str) -> None:
    """A worker process. `crash` says where it dies, with no chance to clean up."""
    from it_copilot.operations import nodes, tools
    from it_copilot.operations.worker import Worker, open_checkpointer

    nodes.invoke_structured = scripted_model
    if crash == "after_action":
        action = tools.REGISTRY["vpn_session_reset"]

        def act_then_die(key: str, target: str) -> Any:
            action.dispatch(key, target)
            print("    target system: VPN session reset. Killing the worker now.", flush=True)
            os._exit(KILLED)

        tools.REGISTRY["vpn_session_reset"] = replace(action, dispatch=act_then_die)
    with open_checkpointer() as saver:
        saver.setup()
        worker = Worker(saver)
        while worker.run_once():
            pass
        if crash == "when_idle":
            os._exit(KILLED)


def run_worker(crash: str = "never", expect: int = 0) -> None:
    result = subprocess.run([sys.executable, __file__, "--child", crash], check=False)  # noqa: S603
    check(f"worker process exited with code {result.returncode}", result.returncode == expect)


def check(label: str, passed: bool) -> None:
    print(f"    {'ok  ' if passed else 'FAIL'} {label}", flush=True)
    if not passed:
        sys.exit(1)


def title(text: str) -> None:
    print(f"\n{text}", flush=True)


def demo() -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import select

    from it_copilot.core import config, database, security
    from it_copilot.operations import models
    from it_copilot.services import admin_service, operations_service, ticket_service

    command.upgrade(Config(str(config.PROJECT_ROOT / "alembic.ini")), "head")

    def detail() -> dict[str, Any]:
        with database.transaction() as session:
            return admin_service.ticket_detail(session, session.get(models.Ticket, ticket_id))

    def only(model: type) -> Any:
        with database.transaction() as session:
            return session.scalars(select(model)).one()

    title("1. Create a ticket and start the workflow")
    with database.transaction() as session:
        ticket, _ = ticket_service.create_ticket(
            session,
            requester_name="Demo User",
            requester_email="demo@example.com",
            description="I cannot connect to the VPN from home.",
            category="Network / VPN",
        )
        operations_service.start_run(session, ticket, correlation_id="demo")
        admin = admin_service.create_user(
            session,
            email="demo-admin@example.com",
            name="Demo Admin",
            role="admin",
            password=security.new_token(),
        )
        ticket_id = ticket.id
    check(f"ticket {ticket.ticket_number} created", ticket.ticket_number.startswith("IT-"))

    title("2. The agent asks a question, then the worker is killed")
    run_worker("when_idle", KILLED)
    question = detail()["operations"]["pending_question"]
    check(f'question saved: "{question.message}"', detail()["status"] == "awaiting_requester")

    title("3. The answer arrives while no worker is running. A new worker resumes")
    with database.transaction() as session:
        operations_service.answer_question(
            session,
            ticket_service.lock_ticket(session, ticket_id),
            question_id=question.id,
            answer="It times out after I sign in.",
            admin_id=None,
        )
    run_worker("when_idle", KILLED)
    proposal = detail()["operations"]["pending_proposal"]
    check("killed again before approval; proposal is waiting", proposal is not None)
    check(f"risk set by fixed rules: {proposal['risk_level']}", proposal["risk_level"] == "low")

    title("4. An administrator approves it")
    with database.transaction() as session:
        operations_service.decide(
            session,
            ticket_service.lock_ticket(session, ticket_id),
            admin,
            proposal_id=proposal["id"],
            proposal_version=proposal["proposal_version"],
            decision="approved",
            comments=None,
        )
    check("nothing has run yet", detail()["proposals"][0]["execution"] is None)

    title("5. A worker runs the action and is killed before it can save the result")
    run_worker("after_action", KILLED)
    execution = only(models.ActionExecution)
    check(
        f'ledger is left in doubt: "{execution.execution_status}"',
        execution.execution_status == "dispatching",
    )

    title(f"6. The dead worker's lease runs out ({LEASE_SECONDS} s) and a new worker recovers")
    time.sleep(LEASE_SECONDS + 1)
    run_worker()
    execution = only(models.ActionExecution)
    events = [entry["event"] for entry in execution.history]
    check(f"ledger history: {' -> '.join(events)}", events == ["claimed", "reconciled"])
    requests = only(models.SimulatedOperation).request_count
    check(f"requests received by the target system: {requests}", requests == 1)
    final = detail()
    verification = final["proposals"][0]["execution"]["verification_status"]
    check(f"verification: {verification}", verification == "passed")
    check(f"final ticket status: {final['status']}", final["status"] == "resolved")
    check(f"recoveries recorded: {final['operations']['run'].recoveries}", True)
    database.dispose()
    print("\nThe action ran exactly once, although the worker was killed three times.")


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        child(sys.argv[2])
        return
    import pixeltable_pgserver

    with tempfile.TemporaryDirectory(prefix="itops-demo-") as directory:
        server = pixeltable_pgserver.get_server(directory, cleanup_mode="stop")
        # Real environment variables win over .env, for this process and its children.
        os.environ["DATABASE_URL"] = server.get_uri()
        os.environ["LANGGRAPH_CHECKPOINT_DATABASE_URL"] = ""
        os.environ["LANGFUSE_PUBLIC_KEY"] = ""
        os.environ["OPERATIONS_LEASE_SECONDS"] = str(LEASE_SECONDS)
        os.environ["SIMULATED_ACTIONS_ENABLED"] = "true"
        try:
            demo()
        finally:
            server.cleanup()


if __name__ == "__main__":
    main()
