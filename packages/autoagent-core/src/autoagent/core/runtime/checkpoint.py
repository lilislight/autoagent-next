"""Extract and reconstruct the logical state of a parked invocation."""

from __future__ import annotations

import math
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from heapq import heapify
from time import perf_counter_ns, time_ns
from typing import Any

from .._event_recording import (
    EventRecorder,
    NodeTrace,
    activation_fields,
    boundary_fields,
    resolution_fields,
)
from .._user_event_recording import UserEventRecorder
from ..compiler import WorkflowIR
from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import CheckpointError
from ..events import (
    RuntimeEventHandler,
    RuntimeEventLevel,
    _check_event_handler,
    _runtime_level,
)
from ..scheduler.models import (
    Activation,
    EdgeResolution,
    ExecutionScope,
    FailedScopeChoices,
    LoopBoundaryResolution,
    LoopIteration,
    OccurrenceKey,
)
from ..user_events import UserEventHandler
from .result import ErrorInfo, SuspensionInfo
from .state import (
    NodeExecution,
    Occurrence,
    RuntimeState,
    Unit,
    WaitingSegment,
    retains_suspended_input,
)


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


def capture(
    state: RuntimeState,
    ir: WorkflowIR,
    invocation_id: str,
) -> dict[str, Any]:
    wall = time_ns()
    events = state.events
    timed = events is not None or state.parked_events is not None
    now = perf_counter_ns() if timed or state.retries else 0
    user_events = state.user_events
    observation = state.observation
    retrying: defaultdict[OccurrenceKey, set[int]] = defaultdict(set)
    for _, _, key, unit in state.retries:
        retrying[key].add(unit.index)
    value = {
        "version": 1,
        "invocation_id": invocation_id,
        "workflow_id": ir.workflow_id,
        "workflow_version": ir.version,
        "entry": state.entry,
        "status": observation.status,
        "at_wall_ns": wall,
        "context": dict(state.context),
        "occurrences": {
            key: {
                "status": item.status,
                "activations": tuple(
                    activation_fields(edge) for edge in item.activations
                ),
            }
            for key, item in state.occurrences.items()
        },
        "ready": tuple(state.ready),
        "executions": {
            key: _capture_node(state, key, item, ir, retrying.get(key, ()))
            for key, item in state.executions.items()
        },
        "runnable": tuple(state.runnable),
        "waiting": {
            key: {
                "occurrence": waiting.occurrence,
                "unit": _capture_unit(waiting.unit),
                "continuation": waiting.continuation,
                "output": waiting.output,
                "handler_name": waiting.handler_name,
                "request": observation.suspensions[key].request,
            }
            for key, waiting in state.suspensions.items()
        },
        "retries": tuple(
            (deadline - now, order, key, _capture_unit(unit))
            for deadline, order, key, unit in sorted(state.retries)
        ),
        "completed_root_nodes": state.completed_root_nodes,
        "failed_loop_roots": state.failed_loop_roots,
        "resolutions": tuple(
            resolution_fields(item) for item in state.resolutions.values()
        ),
        "dag_failed_inputs": state.dag_failed_inputs,
        "loop_failed_entries": state.loop_failed_entries,
        "boundaries": tuple(
            boundary_fields(item) for item in state.boundaries.values()
        ),
        "activated_scopes": state.activated_scopes,
        "failed_scopes": state.failed_scopes,
        "failed_scope_choices": None
        if state.failed_scope_choices is None
        else {
            scope: {
                "edge_ids": choice.edge_ids,
                "condition_failed": choice.condition_failed,
            }
            for scope, choice in state.failed_scope_choices.items()
        },
        "outputs": state.outputs,
        "exit_outputs": observation.outputs,
        "errors": observation.errors,
        "sequences": (
            state.event_sequences[0] if events is None else events.sequence,
            state.event_sequences[1] if user_events is None else user_events.sequence,
        ),
        "event_progress": _timing_fields(_capture_timing(state, now, wall))
        if timed
        else None,
    }
    if state.input is not UNSET:
        value["input"] = state.input
    return value


def _capture_unit(unit: Unit) -> dict[str, Any]:
    return {
        "index": unit.index,
        "attempt": unit.attempt,
        "continuation": unit.continuation,
        "budget": unit.budget,
        "segment": unit.segment,
    }


def _capture_node(
    state: RuntimeState,
    key: OccurrenceKey,
    item: NodeExecution,
    ir: WorkflowIR,
    retrying: set[int] | tuple[()],
) -> dict[str, Any]:
    value = {
        "remaining": item.remaining,
        "next_index": item.next_index,
        "pending": tuple(_capture_unit(unit) for unit in item.pending or ()),
    }
    if item.outputs is not None:
        value["size"] = len(item.outputs)
        unfinished = set(retrying)
        unfinished.update(unit.index for unit in item.pending or ())
        unfinished.update(
            state.suspensions[sid].unit.index for sid in item.suspensions or ()
        )
        value["output_slots"] = {
            index: item.outputs[index]
            for index in range(item.next_index)
            if index not in unfinished
        }
    if item.outputs is not None and ir.node(key[0]).definition.map.aggregate is None:
        # Without aggregation this is an internal list which can have released slots.
        value["input_slots"] = {
            index: value
            for index, value in enumerate(item.inputs)
            if value is not UNSET
        }
    elif item.inputs is not UNSET:
        value["input"] = item.inputs
    return value


def _timing_fields(progress: EventProgress | None) -> dict[str, Any] | None:
    if progress is None:
        return None
    return {
        "at_wall_ns": progress.at_wall_ns,
        "elapsed_ns": progress.elapsed_ns,
        "overhead_ns": progress.overhead_ns,
        "nodes": {
            key: {
                "elapsed_ns": item.elapsed_ns,
                "overhead_ns": item.overhead_ns,
                "units_queue_age_ns": item.units_queue_age_ns,
                "unit_queue": item.unit_queue,
            }
            for key, item in progress.nodes.items()
        },
        "ready": progress.ready,
    }


def read(value: dict[str, Any]) -> dict[str, Any]:
    _require(type(value) is dict, "expected a native dictionary")
    version = value.get("version")
    _require(type(version) is int and version == 1, "unsupported structure version")
    for name in ("invocation_id", "workflow_id", "workflow_version", "entry"):
        identity = value.get(name)
        _require(
            isinstance(identity, str) and bool(str.strip(identity)), "invalid identity"
        )
    _require(
        value.get("status") in ("created", "paused", "suspended"), "invalid lifecycle"
    )
    _require(type(value.get("at_wall_ns")) is int, "invalid wall clock")
    sequences = value.get("sequences")
    _require(
        type(sequences) is tuple
        and len(sequences) == 2
        and all(type(seq) is int and seq >= 0 for seq in sequences),
        "invalid Event sequences",
    )
    for name in (
        "context",
        "occurrences",
        "executions",
        "waiting",
        "dag_failed_inputs",
        "loop_failed_entries",
        "outputs",
        "exit_outputs",
    ):
        _require(type(value.get(name)) is dict, f"invalid {name}")
    for name in ("ready", "runnable", "retries", "resolutions", "boundaries"):
        _require(type(value.get(name)) is tuple, f"invalid {name}")
    return value


def restore(
    value: dict[str, Any],
    ir: WorkflowIR,
    runtime_handler: RuntimeEventHandler | None,
    user_handler: UserEventHandler | None,
    level: RuntimeEventLevel,
) -> RuntimeState:
    if user_handler is not None:
        _check_event_handler(user_handler, "user_event_handler")
    if runtime_handler is not None:
        _check_event_handler(runtime_handler, "runtime_event_handler")
        level = _runtime_level(level)
    _require(
        (value["workflow_id"], value["workflow_version"])
        == (ir.workflow_id, ir.version),
        "Workflow ID or Version mismatch",
    )
    _require(value["entry"] in ir.entry_node_ids, "unknown Workflow entry")
    wall = time_ns()
    elapsed = max(0, wall - value["at_wall_ns"])
    try:
        now = (
            perf_counter_ns()
            if value["retries"]
            or value["event_progress"] is not None
            or runtime_handler is not None
            else 0
        )
        state = _rebuild(value, ir, now, elapsed)
        _restore_events(
            state,
            value["invocation_id"],
            runtime_handler,
            user_handler,
            level,
            wall,
            now,
        )
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, CheckpointError):
            raise
        raise CheckpointError(f"Invalid Checkpoint state: {exc}") from exc
    return state


def _restore_activation(value: dict[str, Any] | None) -> Activation | None:
    if value is None:
        return None
    _require(type(value) is dict, "invalid Activation")
    return Activation(value["edge_id"], value["source_occurrence_id"])


def _restore_unit(value: dict[str, Any]) -> Unit:
    _require(type(value) is dict, "invalid Unit")
    return Unit(
        value["index"],
        value["attempt"],
        value["continuation"],
        value["budget"],
        value["segment"],
    )


def _restore_timing(value: dict[str, Any] | None) -> EventProgress | None:
    if value is None:
        return None
    _require(
        type(value) is dict
        and type(value["nodes"]) is dict
        and type(value["ready"]) is dict,
        "invalid Event timing",
    )
    nodes = {}
    for key, timing in value["nodes"].items():
        _require(
            type(timing) is dict and type(timing["unit_queue"]) is dict,
            "invalid Node trace",
        )
        nodes[key] = _NodeTiming(
            timing["elapsed_ns"],
            timing["overhead_ns"],
            timing["units_queue_age_ns"],
            timing["unit_queue"],
        )
    return EventProgress(
        value["at_wall_ns"],
        value["elapsed_ns"],
        value["overhead_ns"],
        nodes,
        value["ready"],
    )


def _restore_slots(size: int, slots: dict[int, Any], *, missing: Any) -> list[Any]:
    _require(
        type(size) is int and size >= 0 and type(slots) is dict, "invalid Map slots"
    )
    values = [missing] * size
    for index, value in slots.items():
        _require(type(index) is int and 0 <= index < size, "invalid Map slot index")
        values[index] = value
    return values


def _rebuild(
    value: dict[str, Any], ir: WorkflowIR, now: int, elapsed: int
) -> RuntimeState:
    _require(
        type(value["context"]) is dict
        and all(type(key) is str for key in value["context"]),
        "invalid Context",
    )
    state = RuntimeState(
        ir, value["entry"], value.get("input", UNSET), value["context"].copy()
    )
    state.event_sequences = value["sequences"]
    state.parked_events = _restore_timing(value["event_progress"])
    observation = state.observation
    observation.status = value["status"]
    _require(
        type(value["exit_outputs"]) is dict
        and value["exit_outputs"].keys() <= state.exit_ids,
        "invalid exit outputs",
    )
    _require(
        type(value["errors"]) is list
        and all(type(error) is ErrorInfo for error in value["errors"]),
        "invalid error details",
    )
    observation.outputs = value["exit_outputs"].copy()
    observation.errors = value["errors"].copy()

    for key, saved in value["occurrences"].items():
        _check_occurrence(ir, key)
        _require(
            type(saved) is dict
            and saved["status"]
            in ("ready", "running", "completed", "failed", "skipped")
            and type(saved["activations"]) is tuple,
            "invalid Occurrence",
        )
        activations = tuple(_restore_activation(edge) for edge in saved["activations"])
        _require(
            all(edge is not None for edge in activations),
            "invalid Occurrence Activation",
        )
        item = state.occurrences[key] = Occurrence(*key, saved["status"], activations)
        for activation in item.activations:
            _retain(ir, state, activation)
        for length in range(1, len(item.scope) + 1):
            scope = item.scope[:length]
            if not value["errors"] or ir.failure_policy == "continue_running_branch":
                state.by_scope[scope].add(item.id)
            if item.status in ("ready", "running"):
                state.active_by_scope[scope] += 1
    ready = set(value["ready"])
    _require(
        ready
        == {key for key, item in state.occurrences.items() if item.status == "ready"}
        and len(ready) == len(value["ready"]),
        "invalid ready queue",
    )
    if (value["status"] == "created" or (state.entry, ()) in ready) and ir.node(
        state.entry
    ).accepts_input:
        _require(
            "input" in value, f"missing Invocation input for entry {state.entry!r}"
        )
    state.ready.extend(value["ready"])
    saved_executions = value["executions"]
    _require(
        saved_executions.keys()
        == {key for key, item in state.occurrences.items() if item.status == "running"},
        "invalid active Node set",
    )
    for key, item in saved_executions.items():
        node = ir.node(key[0])
        _require(type(item) is dict, "invalid Node progress")
        remaining, next_index, pending = (
            item["remaining"],
            item["next_index"],
            item["pending"],
        )
        _require(
            type(remaining) is int
            and remaining > 0
            and type(next_index) is int
            and next_index >= 0
            and type(pending) is tuple,
            "invalid Node progress",
        )
        inputs = item.get("input", UNSET)
        outputs = None
        if node.definition.map is None:
            _require(
                remaining == 1 and next_index in (0, 1) and "size" not in item,
                "invalid single Unit progress",
            )
            if next_index == 0 and node.accepts_input:
                _require("input" in item, f"missing Node input for {node.id!r}")
        else:
            size = item["size"]
            _require(
                type(size) is int and 0 < remaining <= size and next_index <= size,
                "invalid Map progress",
            )
            outputs = _restore_slots(size, item["output_slots"], missing=None)
            _require(
                len(item["output_slots"]) + remaining == size
                and all(index < next_index for index in item["output_slots"]),
                "invalid completed Map slots",
            )
            if node.definition.map.aggregate is None:
                slots = item["input_slots"]
                inputs = _restore_slots(size, slots, missing=UNSET)
                missing = next(
                    (index for index in range(next_index, size) if index not in slots),
                    None,
                )
                _require(
                    missing is None,
                    f"missing Map input slot {missing} for Node {node.id!r}",
                )
            else:
                _require(
                    isinstance(inputs, list) and len(inputs) == size,
                    "invalid mapped input",
                )
        state.executions[key] = NodeExecution(
            inputs,
            remaining,
            outputs,
            next_index,
            pending=deque(_restore_unit(unit) for unit in pending) if pending else None,
        )
    _require(
        set(value["runnable"]) <= state.executions.keys()
        and len(set(value["runnable"])) == len(value["runnable"]),
        "invalid runnable queue",
    )
    state.runnable = OrderedDict.fromkeys(value["runnable"])

    occupied = {key: set() for key in state.executions}
    for key, execution in state.executions.items():
        for unit in execution.pending or ():
            _register_unit(
                ir.node(key[0]),
                execution,
                saved_executions[key],
                unit,
                occupied[key],
            )
    for sid, saved in value["waiting"].items():
        _require(type(saved) is dict, "invalid Suspension")
        waiting = WaitingSegment(
            saved["occurrence"],
            _restore_unit(saved["unit"]),
            saved["continuation"],
            saved["output"],
            saved["handler_name"],
        )
        _require(
            type(sid) is str and bool(sid),
            "invalid Suspension",
        )
        key, unit = waiting.occurrence, waiting.unit
        node = ir.node(key[0])
        execution = state.executions[key]
        _register_unit(
            node, execution, saved_executions[key], unit, occupied[key], waiting=True
        )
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
        observation.suspensions[sid] = SuspensionInfo(sid, saved["request"])

    retry_orders = set()
    for remaining, order, key, saved in value["retries"]:
        unit = _restore_unit(saved)
        _require(
            type(remaining) is int
            and type(order) is int
            and order > 0
            and order not in retry_orders,
            "invalid Retry order or time",
        )
        retry_orders.add(order)
        execution = state.executions[key]
        _register_unit(
            ir.node(key[0]), execution, saved_executions[key], unit, occupied[key]
        )
        _require(
            unit.attempt > 1 and unit.segment == 1 and unit.continuation is None,
            "invalid Retry Unit",
        )
        execution.delayed += 1
        # Keep the original order among deadlines that both expired while parked.
        state.retries.append((now + remaining - elapsed, order, key, unit))
    heapify(state.retries)
    state.retry_order = max(retry_orders, default=0)

    for key, execution in state.executions.items():
        unclaimed = 1 if execution.outputs is None else len(execution.outputs)
        unclaimed -= execution.next_index
        _require(
            execution.remaining == unclaimed + len(occupied[key]),
            "incomplete Unit progress",
        )
        if execution.outputs is not None:
            _require(
                occupied[key].isdisjoint(saved_executions[key]["output_slots"]),
                "completed Map slot has a pending Unit",
            )
        # A running slot can claim staged work before the scheduler consumes
        # the corresponding hint. The hint may still be present at Pause.
        if unclaimed or execution.pending:
            _require(key in state.runnable, "missing runnable Unit progress")
    _restore_schedule(state, ir, value)

    if value["status"] == "created":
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


def _restore_schedule(
    state: RuntimeState, ir: WorkflowIR, value: dict[str, Any]
) -> None:
    for saved in value["resolutions"]:
        _require(
            type(saved) is dict and type(saved["failed"]) is bool,
            "invalid Edge resolution",
        )
        item = EdgeResolution(
            saved["edge_id"],
            saved["target_node_id"],
            saved["target_scope"],
            _restore_activation(saved["activation"]),
            saved["failed"],
        )
        _require(item.id not in state.resolutions, "duplicate Edge resolution")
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
    for saved in value["boundaries"]:
        _require(type(saved) is dict, "invalid Loop boundary")
        item = LoopBoundaryResolution(
            saved["loop_region_id"],
            saved["loop_scope"],
            saved["edge_id"],
            _restore_activation(saved["activation"]),
        )
        _require(item.id not in state.boundaries, "duplicate Loop boundary")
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
        type(value["outputs"]) is dict
        and value["outputs"].keys() == state.consumers.keys(),
        "inconsistent unconsumed outputs",
    )
    state.outputs = value["outputs"].copy()
    for nodes in (value["completed_root_nodes"], value["failed_loop_roots"]):
        _require(type(nodes) is set, "invalid root Node set")
        for node_id in nodes:
            ir.node(node_id)
    for scopes in (value["activated_scopes"], value["failed_scopes"]):
        _require(type(scopes) is set, "invalid Scope set")
        for scope in scopes:
            _check_scope(ir, scope)
    for node_id, count in value["dag_failed_inputs"].items():
        ir.node(node_id)
        _require(type(count) is int and count > 0, "invalid DAG failure count")
    for key, edges in value["loop_failed_entries"].items():
        _check_occurrence(ir, key)
        _require(
            bool(key[1]) and bool(ir.header_loops(key[0])) and type(edges) is frozenset,
            "invalid Loop failed inputs",
        )
        for edge_id in edges:
            ir.edge(edge_id)
    choices = value["failed_scope_choices"]
    if choices is not None:
        _require(type(choices) is dict, "invalid failed Scope choices")
        state.failed_scope_choices = {}
        for scope, saved in choices.items():
            _check_scope(ir, scope)
            _require(
                type(saved) is dict
                and type(saved["edge_ids"]) is frozenset
                and type(saved["condition_failed"]) is bool,
                "invalid failed Scope choice",
            )
            for edge_id in saved["edge_ids"]:
                ir.edge(edge_id)
            state.failed_scope_choices[scope] = FailedScopeChoices(
                saved["edge_ids"], saved["condition_failed"]
            )
    state.completed_root_nodes = value["completed_root_nodes"].copy()
    state.failed_loop_roots = value["failed_loop_roots"].copy()
    state.dag_failed_inputs = value["dag_failed_inputs"].copy()
    state.loop_failed_entries = value["loop_failed_entries"].copy()
    state.activated_scopes = value["activated_scopes"].copy()
    state.failed_scopes = value["failed_scopes"].copy()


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
    node: NodeIR,
    execution: NodeExecution,
    saved: dict[str, Any],
    unit: Unit,
    occupied: set[int],
    *,
    waiting: bool = False,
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
        unit.budget is None
        or (
            type(unit.budget) in (int, float)
            and math.isfinite(unit.budget)
            and unit.budget >= 0
        ),
        "invalid Timeout budget",
    )
    if unit.continuation is not None:
        _require(
            unit.segment >= 2
            and type(unit.continuation) is tuple
            and len(unit.continuation) == 3
            and unit.continuation[0] in node.continuations,
            "invalid pending Continuation",
        )
    pending_entry = not waiting and unit.continuation is None
    if node.accepts_input and (
        pending_entry or retains_suspended_input(node, unit.attempt)
    ):
        options = node.definition.map
        if options is None:
            _require("input" in saved, f"missing Node input for {node.id!r}")
        elif options.aggregate is None:
            _require(
                unit.index in saved["input_slots"],
                f"missing Map input slot {unit.index} for Node {node.id!r}",
            )
    occupied.add(unit.index)


def _capture_timing(state: RuntimeState, now: int, wall: int) -> EventProgress | None:
    events = state.events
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
                    now - ready,
                ),
            )
            for index, ready in (trace.progress or {}).items()
            if (key, index) in queued
        )
        execution = state.executions[key]
        units_queue_age_ns = None
        size = 1 if execution.outputs is None else len(execution.outputs)
        if execution.next_index < size:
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
    runtime_handler: RuntimeEventHandler | None,
    user_handler: UserEventHandler | None,
    runtime_level: RuntimeEventLevel,
    wall: int,
    now: int,
) -> None:
    if user_handler is not None:
        state.user_events = UserEventRecorder(invocation_id, user_handler)
        state.user_events.sequence = state.event_sequences[1]
    parked = state.parked_events
    _validate_timing(state, parked)
    if parked is not None:
        state.parked_events_at_ns = now
        parked = _advance_timing(
            state, parked, max(0, wall - parked.at_wall_ns), wall, _queued_units(state)
        )
        state.parked_events = parked
    if runtime_handler is None:
        return
    events = EventRecorder(invocation_id, runtime_handler, runtime_level)
    state.events = events
    events.sequence = state.event_sequences[0]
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
            for deadline, _, key, unit in state.retries:
                trace = events.nodes[key]
                if trace.progress is None or unit.index not in trace.progress:
                    trace.save_progress(unit.index, deadline)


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
        raise CheckpointError(f"Invalid Checkpoint: {detail}.")
