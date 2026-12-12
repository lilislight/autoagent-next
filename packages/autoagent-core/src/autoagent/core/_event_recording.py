"""Capture and deliver events while retaining only live execution metadata."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import monotonic_ns, time_ns
from types import MappingProxyType
from typing import Any

from .contract import UNSET
from .errors import ErrorInfo
from .events import (
    _EMPTY,
    _NO_DATA,
    RuntimeEvent,
    RuntimeEventHandler,
    RuntimeEventLevel,
    RuntimeEventTiming,
    RuntimeEventType,
)
from .executor.hooks import call_hook
from .scheduler.models import (
    Activation,
    EdgeResolution,
    ExecutionScope,
    LoopBoundaryResolution,
    OccurrenceKey,
    SchedulerDelta,
)

_logger = logging.getLogger("autoagent.core.events.handler")


def exception_message(error: BaseException) -> str:
    """Read a stored message without running exception or argument formatters."""
    args = BaseException.args.__get__(error)
    if type(args) is tuple:
        for arg in args:
            if type(arg) is str:
                return arg
    return ""


def event_exception(
    error: BaseException, key: OccurrenceKey | None = None, index: int | None = None
) -> ErrorInfo:
    return ErrorInfo(
        type.__getattribute__(type(error), "__name__"),
        exception_message(error),
        None if key is None else key[0],
        "runtime",
        index,
        scope=None
        if key is None
        else tuple((frame.loop_region_id, frame.iteration) for frame in key[1]),
    )


def seconds_ns(seconds: float) -> int:
    whole = int(seconds)
    return whole * 1_000_000_000 + round((seconds - whole) * 1_000_000_000)


def activation_fields(activation: Activation) -> dict[str, Any]:
    return {
        "edge_id": activation.edge_id,
        "source_occurrence_id": activation.source_occurrence_id,
    }


def resolution_fields(resolution: EdgeResolution) -> dict[str, Any]:
    activation = resolution.activation
    return {
        "edge_id": resolution.edge_id,
        "target_node_id": resolution.target_node_id,
        "target_scope": resolution.target_scope,
        "activation": None if activation is None else activation_fields(activation),
        "failed": resolution.failed,
    }


def boundary_fields(boundary: LoopBoundaryResolution) -> dict[str, Any]:
    activation = boundary.activation
    return {
        "loop_region_id": boundary.loop_region_id,
        "loop_scope": boundary.loop_scope,
        "edge_id": boundary.edge_id,
        "activation": None if activation is None else activation_fields(activation),
    }


class EventRecorder:
    __slots__ = (
        "cancel_reason",
        "created_ns",
        "full",
        "handler",
        "invocation_id",
        "nodes",
        "overhead_ns",
        "ready",
        "sequence",
        "standard",
    )

    def __init__(
        self, invocation_id: str, handler: RuntimeEventHandler, level: RuntimeEventLevel
    ) -> None:
        self.created_ns = monotonic_ns()
        self.standard = level != "basic"
        self.full = level == "full"
        self.handler = handler
        self.invocation_id = invocation_id
        self.sequence = 0
        self.overhead_ns = 0
        self.cancel_reason: str | None = None
        self.nodes: dict[OccurrenceKey, NodeTrace] = {}
        self.ready: dict[OccurrenceKey, int] | None = {} if self.standard else None

    def charge(self, started: int, node: NodeTrace | None = None) -> int:
        finished = monotonic_ns()
        duration = finished - started
        self.overhead_ns += duration
        if node is not None:
            node.overhead_ns += duration
        return finished

    def emit(
        self,
        event_type: RuntimeEventType,
        payload: dict[str, Any] | MappingProxyType[str, Any] | None = None,
        *,
        timing: RuntimeEventTiming | None = None,
        data: Any = _NO_DATA,
        started: int | None = None,
        node: NodeTrace | None = None,
        starting_call: CallTrace | None = None,
    ) -> None:
        if started is None:
            started = monotonic_ns()
        previous_overhead = self.overhead_ns
        self.sequence += 1
        has_data = data is not _NO_DATA
        event = RuntimeEvent(
            self.invocation_id,
            self.sequence,
            event_type,
            time_ns() // 1_000,
            timing,
            MappingProxyType(payload)
            if type(payload) is dict
            else _EMPTY
            if payload is None
            else payload,
            data if has_data else None,
            has_data,
        )
        try:
            call_hook(self.handler, event)
        except Exception as exc:  # noqa: BLE001 - The handler owns delivery failures.
            try:
                _logger.error(
                    "Runtime Event handler failed for %s #%d (%s): %s: %s",
                    self.invocation_id,
                    event.sequence,
                    event_type,
                    type.__getattribute__(type(exc), "__name__"),
                    exception_message(exc),
                )
            except Exception:  # noqa: BLE001, S110 - Best-effort reporting.
                pass
        finally:
            # A handler may synchronously respond to a just-registered suspension.
            finished = monotonic_ns()
            duration = finished - started
            if node is not None:
                node.overhead_ns += duration - (self.overhead_ns - previous_overhead)
            self.overhead_ns = previous_overhead + duration
            if starting_call is not None:
                # Settle the recorded start even if delivery interrupted the call.
                starting_call.started_ns = finished

    def start_node(self, key: OccurrenceKey, incoming: tuple[Activation, ...]) -> None:
        now = monotonic_ns()
        trace = self.nodes[key] = NodeTrace(self, key, now)
        queue = None
        if self.ready is not None:
            queued = self.ready.pop(key, None)
            if queued is not None:
                queue = RuntimeEventTiming(queue_ns=now - queued)
        trace.emit(
            "NodeStarted",
            {"incoming": tuple(activation_fields(item) for item in incoming)},
            timing=queue,
            started=now,
        )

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
                elapsed_ns=None if trace.started_ns is None else now - trace.started_ns,
                event_overhead_ns=trace.overhead_ns,
            ),
            data=data,
            started=now,
        )

    def begin_cancelling_nodes(self, reason: str) -> None:
        self.cancel_reason = reason
        for trace in tuple(self.nodes.values()):
            trace.progress = None
            if trace.active_slots == 0:
                self.end_node(trace.key, "NodeCancelled", {"reason": reason})


@dataclass(slots=True)
class NodeTrace:
    recorder: EventRecorder
    key: OccurrenceKey
    started_ns: int | None
    overhead_ns: int = 0
    units_ready_ns: int | None = None
    active_slots: int = 0
    # Only a suspended, response-ready, or retried Unit needs its own metadata.
    progress: dict[int, int | float] | None = None

    @property
    def full(self) -> bool:
        return self.recorder.full

    def save_progress(
        self,
        unit: int,
        ready: int | float,  # noqa: PYI041
    ) -> None:
        if self.progress is None:
            self.progress = {}
        self.progress[unit] = ready

    def accept_response(self, unit: int, ready_ns: int) -> None:
        started = monotonic_ns()
        self.save_progress(unit, ready_ns)
        self.recorder.charge(started, self)

    def take_progress(self, unit: int) -> int | float | None:
        return self.progress.pop(unit, None) if self.progress else None

    def close_slot(self, *, invocation_cancelled: bool) -> None:
        self.active_slots -= 1
        if (
            self.active_slots == 0
            and (reason := self.recorder.cancel_reason) is not None
        ):
            self.recorder.end_node(
                self.key,
                "NodeCancelled",
                {"reason": "invocation_cancelled" if invocation_cancelled else reason},
            )

    def emit(
        self,
        kind: RuntimeEventType,
        payload: dict[str, Any] | None = None,
        *,
        timing: RuntimeEventTiming | None = None,
        data: Any = _NO_DATA,
        started: int | None = None,
    ) -> None:
        if started is None:
            started = monotonic_ns()
        fields = {"node_id": self.key[0], "scope": self.key[1]}
        if payload is not None:
            fields.update(payload)
        self.recorder.emit(
            kind,
            fields,
            timing=timing,
            data=data,
            started=started,
            node=self,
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
        if started is None:
            started = monotonic_ns()
        self.emit(
            kind,
            {"error": error} if error is not None else None,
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
    payload: MappingProxyType[str, Any] | None = None
    ready: int | float | None = None  # Nanoseconds, or a retry's loop-time deadline.
    started_ns: int | None = None
    chunks: int | None = None

    def prepare(
        self,
        unit: int,
        attempt: int,
        segment: int,
        handler: str | None,
        ready: int | float | None,  # noqa: PYI041
    ) -> None:
        # Each fact owns the same immutable identity until the next slot iteration.
        node_id, scope = self.node.key
        self.payload = MappingProxyType(
            {
                "node_id": node_id,
                "scope": scope,
                "unit_index": unit,
                "attempt": attempt,
                "segment_index": segment,
                "handler": "entry" if handler is None else "continuation",
                "handler_name": handler,
            }
        )
        self.ready = ready
        self.started_ns = None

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
                data = {"output": continuation[1], "response": continuation[2]}
            elif input_value is not UNSET:
                data = input_value
        queue_ns = None
        if type(self.ready) is float:
            wait = asyncio.get_running_loop().time() - self.ready
            if wait >= 0:
                queue_ns = seconds_ns(wait)
        elif self.ready is not None and self.ready <= now:
            queue_ns = now - self.ready
        timing = RuntimeEventTiming(queue_ns=queue_ns) if queue_ns is not None else None
        self.chunks = 0 if streaming else None
        self.node.recorder.emit(
            "OperatorCallStarted",
            self.payload,
            timing=timing,
            data=data,
            started=now,
            node=self.node,
            starting_call=self,
        )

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
        payload = self.payload
        if (
            self.chunks is not None
            or error is not None
            or reason is not None
            or suspended is not None
        ):
            payload = dict(payload)
            if self.chunks is not None:
                payload["chunk_count"] = self.chunks
            if error is not None:
                payload.update(error=error, will_retry=will_retry)
            if reason is not None:
                payload["reason"] = reason
            if suspended is not None:
                payload.update(suspended)
        self.node.recorder.emit(
            kind,
            payload,
            timing=RuntimeEventTiming(
                execution_ns=stop - self.started_ns,
                backoff_ns=backoff_ns,
            ),
            data=data,
            started=started,
            node=self.node,
        )


@dataclass(slots=True)
class RoutingTrace:
    recorder: EventRecorder
    key: OccurrenceKey
    started_ns: int = field(default_factory=monotonic_ns)
    evaluations: dict[str, bool] = field(default_factory=dict)
    conditions: dict[str, RuntimeEventTiming] | None = None
    resolutions: tuple[EdgeResolution, ...] = ()
    boundaries: tuple[LoopBoundaryResolution, ...] = ()
    committed: bool = False
    edge_overhead_ns: int = 0

    def __post_init__(self) -> None:
        self.started_ns = self.recorder.charge(self.started_ns)

    def condition(self, edge_id: str, started: int | None) -> RuntimeEventTiming | None:
        if started is None:
            return None
        finished = monotonic_ns()
        result = RuntimeEventTiming(execution_ns=finished - started)
        if self.conditions is None:
            self.conditions = {}
        self.conditions[edge_id] = result
        self.edge_overhead_ns += self.recorder.charge(finished) - finished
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
                "error": error,
            },
            timing=timing,
        )
        self.edge_overhead_ns += self.recorder.overhead_ns - previous

    def prepare(
        self, delta: SchedulerDelta, failed_scopes: set[ExecutionScope]
    ) -> None:
        started = monotonic_ns()
        failed_here = () if delta.failure is None else delta.failure.failed_scopes
        resolutions = delta.resolutions
        self.resolutions = (
            resolutions
            if len(resolutions) == 1 and resolutions[0].selected
            else tuple(item for item in resolutions if item.selected)
        )
        if delta.boundary_resolutions:
            self.boundaries = tuple(
                item
                for item in delta.boundary_resolutions
                if item.selected
                and item.loop_scope not in failed_scopes
                and item.loop_scope not in failed_here
            )
        self.edge_overhead_ns += self.recorder.charge(started) - started

    def finish(self) -> None:
        now = monotonic_ns()
        timing = None
        if self.recorder.standard:
            timing = RuntimeEventTiming(
                execution_ns=max(0, now - self.started_ns - self.edge_overhead_ns),
                conditions=_EMPTY
                if self.conditions is None
                else MappingProxyType(self.conditions),
            )
        self.recorder.emit(
            "RoutingResolved",
            {
                "node_id": self.key[0],
                "scope": self.key[1],
                "evaluated": MappingProxyType(self.evaluations),
                "committed": self.committed,
                "resolutions": tuple(
                    resolution_fields(item) for item in self.resolutions
                )
                if self.committed
                else (),
                "boundaries": tuple(boundary_fields(item) for item in self.boundaries)
                if self.committed
                else (),
            },
            timing=timing,
            started=now,
        )
