"""DAG routing, joins, and skipped-branch propagation."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterator
from typing import TYPE_CHECKING

from ..compiler.ir import WorkflowIR
from .models import (
    Activation,
    EdgeResolution,
    FailureDelta,
    OccurrenceKey,
    OccurrencePlan,
    SchedulerDelta,
)

if TYPE_CHECKING:
    from ..runtime.state import RuntimeState


def initialize(workflow: WorkflowIR, state: RuntimeState) -> SchedulerDelta:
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
    state: RuntimeState,
    occurrence_id: OccurrenceKey,
    selected_edge_ids: set[str],
    failed_edge_ids: set[str] | None = None,
) -> SchedulerDelta:
    initial = deque(
        EdgeResolution(
            edge.id,
            edge.target,
            (),
            Activation(edge.id, occurrence_id)
            if edge.id in selected_edge_ids
            else None,
            failed=failed_edge_ids is not None and edge.id in failed_edge_ids,
        )
        for edge in workflow.outgoing(occurrence_id[0])
    )
    return _propagate(workflow, state, initial, (), ())


def fail(
    workflow: WorkflowIR, state: RuntimeState, occurrence_id: OccurrenceKey
) -> SchedulerDelta:
    return _propagate(
        workflow, state, deque(_failed_outgoing(workflow, occurrence_id[0])), (), ()
    )


def _failed_outgoing(workflow: WorkflowIR, node_id: str) -> Iterator[EdgeResolution]:
    return (
        EdgeResolution(edge.id, edge.target, (), None, failed=True)
        for edge in workflow.outgoing(node_id)
    )


def _propagate(
    workflow: WorkflowIR,
    state: RuntimeState,
    pending: deque[EdgeResolution],
    initial_ready: tuple[OccurrencePlan, ...],
    initial_skipped: tuple[OccurrencePlan, ...],
) -> SchedulerDelta:
    resolved = {}
    ready = list(initial_ready)
    skipped = list(initial_skipped)
    failed: list[OccurrencePlan] | None = None
    failed_inputs: dict[str, int] | None = None
    consumed = []
    added: Counter[str] = Counter()
    while pending:
        resolution = pending.popleft()
        target = resolution.target_node_id
        if failed_inputs is not None or state.dag_failed_inputs:
            if failed_inputs is None:
                failed_inputs = {}
            remaining = failed_inputs.get(
                target, state.dag_failed_inputs.get(target, 0)
            )
            if remaining:
                failed_inputs[target] = remaining - 1
                continue
        resolved[resolution.id] = resolution
        edges = workflow.incoming(target)
        added[target] += 1
        arrived = added[target] + state.dag_inputs[target]
        if resolution.failed:
            if failed is None:
                failed = []
            failed.append(OccurrencePlan(target))
            if arrived < len(edges):
                if failed_inputs is None:
                    failed_inputs = {}
                failed_inputs[target] = len(edges) - arrived
            consumed.extend(
                key
                for edge in edges
                if (key := (edge.id, ())) in resolved or key in state.resolutions
            )
            pending.extend(_failed_outgoing(workflow, target))
            continue
        if arrived != len(edges):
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
    failure = (
        FailureDelta(
            failed=tuple(failed or ()),
            dag_failed_inputs=tuple(failed_inputs.items()) if failed_inputs else (),
        )
        if failed or failed_inputs
        else None
    )
    return SchedulerDelta(
        resolutions=tuple(resolved.values()),
        consumed_resolution_ids=tuple(consumed),
        ready=tuple(ready),
        skipped=tuple(skipped),
        failure=failure,
    )
