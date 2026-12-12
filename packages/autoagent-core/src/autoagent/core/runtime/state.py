"""Own a single invocation's live scheduler state and payload references."""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from heapq import heapify, heappop
from time import monotonic_ns
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from .._event_recording import EventRecorder
from .._user_event_recording import UserEventRecorder
from ..compiler.ir import NodeIR, WorkflowIR
from ..contract import UNSET
from ..executor.unit import ExecutionFailure
from ..scheduler.models import (
    Activation,
    BoundaryKey,
    EdgeResolution,
    ExecutionScope,
    FailedScopeChoices,
    LoopBoundaryResolution,
    OccurrenceKey,
    OccurrencePlan,
    ResolutionKey,
    SchedulerDelta,
)
from ..values import EMPTY_CONTEXT
from .result import Observation, SuspensionID

if TYPE_CHECKING:
    from .checkpoint import EventProgress

OccurrenceStatus = Literal[
    "ready", "running", "completed", "skipped", "failed", "cancelled"
]


def retains_suspended_input(node: NodeIR, attempt: int) -> bool:
    """Whether work after suspension can still consume the fixed input."""
    spec = node.definition
    return (
        (spec.retry is not None and attempt < spec.retry.max_attempts)
        or spec.stream is not None
        or (spec.map is not None and spec.map.aggregate is not None)
    )


@dataclass(slots=True)
class Occurrence:
    node_id: str
    scope: ExecutionScope
    status: OccurrenceStatus
    activations: tuple[Activation, ...] = ()

    @property
    def id(self) -> OccurrenceKey:
        return (self.node_id, self.scope)


@dataclass(slots=True)
class Unit:
    index: int
    attempt: int = 1
    continuation: tuple[str, Any, Any] | None = None
    budget: float | None = None
    segment: int = 1


@dataclass(slots=True)
class NodeExecution:
    inputs: Any
    remaining: int
    outputs: list[Any] | None = None
    next_index: int = 0
    active: int = 0
    delayed: int = 0
    pending: deque[Unit] | None = None
    suspensions: set[SuspensionID] | None = None
    failure: ExecutionFailure | None = None
    output: Any = UNSET
    abandoned: bool = False

    def enqueue(self, unit: Unit) -> None:
        if self.pending is None:
            self.pending = deque()
        self.pending.append(unit)

    def abandon(self) -> None:
        self.abandoned = True
        self.inputs = UNSET
        self.outputs = None
        self.output = UNSET
        self.pending = None
        self.suspensions = None


@dataclass(slots=True)
class WaitingSegment:
    occurrence: OccurrenceKey
    unit: Unit
    continuation: str
    output: Any
    handler_name: str | None = None


class RuntimeState:
    def __init__(
        self,
        workflow: WorkflowIR,
        entry: str,
        input_value: Any,
        context: dict[str, Any],
    ) -> None:
        self.events: EventRecorder | None = None
        self.user_events: UserEventRecorder | None = None
        self.event_sequences = (0, 0)
        self.parked_events: EventProgress | None = None
        self.parked_events_at_ns = 0
        self.retry_clock: bool = False
        self.entry = entry
        self.observation = Observation(workflow.exit_node_ids)
        self.input = input_value
        self._context_data = context
        self.context: MappingProxyType[str, Any] = MappingProxyType(context)
        self.ready: deque[OccurrenceKey] = deque()
        self.executions: dict[OccurrenceKey, NodeExecution] = {}
        self.runnable: OrderedDict[OccurrenceKey, None] = OrderedDict()
        self.suspensions: dict[SuspensionID, WaitingSegment] = {}
        self.retries: list[tuple[float, int, OccurrenceKey, Unit]] = []
        self.retry_order = 0
        self.occurrences: dict[OccurrenceKey, Occurrence] = {}
        self.completed_root_nodes: set[str] = set()
        self.failed_loop_roots: set[str] = set()
        self.resolutions: dict[ResolutionKey, EdgeResolution] = {}
        self.dag_inputs: Counter[str] = Counter()
        self.dag_failed_inputs: dict[str, int] = {}
        self.loop_inputs: Counter[OccurrenceKey] = Counter()
        # An empty set records a failed entry with no outstanding inputs.
        # Its parent Scope still owns any subsequent resolution of that entry.
        self.loop_failed_entries: dict[OccurrenceKey, frozenset[str]] = {}
        self.boundaries: dict[BoundaryKey, LoopBoundaryResolution] = {}
        self.by_scope: dict[ExecutionScope, set[OccurrenceKey]] = defaultdict(set)
        self.active_by_scope: Counter[ExecutionScope] = Counter()
        self.activated_scopes: set[ExecutionScope] = set()
        self.failed_scopes: set[ExecutionScope] = set()
        self.failed_scope_choices: dict[ExecutionScope, FailedScopeChoices] | None = (
            None
        )
        self.outputs: dict[OccurrenceKey, Any] = {}
        self.consumers: Counter[OccurrenceKey] = Counter()
        self.exit_ids = frozenset(workflow.exit_node_ids)
        self.control_edges = workflow.control_edges
        self.uses_loops = bool(workflow.loop_regions)

    def apply_context_patch(
        self, sets: dict[str, Any], deletes: tuple[str, ...]
    ) -> list[str]:
        deleted: list[str] = []
        for key in deletes:
            if key in self._context_data:
                del self._context_data[key]
                deleted.append(key)
        if sets:
            self._context_data.update(sets)
        return deleted

    def clear_context(self) -> None:
        self._context_data = {}
        self.context = EMPTY_CONTEXT

    def activate_due_retries(self, now: float) -> None:
        while self.retries and self.retries[0][0] <= now:
            _, _, key, unit = heappop(self.retries)
            execution = self.executions[key]
            execution.delayed -= 1
            execution.enqueue(unit)
            self.runnable[key] = None

    def incoming(
        self, occurrence: Occurrence, edge_ids: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        if edge_ids is not None:
            return {
                edge_ids.get(item.edge_id, item.edge_id): self.outputs[
                    item.source_occurrence_id
                ]
                for item in occurrence.activations
            }
        return {
            item.edge_id: self.outputs[item.source_occurrence_id]
            for item in occurrence.activations
        }

    def consume_inputs(self, occurrence: Occurrence) -> None:
        if occurrence.node_id == self.entry:
            self.input = UNSET
        for activation in occurrence.activations:
            self._release(activation)
        occurrence.activations = ()

    def settle_completed_route(
        self,
        occurrence: Occurrence,
        output: Any,
        delta: SchedulerDelta | None,
    ) -> None:
        if occurrence.scope:
            self._leave_scope(occurrence.scope)
        key = occurrence.id
        if (parked := self.parked_events) is not None:
            parked.finish_node(key)
        is_exit = occurrence.node_id in self.exit_ids
        if is_exit:
            self.observation.outputs[occurrence.node_id] = output
        if delta is not None:
            self.outputs[key] = output
            self.apply(delta)
            if key not in self.consumers:
                self.outputs.pop(key, None)
        if delta is None or not occurrence.scope:
            del self.occurrences[key]
            if self.uses_loops and delta is not None:
                # Retain the identity for duplicate resolutions after retirement.
                self.completed_root_nodes.add(occurrence.node_id)
        if is_exit:
            self.observation.publish()

    def settle_failed_route(
        self, occurrence: Occurrence, delta: SchedulerDelta | None
    ) -> None:
        if (parked := self.parked_events) is not None:
            parked.finish_node(occurrence.id)
        self._leave_scope(occurrence.scope)
        if delta is None:
            del self.occurrences[occurrence.id]
        else:
            self.apply(delta)
            self._retire_failed_root(occurrence.id)

    def cancel(self, occurrence: Occurrence) -> None:
        self.consume_inputs(occurrence)
        occurrence.status = "cancelled"
        self._leave_scope(occurrence.scope)
        del self.occurrences[occurrence.id]

    def cancel_ready(self) -> None:
        while self.ready:
            self.cancel(self.occurrences[self.ready.popleft()])
        if (parked := self.parked_events) is not None:
            parked.ready.clear()
        if self.events is not None and self.events.ready is not None:
            self.events.ready.clear()

    def stop_scheduling(self) -> None:
        self.cancel_ready()
        self.occurrences = {key: self.occurrences[key] for key in self.executions}
        self.by_scope.clear()
        self.activated_scopes.clear()
        self.completed_root_nodes.clear()
        self.discard_dependencies()

    def abandon_units(self, key: OccurrenceKey, execution: NodeExecution) -> None:
        self.runnable.pop(key, None)
        suspensions = execution.suspensions
        if suspensions:
            for suspension_id in suspensions:
                del self.suspensions[suspension_id]
                del self.observation.suspensions[suspension_id]
        if execution.delayed:
            self.retries = [retry for retry in self.retries if retry[2] != key]
            heapify(self.retries)
            execution.delayed = 0
        execution.abandon()
        if (parked := self.parked_events) is not None:
            parked.finish_node(key)
        if self.events is not None:
            self.events.nodes[key].progress = None
        if suspensions:
            self.observation.publish()

    def invalidate_suspensions(self) -> None:
        for waiting in self.suspensions.values():
            self.executions[waiting.occurrence].suspensions = None
        self.suspensions.clear()
        self.observation.suspensions.clear()

    def discard_execution(self) -> None:
        self.parked_events = None
        self.cancel_ready()
        for key, execution in self.executions.items():
            self.cancel(self.occurrences[key])
            execution.abandon()
        self.executions.clear()
        self.runnable.clear()
        self.suspensions.clear()
        had_suspensions = bool(self.observation.suspensions)
        self.observation.suspensions.clear()
        self.retries.clear()
        self.discard_dependencies()
        self.occurrences.clear()
        self.completed_root_nodes.clear()
        self.failed_loop_roots.clear()
        self.by_scope.clear()
        self.active_by_scope.clear()
        self.activated_scopes.clear()
        self.failed_scopes.clear()
        self.failed_scope_choices = None
        if had_suspensions:
            self.observation.publish()

    def discard_dependencies(self) -> None:
        """Release inputs and unconsumed data after admission stops."""
        self.input = UNSET
        self.resolutions.clear()
        self.boundaries.clear()
        self.dag_inputs.clear()
        self.dag_failed_inputs.clear()
        self.loop_inputs.clear()
        self.loop_failed_entries.clear()
        self.consumers.clear()
        self.outputs.clear()

    def _leave_scope(self, scope: ExecutionScope) -> None:
        for length in range(1, len(scope) + 1):
            parent = scope[:length]
            self.active_by_scope[parent] -= 1
            if not self.active_by_scope[parent]:
                del self.active_by_scope[parent]

    def _retire_failed_root(self, key: OccurrenceKey) -> None:
        node_id, scope = key
        if not scope:
            del self.occurrences[key]
            if self.uses_loops:
                self.failed_loop_roots.add(node_id)

    def apply(self, delta: SchedulerDelta) -> None:
        # Resolutions transfer ownership to ready occurrences before releasing
        # their own reference. Loop boundaries can transfer straight to edges.
        for item in delta.resolutions:
            old = self.resolutions.get(item.id)
            self._retain(item.activation)
            self.resolutions[item.id] = item
            if not self.uses_loops:
                self.dag_inputs[item.target_node_id] += 1
            elif old is None:
                self.loop_inputs[item.target_node_id, item.target_scope] += 1
            if old is not None:
                self._release(old.activation)
        failure = delta.failure
        if failure is not None:
            self.failed_scopes.update(failure.failed_scopes)
            if failure.failed_scope_choices:
                if self.failed_scope_choices is None:
                    self.failed_scope_choices = dict(failure.failed_scope_choices)
                else:
                    self.failed_scope_choices.update(failure.failed_scope_choices)
            for key in failure.discarded_boundary_ids:
                self._release(self.boundaries.pop(key).activation)
            for target, remaining in failure.dag_failed_inputs:
                if remaining:
                    self.dag_failed_inputs[target] = remaining
                else:
                    self.dag_failed_inputs.pop(target, None)
            self.loop_failed_entries.update(failure.loop_failed_entries)
        for item in delta.boundary_resolutions:
            if item.loop_scope not in self.failed_scopes:
                self._retain(item.activation)
                self.boundaries[item.id] = item
        if self.uses_loops:
            for plan in delta.skipped:
                self._add(plan, "skipped")
        for plan in (*delta.ready, *delta.revived):
            self._add(plan, "ready")
        if failure is not None:
            for plan in failure.failed:
                self._add(plan, "failed")
                self._retire_failed_root(plan.id)
        for key in dict.fromkeys(delta.consumed_resolution_ids):
            self._discard_resolution(key)
        if delta.closed_boundaries:
            closed = set(delta.closed_boundaries)
            for key in tuple(self.loop_failed_entries):
                scope = key[1]
                if any(scope[:length] in closed for length in range(1, len(scope))):
                    del self.loop_failed_entries[key]
            for key, item in tuple(self.boundaries.items()):
                if item.loop_scope in closed:
                    del self.boundaries[key]
                    self._release(item.activation)
            for scope in closed:
                self._discard_scope(scope)
            for key, item in tuple(self.resolutions.items()):
                if any(
                    item.target_scope[:length] in closed
                    for length in range(1, len(item.target_scope) + 1)
                ):
                    self._discard_resolution(key)

    def _add(self, plan: OccurrencePlan, status: OccurrenceStatus) -> None:
        activations = tuple(
            activation
            for key in plan.resolution_ids
            if (activation := self.resolutions[key].activation) is not None
        )
        for activation in activations:
            self._retain(activation)
        self.occurrences[plan.id] = Occurrence(
            plan.node_id, plan.scope, status, activations
        )
        for length in range(1, len(plan.scope) + 1):
            scope = plan.scope[:length]
            self.by_scope[scope].add(plan.id)
            if status == "ready":
                self.active_by_scope[scope] += 1
                self.activated_scopes.add(scope)
        if status == "ready":
            self.ready.append(plan.id)
            if self.events is not None and self.events.ready is not None:
                started = monotonic_ns()
                self.events.ready[plan.id] = started
                self.events.charge(started)

    def _discard_scope(self, scope: ExecutionScope) -> None:
        self.activated_scopes.discard(scope)
        self.failed_scopes.discard(scope)
        if self.failed_scope_choices:
            self.failed_scope_choices.pop(scope, None)
            if not self.failed_scope_choices:
                self.failed_scope_choices = None
        for key in self.by_scope.pop(scope, ()):
            occurrence = self.occurrences.pop(key)
            for activation in occurrence.activations:
                self._release(activation)
            for length in range(1, len(occurrence.scope) + 1):
                prefix = occurrence.scope[:length]
                if prefix in self.by_scope:
                    members = self.by_scope[prefix]
                    members.discard(key)
                    if not members:
                        del self.by_scope[prefix]

    def _discard_resolution(self, key: ResolutionKey) -> None:
        item = self.resolutions.pop(key)
        self._release(item.activation)
        if self.uses_loops:
            counts, target = self.loop_inputs, (item.target_node_id, item.target_scope)
        else:
            counts, target = self.dag_inputs, item.target_node_id
        counts[target] -= 1
        if not counts[target]:
            del counts[target]

    def _retain(self, activation: Activation | None) -> None:
        if activation is not None and activation.edge_id not in self.control_edges:
            self.consumers[activation.source_occurrence_id] += 1

    def _release(self, activation: Activation | None) -> None:
        if activation is None or activation.edge_id in self.control_edges:
            return
        key = activation.source_occurrence_id
        if self.consumers[key] == 1:
            del self.consumers[key]
            del self.outputs[key]
        else:
            self.consumers[key] -= 1
