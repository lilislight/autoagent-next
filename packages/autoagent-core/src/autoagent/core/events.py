"""Public runtime execution records and synchronous event delivery."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import Any, Literal, cast

from .user_events import UserEvent

RuntimeEventLevel = Literal["basic", "standard", "full"]
RuntimeEventType = Literal[
    "InvocationCreated",
    "InvocationStarted",
    "InvocationResumed",
    "InvocationPaused",
    "InvocationSuspended",
    "InvocationCompleted",
    "InvocationFailed",
    "InvocationCancelled",
    "NodeStarted",
    "NodeCompleted",
    "NodeFailed",
    "NodeCancelled",
    "OperatorCallStarted",
    "OperatorCallCompleted",
    "OperatorCallFailed",
    "OperatorCallCancelled",
    "OperatorCallSuspended",
    "InputMapped",
    "Aggregated",
    "OutputBound",
    "RoutingResolved",
    "EdgeFailed",
    "SchedulerFailed",
    "SuspensionResponded",
]
_EMPTY = MappingProxyType({})
_NO_DATA = object()


@dataclass(frozen=True, slots=True)
class RuntimeEventTiming:
    """Applicable monotonic durations in nanoseconds."""

    elapsed_ns: int | None = None
    execution_ns: int | None = None
    queue_ns: int | None = None
    event_overhead_ns: int | None = None
    backoff_ns: int | None = None
    conditions: Mapping[str, RuntimeEventTiming] = field(default_factory=lambda: _EMPTY)


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """An execution fact. Timestamp is Unix epoch microseconds."""

    invocation_id: str
    sequence: int
    event_type: RuntimeEventType
    timestamp: int
    timing: RuntimeEventTiming | None = None
    payload: Mapping[str, Any] = field(default_factory=lambda: _EMPTY)
    data: Any = field(default=_NO_DATA, repr=False)

    has_data: bool = True

    def __post_init__(self) -> None:
        if self.data is _NO_DATA:
            object.__setattr__(self, "data", None)
            object.__setattr__(self, "has_data", False)


RuntimeEventHandler = Callable[[RuntimeEvent], None]


def _runtime_level(level: RuntimeEventLevel) -> RuntimeEventLevel:
    text = str.__str__(level) if issubclass(type(level), str) else None
    if text not in ("basic", "standard", "full"):
        raise ValueError(f"Unknown Runtime Event level {level!r}.")
    return cast(RuntimeEventLevel, text)


def _check_event_handler(handler: Callable[..., Any], name: str) -> None:
    target = handler
    while isinstance(target, partial):
        target = target.func
    if not callable(handler):
        raise TypeError(f"{name} must be a callable.")
    for method in (target, type(target).__call__):
        if (
            inspect.iscoroutinefunction(method)
            or inspect.isgeneratorfunction(method)
            or inspect.isasyncgenfunction(method)
        ):
            raise TypeError(f"{name} must be synchronous and non-generator.")

    try:
        signature = inspect.signature(handler, follow_wrapped=False)
    except (TypeError, ValueError):
        # Some valid callables do not expose a Python signature.
        return
    try:
        signature.bind(None)
    except TypeError as exc:
        raise TypeError(f"{name} must accept an event argument.") from exc


def log_runtime_event(
    event: RuntimeEvent,
    *,
    logger: logging.Logger | None = None,
    log_level: int = logging.INFO,
) -> None:
    """Log a Runtime Event and expose the original object as structured extra."""
    logger = _event_logger if logger is None else logger
    if not logger.isEnabledFor(log_level):
        return
    message = "%s invocation_id=%s sequence=%d timestamp_us=%d timing=%s payload=%s"
    args: tuple[object, ...] = (
        event.event_type,
        event.invocation_id,
        event.sequence,
        event.timestamp,
        event.timing,
        event.payload,
    )
    if event.has_data:
        message += " data=%r"
        args += (event.data,)
    logger.log(log_level, message, *args, extra={"runtime_event": event})


def log_user_event(
    event: UserEvent,
    *,
    logger: logging.Logger | None = None,
    log_level: int = logging.INFO,
) -> None:
    """Log a User Event and expose the original object as structured extra."""
    logger = _event_logger if logger is None else logger
    if not logger.isEnabledFor(log_level):
        return
    logger.log(
        log_level,
        "UserEvent invocation_id=%s sequence=%d timestamp_us=%d type=%s data=%r",
        event.invocation_id,
        event.sequence,
        event.timestamp,
        event.type,
        event.data,
        extra={"user_event": event},
    )


_event_logger = logging.getLogger("autoagent.core.events.runtime")
