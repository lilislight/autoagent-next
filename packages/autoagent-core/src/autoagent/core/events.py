"""Public runtime execution records and synchronous event delivery."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast, get_args

from .codec import _DEFAULT_CODEC, Codec
from .errors import ErrorInfo, SerializationError
from .scheduler.models import (
    Activation,
    EdgeResolution,
    LoopBoundaryResolution,
    LoopIteration,
)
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

    @property
    def has_data(self) -> bool:
        return self.data is not _NO_DATA

    def to_json(self, *, codec: Codec | None = None) -> str:
        """Encode this fact and its optional business data."""
        fields = (
            self.invocation_id,
            self.sequence,
            self.event_type,
            self.timestamp,
            self.timing,
            self.payload,
        )
        value = (*fields, self.data) if self.has_data else fields
        return (codec or _DEFAULT_CODEC)._dumps(
            "runtime-event", value, _RUNTIME_RECORDS
        )

    @classmethod
    def from_json(cls, data: str, *, codec: Codec | None = None) -> RuntimeEvent:
        """Decode a Runtime Event, preserving the absence of data."""
        value = (codec or _DEFAULT_CODEC)._loads(
            "runtime-event", data, _RUNTIME_RECORDS
        )
        if (
            type(value) is not tuple
            or len(value) not in (6, 7)
            or type(value[0]) is not str
            or type(value[1]) is not int
            or type(value[2]) is not str
            or value[2] not in get_args(RuntimeEventType)
            or type(value[3]) is not int
            or type(value[4]) not in (type(None), RuntimeEventTiming)
            or not isinstance(value[5], Mapping)
        ):
            raise SerializationError("Invalid Runtime Event fields.")
        return cls(*value)


_RUNTIME_RECORDS = (
    RuntimeEventTiming,
    ErrorInfo,
    LoopIteration,
    Activation,
    EdgeResolution,
    LoopBoundaryResolution,
)


class EventSink(Protocol):
    """Receive enabled event categories synchronously."""

    @property
    def runtime_event_enabled(self) -> bool: ...

    @property
    def user_event_enabled(self) -> bool: ...

    @property
    def runtime_level(self) -> RuntimeEventLevel: ...

    def append_runtime_event(self, event: RuntimeEvent) -> None: ...

    def append_user_event(self, event: UserEvent) -> None: ...


def _sink_configuration(sink: EventSink) -> tuple[RuntimeEventLevel | None, bool]:
    runtime_enabled = getattr(sink, "runtime_event_enabled", None)
    if type(runtime_enabled) is not bool:
        raise TypeError("EventSink.runtime_event_enabled must be a bool.")
    user_enabled = getattr(sink, "user_event_enabled", None)
    if type(user_enabled) is not bool:
        raise TypeError("EventSink.user_event_enabled must be a bool.")

    runtime_level = None
    if runtime_enabled:
        level = getattr(sink, "runtime_level", None)
        text = str.__str__(level) if issubclass(type(level), str) else None
        if text not in ("basic", "standard", "full"):
            raise ValueError(f"Unknown Runtime Event level {level!r}.")
        runtime_level = cast(RuntimeEventLevel, text)
        _check_sink_method(sink, "append_runtime_event")
    if user_enabled:
        _check_sink_method(sink, "append_user_event")
    return runtime_level, user_enabled


def _check_sink_method(sink: EventSink, name: str) -> None:
    method = getattr(sink, name, None)
    target = method
    while isinstance(target, partial):
        target = target.func
    if not callable(target) or getattr(target, "__func__", target) is getattr(
        EventSink, name
    ):
        raise TypeError(f"EventSink.{name} must be a callable.")
    for handler in (target, type(target).__call__):
        if (
            inspect.iscoroutinefunction(handler)
            or inspect.isgeneratorfunction(handler)
            or inspect.isasyncgenfunction(handler)
        ):
            raise TypeError(f"EventSink.{name} must be synchronous and non-generator.")

    try:
        signature = inspect.signature(method, follow_wrapped=False)
    except (TypeError, ValueError):
        # Some valid callables do not expose a Python signature.
        return
    try:
        signature.bind(None)
    except TypeError as exc:
        raise TypeError(f"EventSink.{name} must accept an event argument.") from exc


class LoggingEventSink:
    """Log enabled events synchronously with standard logging.

    The application configures handlers and filters. Each record exposes the
    original event as `runtime_event` or `user_event` for structured handlers.
    """

    def __init__(
        self,
        *,
        runtime_event_enabled: bool = True,
        user_event_enabled: bool = True,
        runtime_level: RuntimeEventLevel = "basic",
        logger: logging.Logger | None = None,
        log_level: int = logging.INFO,
    ) -> None:
        self.runtime_event_enabled = runtime_event_enabled
        self.user_event_enabled = user_event_enabled
        self.runtime_level = runtime_level
        self._logger = (
            logging.getLogger("autoagent.core.events.runtime")
            if logger is None
            else logger
        )
        self._log_level = log_level

    def append_runtime_event(self, event: RuntimeEvent) -> None:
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
            args += (event.data,)
        self._logger.log(
            self._log_level, message, *args, extra={"runtime_event": event}
        )

    def append_user_event(self, event: UserEvent) -> None:
        if not self._logger.isEnabledFor(self._log_level):
            return
        self._logger.log(
            self._log_level,
            "UserEvent invocation_id=%s sequence=%d timestamp_us=%d phase=%s "
            "node_id=%s scope=%s unit_index=%s attempt=%s segment_index=%s "
            "handler=%s handler_name=%s suspension_id=%s continuation_name=%s "
            "kind=%s payload=%r",
            event.invocation_id,
            event.sequence,
            event.timestamp,
            event.phase,
            event.node_id,
            event.scope,
            event.unit_index,
            event.attempt,
            event.segment_index,
            event.handler,
            event.handler_name,
            event.suspension_id,
            event.continuation_name,
            event.kind,
            event.payload,
            extra={"user_event": event},
        )
