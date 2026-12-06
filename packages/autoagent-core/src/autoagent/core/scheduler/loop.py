"""Scope-aware scheduling adapted from AutoAgent V2."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from ..compiler.ir import EdgeIR, LoopRegionIR, WorkflowIR
from ..errors import LoopControlError
from .models import (
    Activation,
    BoundaryKey,
    EdgeResolution,
    ExecutionScope,
    FailedScopeChoices,
    FailureDelta,
    LoopBoundaryResolution,
    LoopIteration,
    OccurrenceKey,
    OccurrencePlan,
    ResolutionKey,
    SchedulerDelta,
)
from .overlay import PlanningOverlay

if TYPE_CHECKING:
    from ..runtime.state import RuntimeState

type _FailureSource = Literal["node", "condition"]


def initialize(workflow: WorkflowIR, state: RuntimeState) -> SchedulerDelta:
    planner = _LoopPlanner(workflow, state)
    planner.plan_ready(state.entry, ())
    for node_id in workflow.entry_node_ids:
        if node_id != state.entry:
            planner.plan_skipped(node_id, ())
    planner.propagate()
    return planner.delta()


def complete(
    workflow: WorkflowIR,
    state: RuntimeState,
    occurrence_id: OccurrenceKey,
    selected_edge_ids: set[str],
    failed_edge_ids: set[str] | None = None,
) -> SchedulerDelta:
    planner = _LoopPlanner(workflow, state, terminal_occurrence_id=occurrence_id)
    planner.resolve_outgoing(occurrence_id, selected_edge_ids, failed_edge_ids)
    planner.propagate()
    return planner.delta()


def fail(
    workflow: WorkflowIR, state: RuntimeState, occurrence_id: OccurrenceKey
) -> SchedulerDelta:
    planner = _LoopPlanner(workflow, state, terminal_occurrence_id=occurrence_id)
    planner.resolve_failure(occurrence_id)
    planner.propagate()
    return planner.delta()


@dataclass(slots=True)
class _FailedBoundaryChoices:
    edge_ids: set[str] = field(default_factory=set)
    condition_failed: bool = False


@dataclass(slots=True)
class _FailureEdits:
    plans: list[OccurrencePlan] = field(default_factory=list)
    nodes: set[OccurrenceKey] = field(default_factory=set)
    scopes: set[ExecutionScope] = field(default_factory=set)
    discarded_boundaries: list[BoundaryKey] = field(default_factory=list)
    pending: dict[OccurrenceKey, _FailureSource] = field(default_factory=dict)
    entries: dict[OccurrenceKey, frozenset[str]] = field(default_factory=dict)
    entered_scopes: tuple[ExecutionScope, ...] = ()
    direct_source_edges: set[str] = field(default_factory=set)
    boundary_choices: dict[ExecutionScope, _FailedBoundaryChoices] = field(
        default_factory=dict
    )


class _LoopPlanner:
    """Mutable transition-local projection; only its immutable delta is emitted."""

    def __init__(
        self,
        workflow: WorkflowIR,
        state: RuntimeState,
        *,
        terminal_occurrence_id: OccurrenceKey | None = None,
    ) -> None:
        self.workflow = workflow
        self.state = state
        self.terminal_occurrence_id = terminal_occurrence_id
        self.resolutions = PlanningOverlay(state.resolutions)
        self.boundaries = PlanningOverlay(state.boundaries)
        self.known_occurrences = PlanningOverlay(self.state.occurrences)
        self.new_resolutions: list[EdgeResolution] = []
        self.new_boundaries: list[LoopBoundaryResolution] = []
        self.closed_boundaries: list[ExecutionScope] = []
        self.consumed_resolutions: list[ResolutionKey] = []
        self.ready: list[OccurrencePlan] = []
        self.skipped: list[OccurrencePlan] = []
        self.revived: list[OccurrencePlan] = []
        self.failure: _FailureEdits | None = None
        self.targets: deque[tuple[str, ExecutionScope]] = deque()
        self.new_inputs: Counter[OccurrenceKey] = Counter()
        self.planned_active: Counter[ExecutionScope] = Counter()

    def delta(self) -> SchedulerDelta:
        edits = self.failure
        return SchedulerDelta(
            resolutions=tuple(self.new_resolutions),
            boundary_resolutions=tuple(self.new_boundaries),
            closed_boundaries=tuple(self.closed_boundaries),
            consumed_resolution_ids=tuple(self.consumed_resolutions),
            ready=tuple(self.ready),
            skipped=tuple(self.skipped),
            revived=tuple(self.revived),
            failure=(
                FailureDelta(
                    failed=tuple(edits.plans),
                    failed_scopes=tuple(edits.scopes),
                    discarded_boundary_ids=tuple(edits.discarded_boundaries),
                    loop_failed_entries=tuple(edits.entries.items()),
                    failed_scope_choices=tuple(
                        (
                            scope,
                            FailedScopeChoices(
                                frozenset(choices.edge_ids), choices.condition_failed
                            ),
                        )
                        for scope, choices in edits.boundary_choices.items()
                    ),
                )
                if edits is not None
                else None
            ),
        )

    def _failure_edits(self) -> _FailureEdits:
        if self.failure is None:
            self.failure = _FailureEdits()
        return self.failure

    def plan_ready(
        self,
        node_id: str,
        scope: ExecutionScope,
        resolution_ids: tuple[ResolutionKey, ...] = (),
    ) -> None:
        plan = OccurrencePlan(node_id, scope, resolution_ids)
        if plan.id in self.known_occurrences:
            return
        self.known_occurrences[plan.id] = None
        self.ready.append(plan)
        self._track_active(scope)

    def _track_active(self, scope: ExecutionScope) -> None:
        for length in range(1, len(scope) + 1):
            self.planned_active[scope[:length]] += 1

    def plan_skipped(self, node_id: str, scope: ExecutionScope) -> None:
        plan = OccurrencePlan(node_id, scope)
        if plan.id in self.known_occurrences:
            return
        self.known_occurrences[plan.id] = None
        self.skipped.append(plan)
        self._skip_outgoing(node_id, scope)

    def resolve_outgoing(
        self,
        source_occurrence_id: OccurrenceKey,
        selected_edge_ids: set[str],
        failed_edge_ids: set[str] | None,
    ) -> None:
        source_node_id, source_scope = source_occurrence_id
        outgoing = self.workflow.outgoing(source_node_id)
        self._validate_control(source_node_id, source_scope, selected_edge_ids)
        active_ids = {frame.loop_region_id for frame in source_scope}
        entered: dict[str, ExecutionScope] = {}
        for edge in outgoing:
            if edge.id not in selected_edge_ids:
                continue
            target_scope = _target_scope(self.workflow, edge, source_scope)
            for length, frame in enumerate(target_scope, 1):
                region_id = frame.loop_region_id
                if (
                    region_id not in active_ids
                    and self.workflow.loop(region_id).header_node_id == source_node_id
                ):
                    entered[region_id] = target_scope[:length]

        entered_at_header = sorted(entered.values(), key=len, reverse=True)
        failure = (
            self._failure_edits()
            if failed_edge_ids and self.workflow.header_loops(source_node_id)
            else None
        )
        if failure is not None:
            failure.entered_scopes = tuple(entered_at_header)
        for edge in outgoing:
            selected = edge.id in selected_edge_ids
            failed = failed_edge_ids is not None and edge.id in failed_edge_ids
            activation = Activation(edge.id, source_occurrence_id) if selected else None
            seeded: list[ExecutionScope] = []
            failed_sibling_entry = False
            # A shared Header can enter a child loop when it runs in its parent
            # scope. Seed its decision only at the deepest entered boundary.
            for scope in entered_at_header:
                region = self.workflow.loop(scope[-1].loop_region_id)
                if edge.id in region.exit_edge_ids and not any(
                    child[: len(scope)] == scope for child in seeded
                ):
                    sibling_entry = failed and any(
                        edge.target in sibling.node_ids
                        for sibling in self._siblings(region)
                    )
                    if failed and not sibling_entry:
                        self._mark_failed_scope(scope, "condition")
                    else:
                        # A failed sibling entry is settled at its own target.
                        self._add_boundary(edge, scope, activation)
                    failed_sibling_entry |= sibling_entry
                    seeded.append(scope)
            if seeded and not selected and not failed_sibling_entry:
                owner = self._boundary_scope(edge, source_scope)
                pending_scope = owner or source_scope
                if any(
                    child[: len(pending_scope)] == pending_scope for child in seeded
                ):
                    continue
                if not owner:
                    target_scope = _target_scope(self.workflow, edge, source_scope)
                    if not any(
                        frame.loop_region_id in active_ids for frame in target_scope
                    ):
                        continue
            if failure is not None and not self._boundary_scope(edge, source_scope):
                failure.direct_source_edges.add(edge.id)
            self._resolve_edge(
                edge, source_scope, activation, failure="condition" if failed else None
            )

    def _validate_control(
        self,
        source_node_id: str,
        source_scope: ExecutionScope,
        selected_edge_ids: set[str] | frozenset[str],
    ) -> None:
        selected = [
            edge
            for edge in self.workflow.outgoing(source_node_id)
            if edge.id in selected_edge_ids
        ]
        active_ids = {frame.loop_region_id for frame in source_scope}
        containing = tuple(
            region
            for region in self.workflow.containing_loops(source_node_id)
            if region.id in active_ids or region.header_node_id == source_node_id
        )
        for region in containing:
            inside = [edge.id for edge in selected if edge.target in region.node_ids]
            outside = [
                edge.id for edge in selected if edge.target not in region.node_ids
            ]
            if inside and outside:
                raise LoopControlError(
                    (
                        "LOOP_BACK_EXIT_CONFLICT"
                        if region.back_edge_id in inside
                        else "LOOP_CONTROL_CONFLICT"
                    ),
                    f"Node {source_node_id!r} selected Edges that both continue "
                    f"and exit Loop {region.id!r}: " + ", ".join((*inside, *outside)),
                )

    def _resolve_edge(
        self,
        edge: EdgeIR,
        source_scope: ExecutionScope,
        activation: Activation | None,
        *,
        failure: _FailureSource | None = None,
    ) -> None:
        loop_scope = self._boundary_scope(edge, source_scope)
        if loop_scope:
            if failure is not None:
                self._mark_failed_scope(loop_scope, failure)
            else:
                self._add_boundary(edge, loop_scope, activation)
            return
        target_scope = _target_scope(self.workflow, edge, source_scope)
        self._add_resolution(edge, target_scope, activation, failure=failure)

    def resolve_failure(
        self, occurrence_id: OccurrenceKey, failure: _FailureSource = "node"
    ) -> None:
        node_id, scope = occurrence_id
        self._failure_edits().nodes.add(occurrence_id)
        if scope:
            self._mark_failed_scope(scope, failure)
        for edge in self.workflow.outgoing(node_id):
            self._resolve_edge(edge, scope, None, failure=failure)

    def _mark_failed_scope(
        self, scope: ExecutionScope, failure: _FailureSource
    ) -> None:
        if failure == "condition" and scope not in self.closed_boundaries:
            choices = self._failed_boundary_choices(scope)
            if choices is None or not choices.condition_failed:
                self._edit_failed_boundary_choices(scope).condition_failed = True
        if scope in self.state.failed_scopes:
            return
        edits = self._failure_edits()
        if scope in edits.scopes:
            return
        edits.scopes.add(scope)
        region = self.workflow.loop(scope[-1].loop_region_id)
        for edge_id in (region.back_edge_id, *region.exit_edge_ids):
            key = (region.id, scope, edge_id)
            boundary = self.boundaries.pop(key, None)
            if boundary is not None and boundary.selected:
                # Retain the decision in case an open Scope also sees a Condition
                # failure. Release the activation with the failed dependencies.
                self._edit_failed_boundary_choices(scope).edge_ids.add(edge_id)
            if key in self.state.boundaries:
                edits.discarded_boundaries.append(key)

    def _failed_boundary_choices(
        self, scope: ExecutionScope
    ) -> _FailedBoundaryChoices | FailedScopeChoices | None:
        if self.failure is not None and scope in self.failure.boundary_choices:
            return self.failure.boundary_choices[scope]
        choices = self.state.failed_scope_choices
        return None if choices is None else choices.get(scope)

    def _record_condition_failure_in_failed_scope(self, scope: ExecutionScope) -> None:
        if scope in self.state.failed_scopes or (
            self.failure is not None and scope in self.failure.scopes
        ):
            self._mark_failed_scope(scope, "condition")

    def _edit_failed_boundary_choices(
        self, scope: ExecutionScope
    ) -> _FailedBoundaryChoices:
        updates = self._failure_edits().boundary_choices
        if scope not in updates:
            choices = self._failed_boundary_choices(scope)
            updates[scope] = (
                _FailedBoundaryChoices(set(choices.edge_ids), choices.condition_failed)
                if choices is not None
                else _FailedBoundaryChoices()
            )
        return updates[scope]

    def _add_boundary(
        self,
        edge: EdgeIR,
        loop_scope: ExecutionScope,
        activation: Activation | None,
    ) -> None:
        if loop_scope in self.state.failed_scopes or (
            self.failure is not None and loop_scope in self.failure.scopes
        ):
            if activation is not None:
                self._edit_failed_boundary_choices(loop_scope).edge_ids.add(edge.id)
            return
        item = LoopBoundaryResolution(
            loop_scope[-1].loop_region_id,
            loop_scope,
            edge.id,
            activation,
        )
        existing = self.boundaries.get(item.id)
        if existing is not None and existing != item:
            raise RuntimeError(
                f"Loop boundary Resolution {item.id!r} resolved twice.",
            )
        if existing is None:
            self.boundaries[item.id] = item
            self.new_boundaries.append(item)

    def _add_resolution(
        self,
        edge: EdgeIR,
        target_scope: ExecutionScope,
        activation: Activation | None,
        *,
        failure: _FailureSource | None = None,
    ) -> None:
        target = (edge.target, target_scope)
        edits = self.failure
        if edits is not None or self.state.loop_failed_entries:
            remaining = (
                edits.entries[target]
                if edits is not None and target in edits.entries
                else self.state.loop_failed_entries.get(target)
            )
            if remaining is not None:
                if failure == "condition" and edge.id in remaining:
                    self._record_condition_failure_in_failed_scope(target_scope)
                self._failure_edits().entries[target] = remaining - {edge.id}
                return
        if (
            edits is not None
            or self.state.failed_loop_roots
            or self.state.failed_scopes
        ) and self._is_failed(target):
            if failure == "condition" and edge.id in expected_incoming(
                self.workflow, *target
            ):
                self._record_condition_failure_in_failed_scope(target_scope)
            return
        failed = failure is not None
        if failed and edge.id not in expected_incoming(self.workflow, *target):
            return
        item = EdgeResolution(edge.id, edge.target, target_scope, activation, failed)
        existing = self.resolutions.get(item.id)
        if existing is not None:
            if existing == item or (existing.failed and not item.selected):
                return
            if not (failed and not existing.selected):
                raise RuntimeError(
                    f"Edge Resolution {item.id!r} resolved twice.",
                )
        else:
            self.new_inputs[target] += 1
        self.resolutions[item.id] = item
        self.new_resolutions.append(item)
        if failure is not None:
            pending = self._failure_edits().pending
            if failure == "condition" or target not in pending:
                pending[target] = failure
        self.targets.append(target)

    def _is_failed(self, key: OccurrenceKey) -> bool:
        if (self.failure is not None and key in self.failure.nodes) or (
            not key[1] and key[0] in self.state.failed_loop_roots
        ):
            return True
        known = self.state.occurrences.get(key)
        return known is not None and known.status == "failed"

    def _skip_outgoing(self, node_id: str, scope: ExecutionScope) -> None:
        for edge in self.workflow.outgoing(node_id):
            self._resolve_edge(edge, scope, None)

    def propagate(self) -> None:
        progressed = True
        while progressed:
            progressed = False
            while self.targets:
                node_id, scope = self.targets.popleft()
                if self._try_target(node_id, scope):
                    progressed = True
            if self._finalize_boundaries():
                progressed = True

    def _try_target(self, node_id: str, scope: ExecutionScope) -> bool:
        if not scope and node_id in self.state.completed_root_nodes:
            return False
        occurrence_id = (node_id, scope)
        edits = self.failure
        if (
            edits is not None
            and (failure := edits.pending.pop(occurrence_id, None)) is not None
        ):
            if occurrence_id in self.known_occurrences:
                existing = self.known_occurrences[occurrence_id]
                skipped = (
                    existing.status == "skipped"
                    if existing is not None
                    else any(plan.id == occurrence_id for plan in self.skipped)
                )
                if not skipped:
                    raise RuntimeError(
                        f"Occurrence {occurrence_id!r} received a failure after activation.",
                    )
            expected = expected_incoming(self.workflow, node_id, scope)
            arrived = tuple(
                (edge_id, scope)
                for edge_id in expected
                if (edge_id, scope) in self.resolutions
            )
            if (
                scope
                and len(arrived) < len(expected)
                and self.workflow.header_loops(node_id)
            ):
                # A failed entry can close the scope before another entry
                # predecessor completes. Discard that predecessor's late result.
                edits.entries[occurrence_id] = frozenset(expected).difference(
                    edge_id for edge_id, _ in arrived
                )
            self._consume_resolutions(occurrence_id, arrived)
            edits.plans.append(OccurrencePlan(node_id, scope))
            self.resolve_failure(occurrence_id, failure)
            return True
        if not self.workflow.header_loops(node_id):
            arrived = (
                self.state.loop_inputs[occurrence_id] + self.new_inputs[occurrence_id]
            )
            if arrived != len(self.workflow.incoming(node_id)):
                return False
        expected = expected_incoming(self.workflow, node_id, scope)
        values = [self.resolutions.get((edge_id, scope)) for edge_id in expected]
        if not values or any(value is None for value in values):
            return False
        selected = any(value is not None and value.selected for value in values)
        resolution_ids = tuple((edge_id, scope) for edge_id in expected)
        if occurrence_id in self.known_occurrences:
            existing = self.known_occurrences[occurrence_id]
            if existing is None or existing.status != "skipped" or not selected:
                return False
            self.known_occurrences[occurrence_id] = None
            self.revived.append(OccurrencePlan(node_id, scope, resolution_ids))
            self._track_active(scope)
        else:
            if selected:
                self.plan_ready(node_id, scope, resolution_ids)
            else:
                self.plan_skipped(node_id, scope)
        self._consume_resolutions(occurrence_id, resolution_ids)
        return True

    def _consume_resolutions(
        self, occurrence_id: OccurrenceKey, resolution_ids: tuple[ResolutionKey, ...]
    ) -> None:
        for key in resolution_ids:
            self.resolutions.pop(key, None)
            self.consumed_resolutions.append(key)
        self.new_inputs[occurrence_id] -= len(resolution_ids)

    def _finalize_boundaries(self) -> bool:
        progressed = False
        groups = {
            (item.loop_region_id, item.loop_scope) for item in self.boundaries.values()
        }
        if self.state.failed_scopes:
            groups.update(
                (scope[-1].loop_region_id, scope) for scope in self.state.failed_scopes
            )
        if self.failure is not None:
            groups.update(
                (scope[-1].loop_region_id, scope) for scope in self.failure.scopes
            )
        ordered_groups = sorted(
            groups,
            key=lambda value: (len(value[1]), value[0]),
            reverse=True,
        )
        for region_id, loop_scope in ordered_groups:
            if loop_scope in self.closed_boundaries:
                continue
            region = self.workflow.loop(region_id)
            if self._scope_has_active_work(loop_scope):
                continue
            if loop_scope in self.state.failed_scopes or (
                self.failure is not None and loop_scope in self.failure.scopes
            ):
                self._finalize_failed_scope(region, loop_scope)
                progressed = True
                if self.targets:
                    return True
                continue
            dormant = (
                loop_scope not in self.state.activated_scopes
                and not self.planned_active[loop_scope]
            )
            if dormant and self._has_open_sibling(region, loop_scope):
                continue
            edge_ids = (region.back_edge_id, *region.exit_edge_ids)
            values = []
            for edge_id in edge_ids:
                item = self.boundaries.get((region.id, loop_scope, edge_id))
                if item is not None:
                    values.append(item)
                elif not (
                    dormant
                    and edge_id != region.back_edge_id
                    and self.workflow.edge(edge_id).source == region.header_node_id
                ):
                    break
                # This Header never ran in the dormant scope. The occurrence
                # that selected its sibling already owns routing this edge.
            else:
                self._finalize_boundary(region, loop_scope, tuple(values))
                progressed = True
                if self.targets:
                    # A sibling switch can activate a dormant scope. Process
                    # that target before publishing any other skipped exits.
                    return True
        return progressed

    def _finalize_failed_scope(
        self, region: LoopRegionIR, loop_scope: ExecutionScope
    ) -> None:
        choices = self._failed_boundary_choices(loop_scope)
        failure: _FailureSource = "node"
        if choices is not None and choices.condition_failed:
            failure = "condition"
            if choices.edge_ids:
                self._validate_boundary_choices(
                    region,
                    loop_scope,
                    region.back_edge_id in choices.edge_ids,
                    choices.edge_ids.difference((region.back_edge_id,)),
                )
        parent_scope = loop_scope[:-1]
        self.closed_boundaries.append(loop_scope)
        siblings = self._siblings(region)
        family = region.node_ids.union(*(sibling.node_ids for sibling in siblings))
        edits = self.failure
        independent_sibling = self._has_open_sibling(region, loop_scope) or (
            edits is not None
            and any(
                scope[:-1] == parent_scope
                and any(scope[-1].loop_region_id == sibling.id for sibling in siblings)
                for scope in edits.entered_scopes
            )
        )
        if independent_sibling:
            # An independent sibling selected at the shared Header owns its
            # own boundaries, including the decisions for dormant alternatives.
            siblings = ()
        for sibling in siblings:
            dormant = (*parent_scope, LoopIteration(sibling.id, 1))
            if dormant not in self.closed_boundaries:
                self._mark_failed_scope(dormant, failure)
                self.closed_boundaries.append(dormant)
        direct_header_edges = (
            edits.direct_source_edges
            if edits is not None
            and self.terminal_occurrence_id == (region.header_node_id, parent_scope)
            else ()
        )
        dormant_with_independent_sibling = (
            independent_sibling
            and loop_scope not in self.state.activated_scopes
            and not self.planned_active[loop_scope]
        )
        for edge_id in dict.fromkeys(
            edge_id
            for member in (region, *siblings)
            for edge_id in member.exit_edge_ids
        ):
            edge = self.workflow.edge(edge_id)
            # A Header that settled an edge directly in its parent Scope
            # owns that decision. A healthy sibling still owns its future
            # Header decisions when the failed alternative stayed dormant.
            if (
                edge.target not in family
                and edge_id not in direct_header_edges
                and not (
                    dormant_with_independent_sibling
                    and edge.source == region.header_node_id
                )
            ):
                self._resolve_edge(edge, parent_scope, None, failure=failure)

    def _has_open_sibling(self, region: LoopRegionIR, scope: ExecutionScope) -> bool:
        siblings = {other.id for other in self._siblings(region)}
        return bool(siblings) and any(
            candidate[:-1] == scope[:-1]
            and candidate[-1].loop_region_id in siblings
            and candidate not in self.closed_boundaries
            for candidate in (*self.state.activated_scopes, *self.planned_active)
        )

    def _siblings(self, region: LoopRegionIR) -> tuple[LoopRegionIR, ...]:
        return tuple(
            other
            for other in self.workflow.header_loops(region.header_node_id)
            if other.id != region.id
            and other.parent_loop_region_id == region.parent_loop_region_id
            and region.node_ids & other.node_ids == {region.header_node_id}
        )

    def _validate_boundary_choices(
        self,
        region: LoopRegionIR,
        loop_scope: ExecutionScope,
        selected_back: bool,
        selected_exits: Collection[str],
    ) -> None:
        if selected_back and selected_exits:
            raise LoopControlError(
                "LOOP_BACK_EXIT_CONFLICT",
                f"Loop {region.id!r} selected both Back and Exit Edges.",
            )
        if (
            len(selected_exits) > 1
            and len(
                {
                    self._active_exit_set(self.workflow.edge(edge_id), loop_scope)
                    for edge_id in selected_exits
                }
            )
            != 1
        ):
            raise LoopControlError(
                "LOOP_CONTROL_CONFLICT",
                f"Loop {region.id!r} selected exits that close different scopes.",
            )

    def _finalize_boundary(
        self,
        region: LoopRegionIR,
        loop_scope: ExecutionScope,
        values: tuple[LoopBoundaryResolution, ...],
    ) -> None:
        selected_back = values[0].selected
        selected_exits = [item for item in values[1:] if item.selected]
        if selected_exits and (selected_back or len(selected_exits) > 1):
            self._validate_boundary_choices(
                region,
                loop_scope,
                selected_back,
                tuple(item.edge_id for item in selected_exits),
            )
        self.closed_boundaries.append(loop_scope)
        for item in values:
            self.boundaries.pop(item.id, None)

        if selected_back:
            value = values[0]
            edge = self.workflow.edge(value.edge_id)
            target_scope = _target_scope(self.workflow, edge, loop_scope)
            self._add_resolution(edge, target_scope, value.activation)
            return

        if not selected_exits and (
            loop_scope in self.state.activated_scopes or self.planned_active[loop_scope]
        ):
            raise LoopControlError(
                "LOOP_NO_ROUTE",
                f"Loop {region.id!r} stabilized without Back or Exit.",
            )

        siblings = self._siblings(region) if selected_exits else ()
        selected_targets = {
            self.workflow.edge(item.edge_id).target for item in selected_exits
        }
        entered_siblings = frozenset().union(
            *(
                sibling.node_ids
                for sibling in siblings
                if not sibling.node_ids.isdisjoint(selected_targets)
            )
        )
        for item in values[1:]:
            edge = self.workflow.edge(item.edge_id)
            if (
                entered_siblings
                and not item.selected
                and edge.target not in entered_siblings
            ):
                # Resolve skipped inputs only for the sibling being entered.
                # Later Header decisions can still enter the other siblings.
                continue
            # Only the final iteration's exits can reach an enclosing Loop
            # or resolve a target outside this one.
            self._resolve_edge(edge, loop_scope[:-1], item.activation)

        if siblings and not entered_siblings:
            family = region.node_ids.union(*(sibling.node_ids for sibling in siblings))
            for sibling in siblings:
                for edge_id in sibling.exit_edge_ids:
                    edge = self.workflow.edge(edge_id)
                    if (
                        edge.source != region.header_node_id
                        and edge.target not in family
                    ):
                        self._resolve_edge(edge, loop_scope[:-1], None)

    def _scope_has_active_work(self, loop_scope: ExecutionScope) -> bool:
        count = self.state.active_by_scope[loop_scope] + self.planned_active[loop_scope]
        if self.terminal_occurrence_id is not None:
            terminal_scope = self.terminal_occurrence_id[1]
            count -= terminal_scope[: len(loop_scope)] == loop_scope
        return count > 0

    def _boundary_scope(
        self, edge: EdgeIR, source_scope: ExecutionScope
    ) -> ExecutionScope:
        """Find the innermost active owner of a back or exit decision."""
        back = self.workflow.back_loop(edge.id)
        exits = self.workflow.exit_loops(edge.id)
        for index in range(len(source_scope) - 1, -1, -1):
            region = self.workflow.loop(source_scope[index].loop_region_id)
            if region is back or region in exits:
                return source_scope[: index + 1]
        return ()

    def _active_exit_set(
        self, edge: EdgeIR, source_scope: ExecutionScope
    ) -> tuple[str, ...]:
        return tuple(
            frame.loop_region_id
            for frame in source_scope
            if edge.target not in self.workflow.loop(frame.loop_region_id).node_ids
        )


def expected_incoming(
    workflow: WorkflowIR, node_id: str, scope: ExecutionScope
) -> tuple[str, ...]:
    header_frames = [
        (frame, workflow.loop(frame.loop_region_id))
        for frame in scope
        if workflow.loop(frame.loop_region_id).header_node_id == node_id
    ]
    repeated = [item for item in header_frames if item[0].iteration > 1]
    if repeated:
        return (repeated[-1][1].back_edge_id,)
    if header_frames:
        return header_frames[0][1].entry_edge_ids
    header_regions = workflow.header_loops(node_id)
    if header_regions:
        back_ids = {region.back_edge_id for region in header_regions}
        return tuple(
            edge.id for edge in workflow.incoming(node_id) if edge.id not in back_ids
        )
    return tuple(edge.id for edge in workflow.incoming(node_id))


def _scope_index(scope: ExecutionScope, region_id: str) -> int | None:
    return next(
        (
            index
            for index, frame in enumerate(scope)
            if frame.loop_region_id == region_id
        ),
        None,
    )


def _target_scope(
    workflow: WorkflowIR, edge: EdgeIR, source_scope: ExecutionScope
) -> ExecutionScope:
    back = workflow.back_loop(edge.id)
    if back is not None:
        index = _scope_index(source_scope, back.id)
        if index is None:
            raise RuntimeError(
                f"Back Edge {edge.id!r} has no active Loop scope.",
            )
        frame = source_scope[index]
        return (
            *source_scope[:index],
            LoopIteration(back.id, frame.iteration + 1),
        )

    target_regions = workflow.containing_loops(edge.target)
    target_ids = {region.id for region in target_regions}
    retained = tuple(
        frame for frame in source_scope if frame.loop_region_id in target_ids
    )
    active = {frame.loop_region_id for frame in retained}
    candidates = tuple(
        region
        for region in target_regions
        if region.id not in active
        and (
            edge.id in region.entry_edge_ids
            or (
                edge.source == region.header_node_id
                and edge.target != region.header_node_id
            )
        )
    )
    entered = _entry_chain(candidates)
    return (*retained, *(LoopIteration(region.id, 1) for region in entered))


def _entry_chain(
    regions: tuple[LoopRegionIR, ...],
) -> tuple[LoopRegionIR, ...]:
    by_parent: dict[str | None, list[LoopRegionIR]] = {}
    ids = {region.id for region in regions}
    for region in regions:
        parent = (
            region.parent_loop_region_id
            if region.parent_loop_region_id in ids
            else None
        )
        by_parent.setdefault(parent, []).append(region)
    result: list[LoopRegionIR] = []
    parent: str | None = None
    while len(by_parent.get(parent, ())) == 1:
        current = by_parent[parent][0]
        result.append(current)
        parent = current.id
    return tuple(result)
