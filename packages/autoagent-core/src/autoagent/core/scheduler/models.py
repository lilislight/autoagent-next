"""Scheduler plans and scoped identities shared with invocation state."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LoopIteration:
    loop_region_id: str
    iteration: int


ExecutionScope = tuple[LoopIteration, ...]
OccurrenceKey = tuple[str, ExecutionScope]
ResolutionKey = tuple[str, ExecutionScope]
BoundaryKey = tuple[str, ExecutionScope, str]


@dataclass(frozen=True, slots=True)
class Activation:
    edge_id: str
    source_occurrence_id: OccurrenceKey


@dataclass(frozen=True, slots=True)
class EdgeResolution:
    edge_id: str
    target_node_id: str
    target_scope: ExecutionScope
    activation: Activation | None
    failed: bool = False

    @property
    def selected(self) -> bool:
        return self.activation is not None

    @property
    def id(self) -> ResolutionKey:
        return (self.edge_id, self.target_scope)


@dataclass(frozen=True, slots=True)
class LoopBoundaryResolution:
    loop_region_id: str
    loop_scope: ExecutionScope
    edge_id: str
    activation: Activation | None

    @property
    def selected(self) -> bool:
        return self.activation is not None

    @property
    def id(self) -> BoundaryKey:
        return (self.loop_region_id, self.loop_scope, self.edge_id)


@dataclass(frozen=True, slots=True)
class OccurrencePlan:
    node_id: str
    scope: ExecutionScope = ()
    resolution_ids: tuple[ResolutionKey, ...] = ()

    @property
    def id(self) -> OccurrenceKey:
        return (self.node_id, self.scope)


@dataclass(frozen=True, slots=True)
class FailedScopeChoices:
    edge_ids: frozenset[str]
    condition_failed: bool


@dataclass(frozen=True, slots=True)
class FailureDelta:
    failed: tuple[OccurrencePlan, ...] = ()
    failed_scopes: tuple[ExecutionScope, ...] = ()
    discarded_boundary_ids: tuple[BoundaryKey, ...] = ()
    dag_failed_inputs: tuple[tuple[str, int], ...] = ()
    loop_failed_entries: tuple[tuple[OccurrenceKey, frozenset[str]], ...] = ()
    failed_scope_choices: tuple[tuple[ExecutionScope, FailedScopeChoices], ...] = ()


@dataclass(frozen=True, slots=True)
class SchedulerDelta:
    resolutions: tuple[EdgeResolution, ...] = ()
    boundary_resolutions: tuple[LoopBoundaryResolution, ...] = ()
    closed_boundaries: tuple[ExecutionScope, ...] = ()
    consumed_resolution_ids: tuple[ResolutionKey, ...] = ()
    ready: tuple[OccurrencePlan, ...] = ()
    skipped: tuple[OccurrencePlan, ...] = ()
    revived: tuple[OccurrencePlan, ...] = ()
    failure: FailureDelta | None = None
