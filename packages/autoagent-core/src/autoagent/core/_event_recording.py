"""Capture and deliver events while retaining only live execution metadata."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from time import monotonic_ns, time_ns
from types import MappingProxyType
from typing import Any

from .contract import UNSET
from .errors import ErrorInfo
from .events import (
    _NO_DATA,
    RuntimeEvent,
    RuntimeEventSink,
    RuntimeEventTiming,
    RuntimeEventType,
)
from .scheduler.models import (
    Activation,
    EdgeResolution,
    ExecutionScope,
    LoopBoundaryResolution,
    OccurrenceKey,
    SchedulerDelta,
)
from .values import _OwnedMap

_logger = logging.getLogger("autoagent.core.events.sink")


def event_data(values: dict[str, Any]) -> _OwnedMap:
    """Own a small envelope of already captured business values."""
    return _OwnedMap(values, typed=True)


def event_error(error: ErrorInfo) -> ErrorInfo:
    """A user exception's optional code may be an arbitrary object."""
    return (
        error
        if error.code is None or type(error.code) is str
        else replace(error, code=None)
    )


class EventRecorder:
    __slots__ = (
        "created_ns",
        "full",
        "invocation_id",
        "nodes",
        "overhead_ns",
        "ready",
        "sequence",
        "sink",
        "standard",
    )

    def __init__(self, invocation_id: str, sink: RuntimeEventSink) -> None:
        self.created_ns = monotonic_ns()
        level = sink.level
        if level not in ("basic", "standard", "full"):
            raise ValueError(f"Unknown Runtime Event level {level!r}.")
        self.standard = level != "basic"
        self.full = level == "full"
        self.sink = sink
        self.invocation_id = invocation_id
        self.sequence = 0
        self.overhead_ns = 0
        self.nodes: dict[OccurrenceKey, NodeTrace] = {}
        self.ready: dict[OccurrenceKey, int] | None = {} if self.standard else None

    def charge(
        self, started: int, node: NodeTrace | None = None, *, nested_ns: int = 0
    ) -> None:
        duration = monotonic_ns() - started - nested_ns
        self.overhead_ns += duration
        if node is not None:
            node.overhead_ns += duration

    def emit(
        self,
        event_type: RuntimeEventType,
        payload: dict[str, Any] | None = None,
        *,
        timing: RuntimeEventTiming | None = None,
        data: Any = _NO_DATA,
        started: int | None = None,
        node: NodeTrace | None = None,
    ) -> None:
        if started is None:
            started = monotonic_ns()
        previous_overhead = self.overhead_ns
        self.sequence += 1
        event = RuntimeEvent(
            self.invocation_id,
            self.sequence,
            event_type,
            time_ns() // 1_000,
            timing,
            MappingProxyType(payload or {}),
            data,
        )
        try:
            self.sink.append(event)
        except Exception as exc:  # noqa: BLE001 - Sink code owns delivery failures.
            try:
                _logger.error(
                    "Runtime Event sink failed for %s #%d (%s): %s: %s",
                    self.invocation_id,
                    event.sequence,
                    event_type,
                    type(exc).__name__,
                    str(exc),
                )
            except Exception:  # noqa: BLE001, S110 - Best-effort reporting.
                pass
        finally:
            # A sink may synchronously respond to a just-registered suspension.
            self.charge(started, node, nested_ns=self.overhead_ns - previous_overhead)

    def start_node(self, key: OccurrenceKey, incoming: tuple[Activation, ...]) -> None:
        now = monotonic_ns()
        trace = self.nodes[key] = NodeTrace(self, key, now)
        queue = None
        if self.ready is not None:
            queued = self.ready.pop(key, None)
            if queued is not None:
                queue = RuntimeEventTiming(queue_ns=now - queued)
        trace.emit("NodeStarted", {"incoming": incoming}, timing=queue, started=now)

    def end_node(
        self,
        key: OccurrenceKey,
        kind: RuntimeEventType,
        payload: dict[str, Any] | None = None,
        *,
        data: Any = _NO_DATA,
    ) -> None:
        now = monotonic_ns()
        trace = self.nodes.pop(key)
        trace.emit(
            kind,
            payload,
            timing=RuntimeEventTiming(
                elapsed_ns=now - trace.started_ns,
                event_overhead_ns=trace.overhead_ns,
            ),
            data=data,
            started=now,
        )


@dataclass(slots=True)
class NodeTrace:
    recorder: EventRecorder
    key: OccurrenceKey
    started_ns: int
    overhead_ns: int = 0
    units_ready_ns: int | None = None
    # Only a suspended, response-ready, or retried Unit needs its own metadata.
    progress: dict[int, tuple[int, int | None]] | None = None

    @property
    def full(self) -> bool:
        return self.recorder.full

    def save_progress(
        self, unit: int, segment: int, ready_ns: int | None = None
    ) -> None:
        if self.progress is None:
            self.progress = {}
        self.progress[unit] = segment, ready_ns

    def accept_response(self, unit: int, ready_ns: int) -> None:
        segment, _ = self.progress[unit]
        self.progress[unit] = segment, ready_ns

    def take_progress(self, unit: int) -> tuple[int, int | None]:
        if self.progress:
            return self.progress.pop(unit, (1, self.units_ready_ns))
        return 1, self.units_ready_ns

    def emit(
        self,
        kind: RuntimeEventType,
        payload: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.recorder.emit(
            kind,
            {"node_id": self.key[0], "scope": self.key[1], **(payload or {})},
            node=self,
            **kwargs,
        )

    def hook(
        self,
        kind: RuntimeEventType,
        execution_ns: int,
        *,
        error: ErrorInfo | None = None,
        data: Any = _NO_DATA,
        started: int | None = None,
    ) -> None:
        self.emit(
            kind,
            {"error": event_error(error)} if error is not None else None,
            timing=RuntimeEventTiming(execution_ns=execution_ns),
            data=data,
            started=started,
        )


def call_identity(
    unit: int, attempt: int, segment: int, handler: str | None
) -> dict[str, Any]:
    return {
        "unit_index": unit,
        "attempt": attempt,
        "segment_index": segment,
        "handler": "entry" if handler is None else "continuation",
        "handler_name": handler,
    }


@dataclass(slots=True)
class CallTrace:
    node: NodeTrace
    index: int
    attempt: int
    segment: int
    handler: str | None
    ready_ns: int | None
    started_ns: int | None = None
    chunks: int | None = None

    def start(
        self,
        input_value: Any,
        continuation: tuple[str, Any, Any] | None,
        *,
        streaming: bool,
    ) -> None:
        now = monotonic_ns()
        data = _NO_DATA
        if self.node.full:
            if continuation is not None:
                data = event_data(
                    {"output": continuation[1], "response": continuation[2]}
                )
            elif input_value is not UNSET:
                data = input_value
        timing = (
            None
            if self.ready_ns is None or self.ready_ns > now
            else RuntimeEventTiming(queue_ns=now - self.ready_ns)
        )
        self.chunks = 0 if streaming else None
        self.node.emit(
            "OperatorCallStarted",
            self.identity(),
            timing=timing,
            data=data,
            started=now,
        )
        self.started_ns = monotonic_ns()

    def identity(self) -> dict[str, Any]:
        return call_identity(self.index, self.attempt, self.segment, self.handler)

    def end(
        self,
        kind: RuntimeEventType,
        *,
        data: Any = _NO_DATA,
        error: ErrorInfo | None = None,
        backoff_ns: int | None = None,
        will_retry: bool = False,
        reason: str | None = None,
        suspended: dict[str, Any] | None = None,
        stopped_ns: int | None = None,
    ) -> None:
        if self.started_ns is None:
            return
        started = monotonic_ns()
        stop = started if stopped_ns is None else stopped_ns
        payload = self.identity()
        if self.chunks is not None:
            payload["chunk_count"] = self.chunks
        if error is not None:
            payload.update(error=event_error(error), will_retry=will_retry)
        if reason is not None:
            payload["reason"] = reason
        if suspended is not None:
            payload.update(suspended)
        self.node.emit(
            kind,
            payload,
            timing=RuntimeEventTiming(
                execution_ns=stop - self.started_ns,
                backoff_ns=backoff_ns,
            ),
            data=data,
            started=started,
        )


@dataclass(slots=True)
class RoutingTrace:
    recorder: EventRecorder
    key: OccurrenceKey
    started_ns: int = field(default_factory=monotonic_ns)
    evaluations: dict[str, bool] = field(default_factory=dict)
    conditions: dict[str, RuntimeEventTiming] = field(default_factory=dict)
    resolutions: tuple[EdgeResolution, ...] = ()
    boundaries: tuple[LoopBoundaryResolution, ...] = ()
    committed: bool = False
    edge_overhead_ns: int = 0

    def condition(self, edge_id: str, started: int | None) -> RuntimeEventTiming | None:
        if started is None:
            return None
        result = RuntimeEventTiming(execution_ns=monotonic_ns() - started)
        self.conditions[edge_id] = result
        return result

    def edge_failed(
        self, edge_id: str, error: ErrorInfo, timing: RuntimeEventTiming | None
    ) -> None:
        previous = self.recorder.overhead_ns
        self.recorder.emit(
            "EdgeFailed",
            {
                "node_id": self.key[0],
                "scope": self.key[1],
                "edge_id": edge_id,
                "error": event_error(error),
            },
            timing=timing,
        )
        self.edge_overhead_ns += self.recorder.overhead_ns - previous

    def prepare(
        self, delta: SchedulerDelta, failed_scopes: set[ExecutionScope]
    ) -> None:
        started = monotonic_ns()
        failed_here = () if delta.failure is None else delta.failure.failed_scopes
        self.resolutions = tuple(item for item in delta.resolutions if item.selected)
        self.boundaries = tuple(
            item
            for item in delta.boundary_resolutions
            if item.selected
            and item.loop_scope not in failed_scopes
            and item.loop_scope not in failed_here
        )
        previous = self.recorder.overhead_ns
        self.recorder.charge(started)
        self.edge_overhead_ns += self.recorder.overhead_ns - previous

    def finish(self) -> None:
        now = monotonic_ns()
        timing = None
        if self.recorder.standard:
            timing = RuntimeEventTiming(
                execution_ns=max(0, now - self.started_ns - self.edge_overhead_ns),
                conditions=MappingProxyType(self.conditions),
            )
        self.recorder.emit(
            "RoutingResolved",
            {
                "node_id": self.key[0],
                "scope": self.key[1],
                "evaluated": MappingProxyType(self.evaluations),
                "committed": self.committed,
                "resolutions": self.resolutions if self.committed else (),
                "boundaries": self.boundaries if self.committed else (),
            },
            timing=timing,
            started=now,
        )
