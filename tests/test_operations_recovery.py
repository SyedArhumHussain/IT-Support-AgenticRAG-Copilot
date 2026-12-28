"""Crashes, the execution ledger and approval checks. A "crash" is an exception that no code
catches, after which a brand-new worker takes over once the old lease has run out."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

import pytest
from conftest import Ops
from sqlalchemy import update

from it_copilot.core import database
from it_copilot.operations import models, tools
from it_copilot.operations.worker import Worker
from it_copilot.services import action_executor, operations_service, ticket_service
from it_copilot.services.ticket_service import ServiceError


class Crash(BaseException):
    """Not an Exception, so nothing handles it: the closest thing to a killed process."""


def patch_action(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    action = replace(tools.REGISTRY["vpn_session_reset"], **changes)
    monkeypatch.setitem(tools.REGISTRY, "vpn_session_reset", action)


def crash_worker(ops: Ops) -> None:
    with pytest.raises(Crash):
        ops.drain()
    ops.worker = ops.new_worker()
    assert ops.worker.run_once() is False  # the dead worker's lease still holds
    ops.expire_leases()


def approved_ticket(ops: Ops) -> Any:
    ticket_id = ops.ticket()
    ops.drain()
    ops.decide(ticket_id, ops.user())
    return ticket_id


def history(ops: Ops) -> list[str]:
    (execution,) = ops.rows(models.ActionExecution)
    return [entry["event"] for entry in execution.history]


def test_restart_while_waiting_for_approval(ops: Ops) -> None:
    ticket_id = ops.ticket()
    ops.drain()
    ops.worker = ops.new_worker()  # nothing is kept in memory
    ops.decide(ticket_id, ops.user())
    ops.drain()
    assert ops.get(ticket_id)["status"] == "resolved"


def test_crash_during_investigation(ops: Ops) -> None:
    ops.model.investigations = [Crash(), *ops.model.investigations]
    original = type(ops.model).__call__

    def call(schema: type, system: str, user: str) -> Any:
        value = ops.model.investigations[0]
        if isinstance(value, Crash):
            ops.model.investigations.pop(0)
            raise value
        return original(ops.model, schema, system, user)

    from it_copilot.operations import nodes

    nodes.invoke_structured = call  # restored by the fixture's monkeypatch
    ticket_id = ops.ticket()
    crash_worker(ops)
    ops.drain()
    detail = ops.get(ticket_id)
    assert detail["status"] == "awaiting_approval"
    assert detail["operations"]["run"].recoveries == 1


def test_crash_after_the_target_acted_is_reconciled_not_repeated(
    ops: Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, calls = tools.REGISTRY["vpn_session_reset"].dispatch, []

    def dispatch_then_die(key: str, target: str) -> Any:
        calls.append(key)
        real(key, target)
        raise Crash

    patch_action(monkeypatch, dispatch=dispatch_then_die)
    ticket_id = approved_ticket(ops)
    crash_worker(ops)
    (execution,) = ops.rows(models.ActionExecution)
    assert execution.execution_status == "dispatching"  # the uncertain state
    ops.drain()

    assert len(calls) == 1
    (operation,) = ops.rows(models.SimulatedOperation)
    assert operation.request_count == 1
    assert history(ops) == ["claimed", "reconciled"]
    assert ops.get(ticket_id)["status"] == "resolved"


def test_crash_before_the_target_was_called_is_retried_with_the_same_key(
    ops: Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, calls = tools.REGISTRY["vpn_session_reset"].dispatch, []

    def die_first(key: str, target: str) -> Any:
        calls.append(key)
        if len(calls) == 1:
            raise Crash
        return real(key, target)

    patch_action(monkeypatch, dispatch=die_first)
    ticket_id = approved_ticket(ops)
    crash_worker(ops)
    ops.drain()
    assert len(calls) == 2 and len(set(calls)) == 1
    (operation,) = ops.rows(models.SimulatedOperation)
    assert operation.request_count == 1
    assert history(ops) == ["claimed", "retried", "completed"]
    assert ops.get(ticket_id)["status"] == "resolved"


def test_unknown_outcome_is_never_repeated(ops: Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def die(key: str, target: str) -> Any:
        calls.append(key)
        raise Crash

    def no_idea(key: str) -> Any:
        raise tools.OutcomeUnknown

    patch_action(monkeypatch, dispatch=die, lookup=no_idea)
    ticket_id = approved_ticket(ops)
    crash_worker(ops)
    ops.drain()
    detail = ops.get(ticket_id)
    assert len(calls) == 1
    assert detail["status"] == "escalated"
    assert detail["proposals"][0]["execution"]["execution_status"] == "uncertain"

    # Trying again on this ticket warns the approver and needs an Admin.
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        operations_service.start_run(session, ticket, correlation_id="again")
    ops.drain()
    assert "Earlier action vpn_session_reset: uncertain." in ops.model.calls[-1][2]
    pending = ops.get(ticket_id)["operations"]["pending_proposal"]
    assert pending["risk_level"] == "high" and "may run twice" in pending["risk_reason"]
    with pytest.raises(ServiceError):
        ops.decide(ticket_id, ops.user("approver"))
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("error", "status"), [(TimeoutError(), "uncertain"), (tools.ActionRefused(), "failed")]
)
def test_dispatch_errors(
    ops: Ops, monkeypatch: pytest.MonkeyPatch, error: Exception, status: str
) -> None:
    def fail(key: str, target: str) -> Any:
        raise error

    patch_action(monkeypatch, dispatch=fail)
    ticket_id = approved_ticket(ops)
    ops.drain()
    detail = ops.get(ticket_id)
    assert detail["proposals"][-1]["execution"]["execution_status"] == status
    assert detail["status"] != "resolved"


def test_executing_twice_and_in_parallel_runs_once(ops: Ops) -> None:
    approved_ticket(ops)
    (proposal,) = ops.rows(models.ActionProposal)
    results, barrier = [], threading.Barrier(6)

    def run() -> None:
        barrier.wait()
        results.append(action_executor.execute(proposal.id).id)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    results.append(action_executor.execute(proposal.id).id)
    assert len(results) == 7 and len(set(results)) == 1
    assert len(ops.rows(models.ActionExecution)) == 1
    # Racing callers may ask the target again with the same key; it takes effect once.
    assert len(ops.rows(models.SimulatedOperation)) == 1


def test_only_one_worker_can_claim_a_run(ops: Ops) -> None:
    ops.ticket()
    claimed, barrier = [], threading.Barrier(5)

    def claim(candidate: Worker) -> None:
        barrier.wait()
        claimed.append(candidate.claim())

    threads = [threading.Thread(target=claim, args=(ops.new_worker(),)) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([run for run in claimed if run]) == 1


def test_a_run_that_keeps_crashing_is_stopped(ops: Ops) -> None:
    ticket_id = ops.ticket()
    for _ in range(5):
        assert ops.new_worker().claim()  # claims it, then "dies"
        ops.expire_leases()
    ops.drain()
    assert ops.get(ticket_id)["status"] == "failed"


# ---------------------------------------------------------------- authorization


def execute_only(ops: Ops) -> None:
    (proposal,) = ops.rows(models.ActionProposal)
    action_executor.execute(proposal.id)


def test_nothing_runs_without_approval(ops: Ops) -> None:
    ops.ticket()
    ops.drain()
    with pytest.raises(action_executor.NotAuthorized, match="not been approved"):
        execute_only(ops)
    assert ops.rows(models.SimulatedOperation) == []


def test_resuming_the_graph_without_a_decision_does_not_execute(ops: Ops) -> None:
    from langgraph.types import Command

    ops.ticket()
    ops.drain()
    (run,) = ops.rows(models.OperationsRun)
    thread = {"configurable": {"thread_id": run.graph_thread_id}}
    with pytest.raises(Exception, match="No row was found"):
        ops.worker.graph.invoke(Command(resume="approved"), thread)
    assert ops.rows(models.ActionExecution) == []


@pytest.mark.parametrize(
    "change",
    [
        update(models.AdminUser).values(is_active=False),
        update(models.AdminUser).values(role="viewer"),
        update(models.ActionProposal).values(proposal_version=9),
        update(models.OperationsRun).values(workflow_status="cancelled"),
        update(models.ActionProposal).values(action_type="run_shell_command"),
    ],
)
def test_checks_are_repeated_at_execution_time(ops: Ops, change: Any) -> None:
    approved_ticket(ops)
    with database.transaction() as session:
        session.execute(change)
    with pytest.raises(action_executor.NotAuthorized):
        execute_only(ops)
    assert ops.rows(models.SimulatedOperation) == []


def test_ticket_that_became_critical_after_approval_is_not_run(ops: Ops) -> None:
    from conftest import proposal

    ops.model.proposals = [proposal("password_reset_request")]
    ticket_id = approved_ticket(ops)
    with database.transaction() as session:
        session.execute(update(models.Ticket).values(priority="P1"))
    ops.drain()
    assert ops.get(ticket_id)["status"] == "escalated"
    assert ops.rows(models.SimulatedOperation) == []


def test_decisions_need_the_right_role_and_version(ops: Ops) -> None:
    from conftest import proposal

    ops.model.proposals = [proposal("password_reset_request")]  # high risk
    ticket_id = ops.ticket()
    ops.drain()
    with pytest.raises(ServiceError, match="high risk"):
        ops.decide(ticket_id, ops.user("approver"))
    admin = ops.user()
    (stored,) = ops.rows(models.ActionProposal)
    with pytest.raises(ServiceError, match="no longer waiting"), database.transaction() as session:
        operations_service.decide(
            session,
            ticket_service.lock_ticket(session, ticket_id),
            admin,
            proposal_id=stored.id,
            proposal_version=2,
            decision="approved",
            comments=None,
        )
    ops.decide(ticket_id, admin)
    with pytest.raises(TypeError):  # nothing is pending any more
        ops.decide(ticket_id, admin)
    (approval,) = ops.rows(models.ActionApproval)
    assert approval.admin_id == admin.id and approval.approved_proposal_version == 1


def test_a_person_can_take_over_but_not_mid_action(ops: Ops) -> None:
    ticket_id = ops.ticket()
    ops.drain()
    with database.transaction() as session:
        ticket = ticket_service.lock_ticket(session, ticket_id)
        operations_service.stop_run(session, ticket)
        ticket_service.set_status(session, ticket, "resolved", resolution="Fixed by phone.")
    ops.drain()
    detail = ops.get(ticket_id)
    assert detail["status"] == "resolved" and detail["agent_status"] == "cancelled"
    assert detail["proposals"][0]["approval_status"] == "withdrawn"

    second = approved_ticket_for(ops)
    with pytest.raises(ServiceError, match="about to run"), database.transaction() as session:
        operations_service.stop_run(session, ticket_service.lock_ticket(session, second))


def approved_ticket_for(ops: Ops) -> Any:
    ticket_id = ops.ticket()
    ops.drain()
    ops.decide(ticket_id, ops.user(email="second@example.com"))
    return ticket_id
