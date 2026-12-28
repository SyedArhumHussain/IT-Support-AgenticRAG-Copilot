"""Timed spans for the operations agent: always logged, and sent to Langfuse if configured.

Spans carry IDs, step names, durations and outcomes. They never carry ticket text, answers,
prompts or keys.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from it_copilot.core import config
from it_copilot.core.config import secret_value
from it_copilot.core.logging import get_logger

log = get_logger(__name__)


@lru_cache(maxsize=1)
def get_langfuse() -> Any | None:
    settings = config.get_settings()
    secret = secret_value(settings.LANGFUSE_SECRET_KEY)
    if not settings.LANGFUSE_PUBLIC_KEY or not secret:
        return None
    from langfuse import Langfuse

    return Langfuse(
        public_key=settings.LANGFUSE_PUBLIC_KEY,
        secret_key=secret,
        base_url=settings.LANGFUSE_HOST,
        # Only our own spans: other libraries could put prompts or ticket text in theirs.
        should_export_span=lambda span: (span.name or "").startswith("ops."),
    )


def _fields(values: dict[str, Any]) -> str:
    return " ".join(f"{key}={value}" for key, value in values.items() if value is not None)


@contextmanager
def _langfuse_span(name: str, kind: str, fields: dict[str, Any]) -> Iterator[Any]:
    try:
        client = get_langfuse()
        manager = (
            client.start_as_current_observation(
                name=name, as_type=kind, metadata={k: str(v) for k, v in fields.items()}
            )
            if client
            else None
        )
    except Exception:  # tracing must never stop the agent
        log.warning("Langfuse is unavailable")
        manager = None
    if manager is None:
        yield None
        return
    with manager as observation:
        yield observation


@contextmanager
def span(name: str, kind: str = "span", **fields: Any) -> Iterator[dict[str, Any]]:
    """Time a block. Add results to the yielded dict to include them in the log line."""
    started = time.perf_counter()
    outcome: dict[str, Any] = {}
    error: BaseException | None = None
    with _langfuse_span(f"ops.{name}", kind, fields) as observation:
        try:
            yield outcome
        except BaseException as exc:
            # GraphInterrupt is how a step pauses for a person, not a failure.
            paused = type(exc).__name__ == "GraphInterrupt"
            outcome["outcome"] = "paused" if paused else f"error:{type(exc).__name__}"
            error = exc
        finally:
            elapsed = int((time.perf_counter() - started) * 1000)
            outcome.setdefault("outcome", "ok")
            log.info("span=%s duration_ms=%d %s", name, elapsed, _fields({**fields, **outcome}))
            if observation is not None:
                failed = str(outcome["outcome"]).startswith("error")
                observation.update(
                    metadata={k: str(v) for k, v in {**fields, **outcome}.items()},
                    level="ERROR" if failed else "DEFAULT",
                )
    # Raised only after the span has closed: tracing would record the exception's text.
    if error is not None:
        raise error


def event(name: str, **fields: Any) -> None:
    with span(name, **fields):
        pass


def flush() -> None:
    if get_langfuse.cache_info().currsize and (client := get_langfuse()):
        client.flush()
