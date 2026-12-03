"""DAG routing, joins, and skipped-branch propagation."""

from __future__ import annotations

from collections import Counter, deque
from typing import TYPE_CHECKING

from ..compiler.ir import WorkflowIR
from .models import (
    Activation,
    EdgeResolution,
    OccurrenceKey,
    OccurrencePlan,
    SchedulerDelta,
)

if TYPE_CHECKING:
    from ..runtime.state import InvocationState


def initialize(workflow: WorkflowIR, state: InvocationState) -> SchedulerDelta:
    starts = tuple(
        OccurrencePlan(node_id)
        for node_id in workflow.entry_node_ids
        if node_id != state.entry
    )
    skipped = (
        EdgeResolution(edge.id, edge.target, (), None)
        for plan in starts
        for edge in workflow.outgoing(plan.node_id)
    )
    return _propagate(
        workflow, state, deque(skipped), (OccurrencePlan(state.entry),), starts
    )


def complete(
    workflow: WorkflowIR,
    state: InvocationState,
    occurrence_id: OccurrenceKey,
    selected_edge_ids: set[str],
) -> SchedulerDelta:
    initial = deque(
        EdgeResolution(
            edge.id,
            edge.target,
            (),
            Activation(edge.id, occurrence_id)
            if edge.id in selected_edge_ids
            else None,
        )
        for edge in workflow.outgoing(occurrence_id[0])
    )
    return _propagate(workflow, state, initial, (), ())


def _propagate(
    workflow: WorkflowIR,
    state: InvocationState,
    pending: deque[EdgeResolution],
    initial_ready: tuple[OccurrencePlan, ...],
    initial_skipped: tuple[OccurrencePlan, ...],
) -> SchedulerDelta:
    resolved = {}
    ready = list(initial_ready)
    skipped = list(initial_skipped)
    consumed = []
    added: Counter[str] = Counter()
    while pending:
        resolution = pending.popleft()
        resolved[resolution.id] = resolution
        target = resolution.target_node_id
        edges = workflow.incoming(target)
        added[target] += 1
        if added[target] + state.dag_inputs[target] != len(edges):
            continue
        keys = tuple((edge.id, ()) for edge in edges)
        values = tuple(resolved.get(key) or state.resolutions[key] for key in keys)
        consumed.extend(keys)
        if any(value.selected for value in values):
            ready.append(OccurrencePlan(target, (), keys))
        else:
            skipped.append(OccurrencePlan(target))
            pending.extend(
                EdgeResolution(edge.id, edge.target, (), None)
                for edge in workflow.outgoing(target)
            )
    return SchedulerDelta(
        resolutions=tuple(resolved.values()),
        consumed_resolution_ids=tuple(consumed),
        ready=tuple(ready),
        skipped=tuple(skipped),
    )
