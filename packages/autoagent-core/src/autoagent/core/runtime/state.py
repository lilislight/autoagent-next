"""Own a single invocation's live scheduler state and payload references."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ..compiler.ir import WorkflowIR
from ..contract import UNSET
from ..scheduler.models import (
    Activation,
    BoundaryKey,
    EdgeResolution,
    ExecutionScope,
    LoopBoundaryResolution,
    OccurrenceKey,
    OccurrencePlan,
    ResolutionKey,
    SchedulerDelta,
)

OccurrenceStatus = Literal["ready", "running", "completed", "skipped"]


@dataclass(slots=True)
class Occurrence:
    node_id: str
    scope: ExecutionScope
    status: OccurrenceStatus
    activations: tuple[Activation, ...] = ()

    @property
    def id(self) -> OccurrenceKey:
        return (self.node_id, self.scope)


class InvocationState:
    def __init__(
        self,
        workflow: WorkflowIR,
        entry: str,
        input_value: Any,
        context: Mapping[str, Any],
    ) -> None:
        self.entry = entry
        self.input = input_value
        self.context = context
        self.ready: deque[OccurrenceKey] = deque()
        self.occurrences: dict[OccurrenceKey, Occurrence] = {}
        self.resolutions: dict[ResolutionKey, EdgeResolution] = {}
        self.dag_inputs: Counter[str] = Counter()
        self.boundaries: dict[BoundaryKey, LoopBoundaryResolution] = {}
        self.by_scope: dict[ExecutionScope, set[OccurrenceKey]] = defaultdict(set)
        self.outputs: dict[OccurrenceKey, Any] = {}
        self.consumers: Counter[OccurrenceKey] = Counter()
        self.exit_outputs: dict[str, Any] = {}
        self.exit_ids = frozenset(workflow.exit_node_ids)
        self.uses_loops = bool(workflow.loop_regions)

    def incoming(self, occurrence: Occurrence) -> dict[str, Any]:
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

    def complete(
        self, occurrence: Occurrence, output: Any, delta: SchedulerDelta
    ) -> None:
        occurrence.status = "completed"
        if occurrence.node_id in self.exit_ids:
            self.exit_outputs[occurrence.node_id] = output
        self.outputs[occurrence.id] = output
        self.apply(delta)
        if occurrence.id not in self.consumers:
            self.outputs.pop(occurrence.id, None)
        if not self.uses_loops:
            del self.occurrences[occurrence.id]

    def apply(self, delta: SchedulerDelta) -> None:
        # Resolutions transfer ownership to ready occurrences before releasing
        # their own reference. Loop boundaries can transfer straight to edges.
        for item in delta.resolutions:
            old = self.resolutions.get(item.id)
            self._retain(item.activation)
            self.resolutions[item.id] = item
            if not self.uses_loops:
                self.dag_inputs[item.target_node_id] += 1
            if old is not None:
                self._release(old.activation)
        for item in delta.boundary_resolutions:
            self._retain(item.activation)
            self.boundaries[item.id] = item
        if self.uses_loops:
            for plan in delta.skipped:
                self._add(plan, "skipped")
        for plan in (*delta.ready, *delta.revived):
            self._add(plan, "ready")
        for key in dict.fromkeys(delta.consumed_resolution_ids):
            item = self.resolutions.pop(key)
            self._release(item.activation)
            if not self.uses_loops:
                self.dag_inputs[item.target_node_id] -= 1
                if not self.dag_inputs[item.target_node_id]:
                    del self.dag_inputs[item.target_node_id]
        if delta.closed_boundaries:
            closed = set(delta.closed_boundaries)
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
                    self._release(self.resolutions.pop(key).activation)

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
            self.by_scope[plan.scope[:length]].add(plan.id)
        if status == "ready":
            self.ready.append(plan.id)

    def _discard_scope(self, scope: ExecutionScope) -> None:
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

    def _retain(self, activation: Activation | None) -> None:
        if activation is not None:
            self.consumers[activation.source_occurrence_id] += 1

    def _release(self, activation: Activation | None) -> None:
        if activation is None:
            return
        key = activation.source_occurrence_id
        if self.consumers[key] == 1:
            del self.consumers[key]
            del self.outputs[key]
        else:
            self.consumers[key] -= 1
