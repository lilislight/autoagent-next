"""Public runtime execution records and synchronous event sinks."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol

from .values import typed_record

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

    @property
    def has_data(self) -> bool:
        return self.data is not _NO_DATA


class RuntimeEventSink(Protocol):
    """Receive a generated runtime event synchronously."""

    @property
    def level(self) -> RuntimeEventLevel: ...

    def append(self, event: RuntimeEvent) -> None: ...


class LoggingRuntimeEventSink:
    """Log events synchronously with standard logging.

    `level` controls event collection, and `log_level` sets logging severity.
    The application configures handlers and filters. Each record exposes the
    original event as `runtime_event` for structured handlers.
    """

    def __init__(
        self,
        level: RuntimeEventLevel = "basic",
        *,
        logger: logging.Logger | None = None,
        log_level: int = logging.INFO,
    ) -> None:
        self._level = level
        self._logger = (
            logging.getLogger("autoagent.core.events.runtime")
            if logger is None
            else logger
        )
        self._log_level = log_level

    @property
    def level(self) -> RuntimeEventLevel:
        return self._level

    def append(self, event: RuntimeEvent) -> None:
        if not self._logger.isEnabledFor(self._log_level):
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
            args += (typed_record(event.data),)
        self._logger.log(
            self._log_level, message, *args, extra={"runtime_event": event}
        )
