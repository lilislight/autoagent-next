"""Extract and reconstruct the logical state of a parked invocation."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from heapq import heapify
from time import monotonic, monotonic_ns, time_ns
from typing import Any

from .._event_recording import EventRecorder, NodeTrace, seconds_ns
from .._user_event_recording import UserEventRecorder
from ..codec import _DEFAULT_CODEC, Codec
from ..compiler import WorkflowIR
from ..errors import SerializationError
from ..events import EventSink, _sink_configuration
from ..scheduler.models import (
    Activation,
    EdgeResolution,
    ExecutionScope,
    FailedScopeChoices,
    LoopBoundaryResolution,
    LoopIteration,
    OccurrenceKey,
)
from .result import ErrorInfo, InvocationStatus, SuspensionID, SuspensionInfo
from .state import NodeExecution, Occurrence, RuntimeState, Unit, WaitingSegment

_NS_PER_SECOND = 1_000_000_000


@dataclass(frozen=True, slots=True)
class _NodeState:
    inputs: Any
    remaining: int
    outputs: list[Any] | None
    next_index: int
    pending: tuple[Unit, ...]


@dataclass(slots=True)
class _NodeTiming:
    elapsed_ns: int | None
    overhead_ns: int
    units_queue_age_ns: int | None
    unit_queue: dict[int, tuple[int, int, int]]


@dataclass(slots=True)
class EventProgress:
    at_wall_ns: int
    elapsed_ns: int | None
    overhead_ns: int
    nodes: dict[OccurrenceKey, _NodeTiming]
    ready: dict[OccurrenceKey, int]

    def consume_ready(self, key: OccurrenceKey) -> None:
        self.ready = _discard_timing(self.ready, key)

    def consume_unit(self, key: OccurrenceKey, index: int) -> None:
        if (trace := self.nodes.get(key)) is not None:
            trace.unit_queue = _discard_timing(trace.unit_queue, index)

    def finish_admitting_fresh_units(self, key: OccurrenceKey) -> None:
        if (trace := self.nodes.get(key)) is not None:
            trace.units_queue_age_ns = None

    def finish_node(self, key: OccurrenceKey) -> None:
        self.nodes = _discard_timing(self.nodes, key)


def _discard_timing[K, V](entries: dict[K, V], key: K) -> dict[K, V]:
    if entries.pop(key, None) is not None:
        size = len(entries)
        if size == 0:
            entries.clear()
        elif size & (size - 1) == 0:
            # Geometric compaction releases the old table without copying it on
            # each removal when a small number of eligible records remain.
            return dict(entries.items())
    return entries


@dataclass(frozen=True, slots=True)
class Checkpoint:
    invocation_id: str
    workflow_id: str
    workflow_version: str
    entry: str
    status: InvocationStatus
    at_wall_ns: int
    input_value: Any
    context: dict[str, Any]
    occurrences: tuple[Occurrence, ...]
    ready: tuple[OccurrenceKey, ...]
    executions: dict[OccurrenceKey, _NodeState]
    runnable: tuple[OccurrenceKey, ...]
    waiting: dict[SuspensionID, tuple[WaitingSegment, Any]]
    retries: tuple[tuple[int, int, OccurrenceKey, Unit], ...]
    completed_root_nodes: set[str]
    failed_loop_roots: set[str]
    resolutions: tuple[EdgeResolution, ...]
    dag_failed_inputs: dict[str, int]
    loop_failed_entries: dict[OccurrenceKey, frozenset[str]]
    boundaries: tuple[LoopBoundaryResolution, ...]
    activated_scopes: set[ExecutionScope]
    failed_scopes: set[ExecutionScope]
    failed_scope_choices: dict[ExecutionScope, FailedScopeChoices] | None
    outputs: dict[OccurrenceKey, Any]
    exit_outputs: dict[str, Any]
    errors: list[ErrorInfo]
    sequences: tuple[int, int]
    event_progress: EventProgress | None


_RECORDS = (
    Checkpoint,
    _NodeState,
    Occurrence,
    Unit,
    WaitingSegment,
    LoopIteration,
    Activation,
    EdgeResolution,
    LoopBoundaryResolution,
    FailedScopeChoices,
    ErrorInfo,
    EventProgress,
    _NodeTiming,
)


def capture(
    state: RuntimeState,
    ir: WorkflowIR,
    invocation_id: str,
    loop_time: float,
    codec: Codec | None,
) -> str:
    wall = time_ns()
    events = state.events
    user_events = state.user_events
    observation = state.observation
    value = Checkpoint(
        invocation_id,
        ir.workflow_id,
        ir.version,
        state.entry,
        observation.status,
        wall,
        state.input,
        dict(state.context),
        tuple(state.occurrences.values()),
        tuple(state.ready),
        {
            key: _NodeState(
                item.inputs,
                item.remaining,
                item.outputs,
                item.next_index,
                tuple(item.pending or ()),
            )
            for key, item in state.executions.items()
        },
        tuple(state.runnable),
        {
            key: (waiting, observation.suspensions[key].request)
            for key, waiting in state.suspensions.items()
        },
        tuple(
            (seconds_ns(deadline - loop_time), order, key, unit)
            for deadline, order, key, unit in sorted(state.retries)
        ),
        state.completed_root_nodes,
        state.failed_loop_roots,
        tuple(state.resolutions.values()),
        state.dag_failed_inputs,
        state.loop_failed_entries,
        tuple(state.boundaries.values()),
        state.activated_scopes,
        state.failed_scopes,
        state.failed_scope_choices,
        state.outputs,
        observation.outputs,
        observation.errors,
        (
            state.event_sequences[0] if events is None else events.sequence,
            state.event_sequences[1] if user_events is None else user_events.sequence,
        ),
        _capture_timing(state, loop_time, wall),
    )
    return (codec or _DEFAULT_CODEC)._dumps("checkpoint", value, _RECORDS)


def read(data: str, codec: Codec | None) -> Checkpoint:
    value = (codec or _DEFAULT_CODEC)._loads("checkpoint", data, _RECORDS)
    _require(type(value) is Checkpoint, "invalid record")
    for identity in (
        value.invocation_id,
        value.workflow_id,
        value.workflow_version,
        value.entry,
    ):
        _require(type(identity) is str and bool(identity.strip()), "invalid identity")
    _require(value.status in ("created", "paused", "suspended"), "invalid lifecycle")
    _require(type(value.at_wall_ns) is int, "invalid wall clock")
    _require(
        type(value.sequences) is tuple
        and len(value.sequences) == 2
        and all(type(seq) is int and seq >= 0 for seq in value.sequences),
        "invalid Event sequences",
    )
    return value


def restore(value: Checkpoint, ir: WorkflowIR, sink: EventSink | None) -> RuntimeState:
    _require(
        (value.workflow_id, value.workflow_version) == (ir.workflow_id, ir.version),
        "Workflow ID or Version mismatch",
    )
    _require(value.entry in ir.entry_node_ids, "unknown Workflow entry")
    wall = time_ns()
    elapsed = max(0, wall - value.at_wall_ns)
    try:
        state = _rebuild(value, ir, elapsed)
        _restore_events(state, value.invocation_id, sink, wall)
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, SerializationError):
            raise
        raise SerializationError(f"Invalid Checkpoint state: {exc}") from exc
    return state


def _rebuild(value: Checkpoint, ir: WorkflowIR, elapsed: int) -> RuntimeState:
    _require(
        type(value.context) is dict and all(type(key) is str for key in value.context),
        "invalid Context",
    )
    state = RuntimeState(ir, value.entry, value.input_value, value.context)
    state.event_sequences = value.sequences
    _require(
        value.event_progress is None or type(value.event_progress) is EventProgress,
        "invalid Event timing",
    )
    state.parked_events = value.event_progress
    observation = state.observation
    observation.status = value.status
    _require(
        type(value.exit_outputs) is dict
        and value.exit_outputs.keys() <= state.exit_ids,
        "invalid exit outputs",
    )
    _require(
        type(value.errors) is list
        and all(type(error) is ErrorInfo for error in value.errors),
        "invalid error details",
    )
    observation.outputs = value.exit_outputs
    observation.errors = value.errors

    for item in value.occurrences:
        _require(
            type(item) is Occurrence
            and item.status in ("ready", "running", "completed", "failed", "skipped"),
            "invalid Occurrence",
        )
        _check_occurrence(ir, item.id)
        _require(item.id not in state.occurrences, "duplicate Occurrence")
        state.occurrences[item.id] = item
        for activation in item.activations:
            _retain(ir, state, activation)
        for length in range(1, len(item.scope) + 1):
            scope = item.scope[:length]
            if not value.errors or ir.failure_policy == "continue_running_branch":
                state.by_scope[scope].add(item.id)
            if item.status in ("ready", "running"):
                state.active_by_scope[scope] += 1
    _require(
        set(value.ready)
        == {key for key, item in state.occurrences.items() if item.status == "ready"}
        and len(set(value.ready)) == len(value.ready),
        "invalid ready queue",
    )
    state.ready.extend(value.ready)
    _require(
        value.executions.keys()
        == {key for key, item in state.occurrences.items() if item.status == "running"},
        "invalid active Node set",
    )
    for key, item in value.executions.items():
        node = ir.node(key[0])
        _require(
            type(item) is _NodeState
            and type(item.remaining) is int
            and item.remaining > 0
            and type(item.next_index) is int
            and item.next_index >= 0
            and type(item.pending) is tuple,
            "invalid Node progress",
        )
        if node.definition.map is None:
            _require(
                item.remaining == 1 and item.outputs is None and item.next_index == 1,
                "invalid single Unit progress",
            )
        else:
            _require(
                isinstance(item.inputs, list)
                and type(item.outputs) is list
                and len(item.inputs) == len(item.outputs)
                and item.remaining <= len(item.inputs)
                and item.next_index <= len(item.inputs),
                "invalid Map progress",
            )
        state.executions[key] = NodeExecution(
            item.inputs,
            item.remaining,
            item.outputs,
            item.next_index,
            pending=deque(item.pending) if item.pending else None,
        )
    _require(
        set(value.runnable) <= state.executions.keys()
        and len(set(value.runnable)) == len(value.runnable),
        "invalid runnable queue",
    )
    state.runnable = OrderedDict.fromkeys(value.runnable)

    occupied = {key: set() for key in state.executions}
    for key, execution in state.executions.items():
        for unit in execution.pending or ():
            _register_unit(ir, key, execution, unit, occupied[key])
    for sid, (waiting, request) in value.waiting.items():
        _require(
            type(sid) is str and bool(sid) and type(waiting) is WaitingSegment,
            "invalid Suspension",
        )
        key, unit = waiting.occurrence, waiting.unit
        node = ir.node(key[0])
        execution = state.executions[key]
        _register_unit(ir, key, execution, unit, occupied[key])
        _require(
            unit.continuation is None
            and unit.segment >= 2
            and waiting.continuation in node.continuations
            and (
                waiting.handler_name is None
                if unit.segment == 2
                else waiting.handler_name in node.continuations
            ),
            "invalid Suspension target",
        )
        if execution.suspensions is None:
            execution.suspensions = set()
        execution.suspensions.add(sid)
        state.suspensions[sid] = waiting
        observation.suspensions[sid] = SuspensionInfo(sid, request)

    now = monotonic()
    retry_orders = set()
    for remaining, order, key, unit in value.retries:
        _require(
            type(remaining) is int
            and type(order) is int
            and order > 0
            and order not in retry_orders,
            "invalid Retry order or time",
        )
        retry_orders.add(order)
        execution = state.executions[key]
        _register_unit(ir, key, execution, unit, occupied[key])
        _require(
            unit.attempt > 1 and unit.segment == 1 and unit.continuation is None,
            "invalid Retry Unit",
        )
        execution.delayed += 1
        # Keep the original order among deadlines that both expired while parked.
        state.retries.append(
            (now + (remaining - elapsed) / _NS_PER_SECOND, order, key, unit)
        )
    heapify(state.retries)
    state.retry_order = max(retry_orders, default=0)
    state.retry_clock = bool(state.retries)

    for key, execution in state.executions.items():
        unclaimed = 1 if execution.outputs is None else len(execution.outputs)
        unclaimed -= execution.next_index
        _require(
            execution.remaining == unclaimed + len(occupied[key]),
            "incomplete Unit progress",
        )
        # A running slot can claim staged work before the scheduler consumes
        # the corresponding hint. The hint may still be present at Pause.
        if unclaimed or execution.pending:
            _require(key in state.runnable, "missing runnable Unit progress")
    _restore_schedule(state, ir, value)

    if value.status == "created":
        _require(
            not (
                state.occurrences
                or state.outputs
                or observation.outputs
                or observation.errors
                or state.resolutions
                or state.boundaries
                or state.completed_root_nodes
                or state.failed_loop_roots
                or state.loop_failed_entries
                or state.failed_scopes
                or state.activated_scopes
            ),
            "created Invocation contains execution progress",
        )
    return state


def _restore_schedule(state: RuntimeState, ir: WorkflowIR, value: Checkpoint) -> None:
    for item in value.resolutions:
        _require(
            type(item) is EdgeResolution and item.id not in state.resolutions,
            "invalid Edge resolution",
        )
        _require(
            ir.edge(item.edge_id).target == item.target_node_id, "invalid Edge target"
        )
        _check_occurrence(ir, (item.target_node_id, item.target_scope))
        _retain(ir, state, item.activation)
        state.resolutions[item.id] = item
        if state.uses_loops:
            state.loop_inputs[item.target_node_id, item.target_scope] += 1
        else:
            state.dag_inputs[item.target_node_id] += 1
    for item in value.boundaries:
        _require(
            type(item) is LoopBoundaryResolution and item.id not in state.boundaries,
            "invalid Loop boundary",
        )
        _check_scope(ir, item.loop_scope)
        _require(
            bool(item.loop_scope)
            and item.loop_scope[-1].loop_region_id == item.loop_region_id,
            "invalid Loop boundary scope",
        )
        ir.edge(item.edge_id)
        _retain(ir, state, item.activation)
        state.boundaries[item.id] = item
    _require(
        type(value.outputs) is dict and value.outputs.keys() == state.consumers.keys(),
        "inconsistent unconsumed outputs",
    )
    state.outputs = value.outputs
    for nodes in (value.completed_root_nodes, value.failed_loop_roots):
        _require(type(nodes) is set, "invalid root Node set")
        for node_id in nodes:
            ir.node(node_id)
    for scopes in (value.activated_scopes, value.failed_scopes):
        _require(type(scopes) is set, "invalid Scope set")
        for scope in scopes:
            _check_scope(ir, scope)
    for node_id, count in value.dag_failed_inputs.items():
        ir.node(node_id)
        _require(type(count) is int and count > 0, "invalid DAG failure count")
    for key, edges in value.loop_failed_entries.items():
        _check_occurrence(ir, key)
        _require(
            bool(key[1]) and bool(ir.header_loops(key[0])) and type(edges) is frozenset,
            "invalid Loop failed inputs",
        )
        for edge_id in edges:
            ir.edge(edge_id)
    if value.failed_scope_choices is not None:
        for scope, choices in value.failed_scope_choices.items():
            _check_scope(ir, scope)
            _require(
                type(choices) is FailedScopeChoices
                and type(choices.edge_ids) is frozenset
                and type(choices.condition_failed) is bool,
                "invalid failed Scope choice",
            )
            for edge_id in choices.edge_ids:
                ir.edge(edge_id)
    state.completed_root_nodes = value.completed_root_nodes
    state.failed_loop_roots = value.failed_loop_roots
    state.dag_failed_inputs = value.dag_failed_inputs
    state.loop_failed_entries = value.loop_failed_entries
    state.activated_scopes = value.activated_scopes
    state.failed_scopes = value.failed_scopes
    state.failed_scope_choices = value.failed_scope_choices


def _retain(ir: WorkflowIR, state: RuntimeState, activation: Activation | None) -> None:
    if activation is not None:
        _require(type(activation) is Activation, "invalid Activation")
        _check_occurrence(ir, activation.source_occurrence_id)
        _require(
            ir.edge(activation.edge_id).source == activation.source_occurrence_id[0],
            "invalid Activation source",
        )
        state._retain(activation)


def _check_scope(ir: WorkflowIR, scope: ExecutionScope) -> None:
    _require(type(scope) is tuple, "invalid execution Scope")
    parent = None
    for frame in scope:
        _require(
            type(frame) is LoopIteration
            and type(frame.iteration) is int
            and frame.iteration >= 0,
            "invalid Loop iteration",
        )
        loop = ir.loop(frame.loop_region_id)
        _require(loop.parent_loop_region_id == parent, "invalid Scope ancestry")
        parent = loop.id


def _check_occurrence(ir: WorkflowIR, key: OccurrenceKey) -> None:
    _require(type(key) is tuple and len(key) == 2, "invalid Occurrence ID")
    ir.node(key[0])
    _check_scope(ir, key[1])


def _register_unit(
    ir: WorkflowIR,
    key: OccurrenceKey,
    execution: NodeExecution,
    unit: Unit,
    occupied: set[int],
) -> None:
    _require(
        type(unit) is Unit
        and type(unit.index) is int
        and type(unit.attempt) is int
        and type(unit.segment) is int
        and unit.attempt > 0
        and unit.segment > 0
        and 0 <= unit.index < execution.next_index
        and unit.index not in occupied,
        "invalid or duplicate Unit",
    )
    _require(
        unit.budget is None or (type(unit.budget) in (int, float) and unit.budget >= 0),
        "invalid Timeout budget",
    )
    if unit.continuation is not None:
        _require(
            unit.segment >= 2
            and type(unit.continuation) is tuple
            and len(unit.continuation) == 3
            and unit.continuation[0] in ir.node(key[0]).continuations,
            "invalid pending Continuation",
        )
    occupied.add(unit.index)


def _capture_timing(
    state: RuntimeState, loop_time: float, wall: int
) -> EventProgress | None:
    events = state.events
    if events is None and state.parked_events is None:
        return None
    now = monotonic_ns()
    queued = _queued_units(state)
    parked = state.parked_events
    if parked is not None:
        parked = _advance_timing(
            state, parked, now - state.parked_events_at_ns, wall, queued
        )
    if events is None:
        return parked
    nodes = {}
    for key, trace in events.nodes.items():
        saved = None if parked is None else parked.nodes.get(key)
        unit_queue = {} if saved is None else saved.unit_queue
        unit_queue.update(
            (
                index,
                (
                    *queued[key, index],
                    now - ready
                    if type(ready) is int
                    else seconds_ns(loop_time - ready),
                ),
            )
            for index, ready in (trace.progress or {}).items()
            if (key, index) in queued
        )
        execution = state.executions[key]
        units_queue_age_ns = None
        if execution.outputs is not None and execution.next_index < len(
            execution.outputs
        ):
            if trace.units_ready_ns is not None:
                units_queue_age_ns = now - trace.units_ready_ns
            elif saved is not None:
                units_queue_age_ns = saved.units_queue_age_ns
        nodes[key] = _NodeTiming(
            None if trace.started_ns is None else now - trace.started_ns,
            trace.overhead_ns,
            units_queue_age_ns,
            unit_queue,
        )
    ready = {} if parked is None else parked.ready
    ready.update((key, now - start) for key, start in (events.ready or {}).items())
    return EventProgress(
        wall,
        None if events.created_ns is None else now - events.created_ns,
        events.overhead_ns,
        nodes,
        ready,
    )


def _advance_timing(
    state: RuntimeState,
    progress: EventProgress,
    elapsed: int,
    wall: int,
    queued: dict[tuple[OccurrenceKey, int], tuple[int, int]],
) -> EventProgress:
    return EventProgress(
        wall,
        _age(progress.elapsed_ns, elapsed),
        progress.overhead_ns,
        {
            key: _NodeTiming(
                _age(trace.elapsed_ns, elapsed),
                trace.overhead_ns,
                _age(trace.units_queue_age_ns, elapsed),
                {
                    index: (attempt, segment, age + elapsed)
                    for index, (attempt, segment, age) in trace.unit_queue.items()
                    if queued.get((key, index)) == (attempt, segment)
                },
            )
            for key, trace in progress.nodes.items()
            if key in state.executions
        },
        {
            key: age + elapsed
            for key, age in progress.ready.items()
            if key in state.occurrences and state.occurrences[key].status == "ready"
        },
    )


def _queued_units(
    state: RuntimeState,
) -> dict[tuple[OccurrenceKey, int], tuple[int, int]]:
    queued = {
        (key, unit.index): (unit.attempt, unit.segment)
        for key, execution in state.executions.items()
        for unit in execution.pending or ()
    }
    queued.update(
        ((key, unit.index), (unit.attempt, unit.segment))
        for _, _, key, unit in state.retries
    )
    return queued


def _age(age: int | None, elapsed: int) -> int | None:
    return None if age is None else age + elapsed


def _restore_events(
    state: RuntimeState,
    invocation_id: str,
    sink: EventSink | None,
    wall: int,
) -> None:
    runtime_level, user_enabled = (
        (None, False) if sink is None else _sink_configuration(sink)
    )
    if user_enabled:
        state.user_events = UserEventRecorder(invocation_id, sink)
        state.user_events.sequence = state.event_sequences[1]
    parked = state.parked_events
    _validate_timing(state, parked)
    if parked is not None:
        state.parked_events_at_ns = monotonic_ns()
        parked = _advance_timing(
            state, parked, max(0, wall - parked.at_wall_ns), wall, _queued_units(state)
        )
        state.parked_events = parked
    if runtime_level is None:
        return
    events = EventRecorder(invocation_id, sink, runtime_level)
    state.events = events
    events.sequence = state.event_sequences[0]
    now = monotonic_ns() if parked is None else state.parked_events_at_ns
    events.created_ns = _anchor(now, None if parked is None else parked.elapsed_ns)
    if parked is not None:
        events.overhead_ns = parked.overhead_ns
        # Queue timing remains valid across a Basic period for work that
        # keeps the same eligibility point. Basic doesn't collect new timing.
        if events.ready is not None:
            events.ready.update((key, now - age) for key, age in parked.ready.items())
    for key in state.executions:
        saved = None if parked is None else parked.nodes.get(key)
        trace = events.nodes[key] = NodeTrace(events, key, None)
        if saved is not None:
            trace.started_ns = _anchor(now, saved.elapsed_ns)
            trace.overhead_ns = saved.overhead_ns
            if events.standard:
                trace.units_ready_ns = _anchor(now, saved.units_queue_age_ns)
                trace.progress = {
                    index: now - age for index, (_, _, age) in saved.unit_queue.items()
                } or None
    if events.standard:
        state.parked_events = None
        if state.retries:
            retry_now = monotonic()
            retry_now_ns = monotonic_ns()
            for deadline, _, key, unit in state.retries:
                trace = events.nodes[key]
                if trace.progress is None or unit.index not in trace.progress:
                    trace.save_progress(
                        unit.index, retry_now_ns + seconds_ns(deadline - retry_now)
                    )


def _anchor(now: int, age: int | None) -> int | None:
    return None if age is None else now - age


def _validate_timing(state: RuntimeState, progress: EventProgress | None) -> None:
    if progress is None:
        return
    _require(
        type(progress.at_wall_ns) is int
        and type(progress.overhead_ns) is int
        and progress.overhead_ns >= 0
        and (
            progress.elapsed_ns is None
            or type(progress.elapsed_ns) is int
            and progress.elapsed_ns >= 0
        ),
        "invalid Event clocks",
    )
    queued = _queued_units(state)
    for key, trace in progress.nodes.items():
        _require(
            key in state.executions and type(trace) is _NodeTiming, "invalid Node trace"
        )
        _require(
            type(trace.overhead_ns) is int
            and trace.overhead_ns >= 0
            and all(
                age is None or type(age) is int and age >= 0
                for age in (trace.elapsed_ns, trace.units_queue_age_ns)
            ),
            "invalid Node clock",
        )
        for index, (attempt, segment, age) in trace.unit_queue.items():
            _require(
                queued.get((key, index)) == (attempt, segment) and type(age) is int,
                "invalid Unit queue clock",
            )
    for key, age in progress.ready.items():
        _require(
            key in state.occurrences
            and state.occurrences[key].status == "ready"
            and type(age) is int
            and age >= 0,
            "invalid ready clock",
        )


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise SerializationError(f"Invalid Checkpoint: {detail}.")
