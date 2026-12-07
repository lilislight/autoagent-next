"""Public runtime execution records and synchronous delivery protocol."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol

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
