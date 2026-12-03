"""Scope-aware scheduling adapted from AutoAgent V2."""

from __future__ import annotations

from collections import Counter, deque
from typing import TYPE_CHECKING

from ..compiler.ir import EdgeIR, LoopRegionIR, WorkflowIR
from ..errors import LoopControlError
from .models import (
    Activation,
    EdgeResolution,
    ExecutionScope,
    LoopBoundaryResolution,
    LoopIteration,
    OccurrenceKey,
    OccurrencePlan,
    ResolutionKey,
    SchedulerDelta,
)
from .overlay import PlanningOverlay

if TYPE_CHECKING:
    from ..runtime.state import InvocationState


def initialize(workflow: WorkflowIR, state: InvocationState) -> SchedulerDelta:
    planner = _LoopPlanner(workflow, state)
    planner.plan_ready(state.entry, ())
    for node_id in workflow.entry_node_ids:
        if node_id != state.entry:
            planner.plan_skipped(node_id, ())
    planner.propagate()
    return planner.delta()


def complete(
    workflow: WorkflowIR,
    state: InvocationState,
    occurrence_id: OccurrenceKey,
    selected_edge_ids: set[str],
) -> SchedulerDelta:
    planner = _LoopPlanner(workflow, state, terminal_occurrence_id=occurrence_id)
    planner.resolve_outgoing(occurrence_id, selected_edge_ids)
    planner.propagate()
    return planner.delta()


class _LoopPlanner:
    """Mutable transition-local projection; only its immutable delta is emitted."""

    def __init__(
        self,
        workflow: WorkflowIR,
        state: InvocationState,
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
        self.targets: deque[tuple[str, ExecutionScope]] = deque()
        self.new_inputs: Counter[OccurrenceKey] = Counter()
        self.planned_active: Counter[ExecutionScope] = Counter()

    def delta(self) -> SchedulerDelta:
        return SchedulerDelta(
            resolutions=tuple(self.new_resolutions),
            boundary_resolutions=tuple(self.new_boundaries),
            closed_boundaries=tuple(self.closed_boundaries),
            consumed_resolution_ids=tuple(self.consumed_resolutions),
            ready=tuple(self.ready),
            skipped=tuple(self.skipped),
            revived=tuple(self.revived),
        )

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
            for frame in target_scope:
                if frame.loop_region_id in active_ids:
                    continue
                loop_scope = self._region_scope(target_scope, frame.loop_region_id)
                assert loop_scope is not None
                entered[frame.loop_region_id] = loop_scope

        seeded: set[str] = set()
        for region_id, loop_scope in entered.items():
            region = self.workflow.loop(region_id)
            if source_node_id != region.header_node_id:
                continue
            for edge in outgoing:
                if edge.id not in region.exit_edge_ids:
                    continue
                self._add_boundary(
                    region,
                    edge,
                    loop_scope,
                    loop_scope,
                    edge.id in selected_edge_ids,
                    source_occurrence_id,
                )
                seeded.add(edge.id)

        for edge in outgoing:
            if edge.id in seeded and edge.id not in selected_edge_ids:
                target_scope = _target_scope(self.workflow, edge, source_scope)
                if not (
                    {frame.loop_region_id for frame in target_scope} & active_ids
                ) and not self._active_boundary_regions(edge, source_scope):
                    continue
            self._resolve_edge(
                edge,
                source_scope,
                edge.id in selected_edge_ids,
                source_occurrence_id,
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
        selected: bool,
        source_occurrence_id: OccurrenceKey | None,
    ) -> None:
        activation = (
            Activation(edge.id, source_occurrence_id)
            if selected and source_occurrence_id is not None
            else None
        )
        boundaries = self._active_boundary_regions(edge, source_scope)
        for region in boundaries:
            loop_scope = self._region_scope(source_scope, region.id)
            if loop_scope is None:
                raise LoopControlError(
                    "LOOP_CONTROL_CONFLICT",
                    f"Boundary Edge {edge.id!r} has no active Loop scope.",
                )
            self._add_boundary(
                region,
                edge,
                loop_scope,
                source_scope,
                selected,
                source_occurrence_id,
            )
        if boundaries:
            return
        target_scope = _target_scope(self.workflow, edge, source_scope)
        self._add_resolution(edge, target_scope, activation)

    def _add_boundary(
        self,
        region: LoopRegionIR,
        edge: EdgeIR,
        loop_scope: ExecutionScope,
        source_scope: ExecutionScope,
        selected: bool,
        source_occurrence_id: OccurrenceKey | None,
    ) -> None:
        activation = (
            Activation(edge.id, source_occurrence_id)
            if selected and source_occurrence_id is not None
            else None
        )
        item = LoopBoundaryResolution(
            region.id,
            loop_scope,
            edge.id,
            source_scope,
            activation,
        )
        existing = self.boundaries.get(item.id)
        if existing is not None and existing != item:
            raise LoopControlError(
                "LOOP_CONTROL_CONFLICT",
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
    ) -> None:
        item = EdgeResolution(edge.id, edge.target, target_scope, activation)
        existing = self.resolutions.get(item.id)
        if existing is not None:
            if existing != item:
                raise LoopControlError(
                    "LOOP_CONTROL_CONFLICT",
                    f"Edge Resolution {item.id!r} resolved twice.",
                )
            return
        self.resolutions[item.id] = item
        self.new_resolutions.append(item)
        self.new_inputs[edge.target, target_scope] += 1
        self.targets.append((edge.target, target_scope))

    def _skip_outgoing(self, node_id: str, scope: ExecutionScope) -> None:
        for edge in self.workflow.outgoing(node_id):
            self._resolve_edge(edge, scope, False, None)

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
        occurrence_id = (node_id, scope)
        if not self.workflow.header_loops(node_id):
            arrived = (
                self.state.loop_inputs[occurrence_id] + self.new_inputs[occurrence_id]
            )
            if arrived != len(self.workflow.incoming(node_id)):
                return False
        expected = self._expected_incoming(node_id, scope)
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
        for edge_id in expected:
            key = (edge_id, scope)
            self.resolutions.pop(key, None)
            self.consumed_resolutions.append(key)
        self.new_inputs[occurrence_id] -= len(expected)
        return True

    def _finalize_boundaries(self) -> bool:
        progressed = False
        groups = sorted(
            {
                (item.loop_region_id, item.loop_scope)
                for item in self.boundaries.values()
            },
            key=lambda value: (len(value[1]), value[0]),
            reverse=True,
        )
        for region_id, loop_scope in groups:
            if loop_scope in self.closed_boundaries:
                continue
            region = self.workflow.loop(region_id)
            if self._scope_has_active_work(loop_scope):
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

    def _finalize_boundary(
        self,
        region: LoopRegionIR,
        loop_scope: ExecutionScope,
        values: tuple[LoopBoundaryResolution, ...],
    ) -> None:
        selected_back = values[0].selected
        selected_exits = [item for item in values[1:] if item.selected]
        if selected_back and selected_exits:
            raise LoopControlError(
                "LOOP_BACK_EXIT_CONFLICT",
                f"Loop {region.id!r} selected both Back and Exit Edges.",
            )
        self.closed_boundaries.append(loop_scope)
        for item in values:
            self.boundaries.pop(item.id, None)

        if selected_back:
            value = values[0]
            edge = self.workflow.edge(value.edge_id)
            target_scope = _target_scope(self.workflow, edge, value.source_scope)
            self._add_resolution(edge, target_scope, value.activation)
            return

        if selected_exits:
            close_sets = {
                self._active_exit_set(
                    self.workflow.edge(item.edge_id), item.source_scope
                )
                for item in selected_exits
            }
            if len(close_sets) != 1:
                raise LoopControlError(
                    "LOOP_CONTROL_CONFLICT",
                    f"Loop {region.id!r} selected exits that close different scopes.",
                )
        elif (
            loop_scope in self.state.activated_scopes or self.planned_active[loop_scope]
        ):
            raise LoopControlError(
                "LOOP_NO_ROUTE",
                f"Loop {region.id!r} stabilized without Back or Exit.",
            )

        siblings = self._siblings(region) if selected_exits else ()
        sibling_bodies = frozenset().union(*(sibling.node_ids for sibling in siblings))
        family = region.node_ids | sibling_bodies
        switching = any(
            self.workflow.edge(item.edge_id).target in sibling_bodies
            for item in selected_exits
        )
        for item in values[1:]:
            edge = self.workflow.edge(item.edge_id)
            if switching and not item.selected and edge.target not in family:
                # The shared Header can still return to this body. An outside
                # Join cannot use a skipped exit until the family leaves.
                continue
            if any(
                region.node_ids < owner.node_ids
                for owner in self._active_boundary_regions(edge, item.source_scope)
            ):
                # Exiting this loop can also be an exit or a back edge of an
                # enclosing loop. Only that owner can resolve its target.
                continue
            target_scope = _target_scope(self.workflow, edge, item.source_scope)
            self._add_resolution(edge, target_scope, item.activation)

        if siblings and not switching:
            for sibling in siblings:
                for edge_id in sibling.exit_edge_ids:
                    edge = self.workflow.edge(edge_id)
                    if (
                        edge.source != region.header_node_id
                        and edge.target not in family
                    ):
                        self._resolve_edge(edge, loop_scope[:-1], False, None)

    def _scope_has_active_work(self, loop_scope: ExecutionScope) -> bool:
        count = self.state.active_by_scope[loop_scope] + self.planned_active[loop_scope]
        if self.terminal_occurrence_id is not None:
            terminal_scope = self.terminal_occurrence_id[1]
            count -= terminal_scope[: len(loop_scope)] == loop_scope
        return count > 0

    def _active_boundary_regions(
        self, edge: EdgeIR, source_scope: ExecutionScope
    ) -> tuple[LoopRegionIR, ...]:
        active = {frame.loop_region_id for frame in source_scope}
        values: list[LoopRegionIR] = []
        back = self.workflow.back_loop(edge.id)
        if back is not None and back.id in active:
            values.append(back)
        for region in self.workflow.exit_loops(edge.id):
            if region.id in active and region not in values:
                values.append(region)
        return tuple(sorted(values, key=lambda item: len(item.node_ids)))

    def _expected_incoming(
        self, node_id: str, scope: ExecutionScope
    ) -> tuple[str, ...]:
        header_frames = [
            (frame, self.workflow.loop(frame.loop_region_id))
            for frame in scope
            if self.workflow.loop(frame.loop_region_id).header_node_id == node_id
        ]
        repeated = [item for item in header_frames if item[0].iteration > 1]
        if repeated:
            return (repeated[-1][1].back_edge_id,)
        if header_frames:
            return header_frames[0][1].entry_edge_ids
        header_regions = self.workflow.header_loops(node_id)
        if header_regions:
            back_ids = {region.back_edge_id for region in header_regions}
            return tuple(
                edge.id
                for edge in self.workflow.incoming(node_id)
                if edge.id not in back_ids
            )
        return tuple(edge.id for edge in self.workflow.incoming(node_id))

    def _active_exit_set(
        self, edge: EdgeIR, source_scope: ExecutionScope
    ) -> tuple[str, ...]:
        return tuple(
            frame.loop_region_id
            for frame in source_scope
            if edge.target not in self.workflow.loop(frame.loop_region_id).node_ids
        )

    @staticmethod
    def _region_scope(scope: ExecutionScope, region_id: str) -> ExecutionScope | None:
        index = _scope_index(scope, region_id)
        return scope[: index + 1] if index is not None else None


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
            raise LoopControlError(
                "LOOP_CONTROL_CONFLICT",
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
