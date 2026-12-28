"""The only actions the agent can ever run, and the rules that decide their risk.

All of them are SIMULATED: they change rows in `simulated_operations`, never real
infrastructure. A real action would implement the same three calls against its target:

* `dispatch`  do it, passing the idempotency key so the target can ignore a repeat
* `lookup`    ask the target what happened for a key (None = it never arrived)
* `verify`    check the result independently
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from it_copilot.core import config, database, security
from it_copilot.operations.models import RISK_LEVELS, SimulatedOperation

Result = dict[str, Any]


class OutcomeUnknown(Exception):
    """The target cannot say whether an operation happened, so it must not be repeated."""


class ActionRefused(Exception):
    """The target definitely did not do it. Any other error leaves the outcome in doubt."""


def _dispatch(action_type: str, outcome: Result) -> Callable[[str, str], Result]:
    def dispatch(key: str, target: str) -> Result:
        """Target-side idempotency: a repeated key is counted but changes nothing."""
        statement = (
            insert(SimulatedOperation)
            .values(
                idempotency_key=key,
                action_type=action_type,
                target=target,
                outcome={**outcome, "simulated": True},
                request_count=1,
            )
            .on_conflict_do_update(
                index_elements=[SimulatedOperation.idempotency_key],
                set_={"request_count": SimulatedOperation.request_count + 1},
            )
            .returning(SimulatedOperation.outcome)
        )
        with database.transaction() as session:
            return dict(session.scalar(statement))

    return dispatch


def _lookup(key: str) -> Result | None:
    with database.transaction() as session:
        outcome = session.scalar(
            select(SimulatedOperation.outcome).where(SimulatedOperation.idempotency_key == key)
        )
    return dict(outcome) if outcome else None


def _verify(expected: Result) -> Callable[[str, str], tuple[bool, Result]]:
    def verify(key: str, target: str) -> tuple[bool, Result]:
        actual = _lookup(key)
        passed = actual is not None and all(actual.get(k) == v for k, v in expected.items())
        return passed, {"expected": expected, "observed": actual, "simulated": True}

    return verify


@dataclass(frozen=True)
class Action:
    action_type: str
    label: str
    description: str  # shown to the model and to approvers
    base_risk: str
    impact: str
    expected_result: str
    verification_plan: str
    dispatch: Callable[[str, str], Result]
    lookup: Callable[[str], Result | None]
    verify: Callable[[str, str], tuple[bool, Result]]


def _simulated(
    action_type: str,
    label: str,
    description: str,
    risk: str,
    impact: str,
    expected_result: str,
    verification_plan: str,
    outcome: Result,
) -> Action:
    return Action(
        action_type,
        label,
        description,
        risk,
        impact,
        expected_result,
        verification_plan,
        dispatch=_dispatch(action_type, outcome),
        lookup=_lookup,
        verify=_verify(outcome),
    )


REGISTRY: dict[str, Action] = {
    action.action_type: action
    for action in (
        _simulated(
            "vpn_session_reset",
            "Reset VPN session",
            "End the user's stuck VPN session so that they can connect again.",
            "low",
            "Any VPN connection the user has open is dropped.",
            "The user can start a new VPN connection.",
            "Check that the VPN gateway shows no stale session for the user.",
            {"session_state": "cleared"},
        ),
        _simulated(
            "account_unlock",
            "Unlock account",
            "Unlock a user account that was locked after failed sign-ins.",
            "medium",
            "Sign-in is allowed again. Risky if the failed sign-ins were an attack.",
            "The user can sign in with their existing password.",
            "Check that the directory reports the account as unlocked.",
            {"account_state": "unlocked"},
        ),
        _simulated(
            "printer_service_restart",
            "Restart printer service",
            "Restart the print service for a stuck printer or print queue.",
            "low",
            "Jobs waiting in the queue are sent again and printing stops for about a minute.",
            "The print queue accepts and prints jobs.",
            "Check that the print service is running.",
            {"service_state": "running"},
        ),
        _simulated(
            "password_reset_request",
            "Request password reset",
            "Send the user a password-reset link through the official process.",
            "high",
            "The user's current password stops working once they complete the reset.",
            "The user receives a reset link and sets a new password.",
            "Check that the reset request was accepted.",
            {"reset_state": "link_sent"},
        ),
        _simulated(
            "app_health_check",
            "Check application health",
            "Run a read-only health check on an application service.",
            "low",
            "None: this only reads the service status.",
            "The service reports whether it is healthy.",
            "Check that the health check returned a status.",
            {"service_health": "healthy"},
        ),
    )
}


def get_action(action_type: str) -> Action | None:
    return REGISTRY.get(action_type) if config.get_settings().SIMULATED_ACTIONS_ENABLED else None


@dataclass(frozen=True)
class Risk:
    level: str
    reason: str
    required_permission: str
    blocked: bool


def assess_risk(
    action: Action, *, priority: str, category: str, unconfirmed_before: bool = False
) -> Risk:
    """Fixed rules only: nothing the model writes can change the result.

    `unconfirmed_before`: this action was already sent for this ticket, with an unknown result.
    """
    level = RISK_LEVELS.index(action.base_risk)
    reasons = [f"{action.label} is rated {action.base_risk} risk."]
    if category == "Security":
        level += 1
        reasons.append("Raised one level because this is a security ticket.")
    if priority == "P1" and action.base_risk != "low":
        level += 1
        reasons.append("Raised one level because a P1 incident is in progress.")
    if unconfirmed_before:
        level = max(level, RISK_LEVELS.index("high"))
        reasons.append(
            "Raised to high because an earlier attempt has no confirmed result. "
            "Check the target system before approving, or it may run twice."
        )
    name = RISK_LEVELS[min(level, len(RISK_LEVELS) - 1)]
    elevated = name in ("high", "critical")
    if name == "critical":
        reasons.append("Critical actions are blocked and must be handled by a person.")
    elif elevated:
        reasons.append("Only an Admin can approve high risk actions.")
    return Risk(
        level=name,
        reason=" ".join(reasons),
        required_permission=security.APPROVE_ELEVATED if elevated else security.APPROVE,
        blocked=name == "critical",
    )
