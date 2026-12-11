"""Check that blocked dependencies can still be resolved by suspended work."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING

from ..errors import WorkflowStalled
from . import loop
from .models import BoundaryKey, ExecutionScope, OccurrenceKey

if TYPE_CHECKING:
    from ..compiler.ir import WorkflowIR
    from ..runtime.state import RuntimeState


def check_quiescence(workflow: WorkflowIR, state: RuntimeState) -> None:
    blocked = {
        (item.target_node_id, item.target_scope)
        for item in state.resolutions.values()
        if item.selected or item.failed
    }
    scopes = state.activated_scopes | state.failed_scopes
    scopes.update(
        item.loop_scope for item in state.boundaries.values() if item.selected
    )
    if not (
        blocked
        or state.dag_failed_inputs
        or any(state.loop_failed_entries.values())
        or scopes
    ):
        return

    if state.suspensions:
        potential, arrivals, reachable_scopes, boundaries = _possible_resolutions(
            workflow, state
        )
        blocked.difference_update(potential)
        scopes.difference_update(reachable_scopes)
        for scope in state.activated_scopes - state.failed_scopes:
            region = workflow.loop(scope[-1].loop_region_id)
            expected = (
                (region.id, scope, edge)
                for edge in (region.back_edge_id, *region.exit_edge_ids)
            )
            if any(
                key not in state.boundaries and key not in boundaries
                for key in expected
            ):
                scopes.add(scope)
    else:
        arrivals = {}

    if (
        blocked
        or any(
            len(arrivals.get((node_id, ()), ())) < missing
            for node_id, missing in state.dag_failed_inputs.items()
        )
        or any(
            not edges.issubset(arrivals.get(key, ()))
            for key, edges in state.loop_failed_entries.items()
        )
    ):
        raise WorkflowStalled("An edge dependency is still waiting for other inputs.")
    if scopes:
        raise WorkflowStalled(
            "A loop scope settled with unresolved boundary dependencies."
        )


def _possible_resolutions(
    workflow: WorkflowIR, state: RuntimeState
) -> tuple[
    set[OccurrenceKey],
    dict[OccurrenceKey, set[str]],
    set[ExecutionScope],
    set[BoundaryKey],
]:
    potential = {waiting.occurrence for waiting in state.suspensions.values()}
    pending = deque(potential)
    arrivals: dict[OccurrenceKey, set[str]] = defaultdict(set)
    reachable_scopes: set[ExecutionScope] = set()
    boundaries: set[BoundaryKey] = set()
    known_scopes = state.activated_scopes | state.failed_scopes
    known_scopes.update(key[1] for key in state.loop_inputs)
    known_scopes.update(key[1] for key in state.loop_failed_entries)
    known_scopes.update(item.loop_scope for item in state.boundaries.values())

    def deliver(edge_id: str, source_scope: ExecutionScope) -> None:
        edge = workflow.edge(edge_id)
        back = workflow.back_loop(edge_id)
        if source_scope:
            regions = workflow.exit_loops(edge_id)
            for length, frame in enumerate(source_scope, 1):
                region = workflow.loop(frame.loop_region_id)
                if region is back or region in regions:
                    boundaries.add((region.id, source_scope[:length], edge_id))
        scope = (
            loop._target_scope(workflow, edge, source_scope) if state.uses_loops else ()
        )
        if back is not None and scope not in known_scopes:
            return
        key = edge.target, scope
        arrivals[key].add(edge_id)
        if key in potential or key in state.loop_failed_entries:
            return
        if state.uses_loops:
            expected = loop.expected_incoming(workflow, *key)
        else:
            expected = tuple(item.id for item in workflow.incoming(edge.target))
        if all(
            (item, scope) in state.resolutions or item in arrivals[key]
            for item in expected
        ):
            potential.add(key)
            pending.append(key)

    while pending:
        node_id, scope = pending.popleft()
        for edge in workflow.outgoing(node_id):
            back = workflow.back_loop(edge.id)
            if back is None or any(frame.loop_region_id == back.id for frame in scope):
                deliver(edge.id, scope)
        for length, frame in enumerate(scope, 1):
            prefix = scope[:length]
            if prefix in reachable_scopes:
                continue
            reachable_scopes.add(prefix)
            region = workflow.loop(frame.loop_region_id)
            # An iteration resumes control of its exits on settlement, even
            # when a subsequent iteration ultimately supplies their decisions.
            for edge_id in region.exit_edge_ids:
                deliver(edge_id, prefix[:-1])
            for sibling in workflow.header_loops(region.header_node_id):
                if (
                    sibling.parent_loop_region_id == region.parent_loop_region_id
                    and region.node_ids & sibling.node_ids == {region.header_node_id}
                ):
                    for edge_id in sibling.exit_edge_ids:
                        edge = workflow.edge(edge_id)
                        if edge.target not in region.node_ids:
                            deliver(edge_id, prefix[:-1])

    return potential, arrivals, reachable_scopes, boundaries
