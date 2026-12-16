"""JSON-compatible static descriptions and query views extracted from compiled WorkflowIR."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast

from autoagent.core import (
    ContractError,
    FailurePolicy,
    UserEventPhase,
    WorkflowGroupIR,
    WorkflowIR,
)

from ._schema import (
    callable_name,
    exact_str,
    extract_json_schema,
    format_type,
    freeze_json,
    same_annotation,
    thaw_json,
    wrap_array_schema,
)

if TYPE_CHECKING:
    from autoagent.core.compiler.ir import LoopRegionIR, NodeIR

StreamKind = Literal["sync", "async"]
EntryInputMode = Literal["none", "contract", "map", "unconstrained"]

_FAILURE_POLICIES: tuple[FailurePolicy, ...] = (
    "fail_fast",
    "continue_running_node",
    "continue_running_branch",
)
_USER_EVENT_PHASES: tuple[UserEventPhase, ...] = (
    "chunk",
    "call_output",
    "node_output",
    "suspended",
    "responded",
    "error",
)


@dataclass(frozen=True, slots=True)
class TypeDescription:
    """Readable type annotation display and optional JSON Schema."""

    display: str
    json_schema: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "display", exact_str(self.display))
        if self.json_schema is not None:
            object.__setattr__(self, "json_schema", freeze_json(self.json_schema))

    def to_dict(self) -> dict[str, Any]:
        return {
            "display": self.display,
            "json_schema": thaw_json(self.json_schema),
        }


def extract_type_description(annotation: Any) -> TypeDescription:
    """Build a detached TypeDescription from a Python annotation."""
    return TypeDescription(
        display=format_type(annotation),
        json_schema=extract_json_schema(annotation),
    )


@dataclass(frozen=True, slots=True)
class HookMetadata:
    """Presence and readable name of a configured hook, mapper, or reducer."""

    name: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", exact_str(self.name))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name}


@dataclass(frozen=True, slots=True)
class EntryHandlerMetadata:
    """Static description of an operator's entry handler."""

    name: str
    is_async: bool
    stream_kind: StreamKind | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", exact_str(self.name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "is_async": self.is_async,
            "stream_kind": self.stream_kind,
        }


@dataclass(frozen=True, slots=True)
class ContinuationMetadata:
    """Static description of an operator's continuation handler."""

    name: str
    inputs: tuple[str, ...]
    is_async: bool
    stream_kind: StreamKind | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", exact_str(self.name))
        object.__setattr__(
            self, "inputs", tuple(exact_str(item) for item in self.inputs)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "inputs": list(self.inputs),
            "is_async": self.is_async,
            "stream_kind": self.stream_kind,
        }


@dataclass(frozen=True, slots=True)
class OperatorContractMetadata:
    """Static description of an OperatorContract."""

    input: TypeDescription | None
    output: TypeDescription
    chunk: TypeDescription | None = None

    @property
    def accepts_input(self) -> bool:
        return self.input is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepts_input": self.accepts_input,
            "input": None if self.input is None else self.input.to_dict(),
            "output": self.output.to_dict(),
            "chunk": None if self.chunk is None else self.chunk.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class MapMetadata:
    """Static Map concurrency and optional aggregation hook metadata."""

    max_concurrency: int
    aggregate: HookMetadata | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_concurrency": self.max_concurrency,
            "aggregate": None if self.aggregate is None else self.aggregate.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class StreamMetadata:
    """Static Stream reducer metadata."""

    reducer: HookMetadata

    def to_dict(self) -> dict[str, Any]:
        return {"reducer": self.reducer.to_dict()}


@dataclass(frozen=True, slots=True)
class RetryMetadata:
    """Static RetryPolicy configuration metadata."""

    max_attempts: int
    backoff_seconds: float
    retry_on: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "retry_on", tuple(exact_str(item) for item in self.retry_on)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "backoff_seconds": self.backoff_seconds,
            "retry_on": list(self.retry_on),
        }


@dataclass(frozen=True, slots=True)
class TimeoutMetadata:
    """Static TimeoutPolicy configuration metadata."""

    seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {"seconds": self.seconds}


@dataclass(frozen=True, slots=True)
class UserEventsMetadata:
    """Configured UserEvent trigger phases and their mapper names."""

    phases: tuple[UserEventPhase, ...]
    mappers: Mapping[UserEventPhase, HookMetadata]

    def __post_init__(self) -> None:
        if not isinstance(self.mappers, MappingProxyType):
            object.__setattr__(self, "mappers", MappingProxyType(dict(self.mappers)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "phases": list(self.phases),
            "mappers": {phase: hook.to_dict() for phase, hook in self.mappers.items()},
        }


@dataclass(frozen=True, slots=True)
class NodeMetadata:
    """Compiled Node definition metadata without duplicated stage schemas."""

    id: str
    operator_id: str
    entry: EntryHandlerMetadata
    contract: OperatorContractMetadata
    continuations: tuple[ContinuationMetadata, ...] = ()
    unit_output: TypeDescription | None = None
    output: TypeDescription | None = None
    input_mapping: HookMetadata | None = None
    output_binding: HookMetadata | None = None
    map: MapMetadata | None = None
    stream: StreamMetadata | None = None
    retry: RetryMetadata | None = None
    timeout: TimeoutMetadata | None = None
    user_events: UserEventsMetadata | None = None

    @property
    def accepts_input(self) -> bool:
        return self.contract.accepts_input

    @property
    def is_streaming(self) -> bool:
        return self.entry.stream_kind is not None or any(
            item.stream_kind is not None for item in self.continuations
        )

    @property
    def is_mapped(self) -> bool:
        return self.map is not None

    @property
    def resolved_unit_output(self) -> TypeDescription:
        return (
            self.unit_output if self.unit_output is not None else self.contract.output
        )

    @property
    def resolved_output(self) -> TypeDescription:
        return self.output if self.output is not None else self.resolved_unit_output

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operator_id": self.operator_id,
            "entry": self.entry.to_dict(),
            "contract": self.contract.to_dict(),
            "continuations": [item.to_dict() for item in self.continuations],
            "unit_output": (
                None if self.unit_output is None else self.unit_output.to_dict()
            ),
            "output": None if self.output is None else self.output.to_dict(),
            "input_mapping": (
                None if self.input_mapping is None else self.input_mapping.to_dict()
            ),
            "output_binding": (
                None if self.output_binding is None else self.output_binding.to_dict()
            ),
            "map": None if self.map is None else self.map.to_dict(),
            "stream": None if self.stream is None else self.stream.to_dict(),
            "retry": None if self.retry is None else self.retry.to_dict(),
            "timeout": None if self.timeout is None else self.timeout.to_dict(),
            "user_events": (
                None if self.user_events is None else self.user_events.to_dict()
            ),
        }


@dataclass(frozen=True, slots=True)
class EdgeMetadata:
    """Compiled Edge definition metadata."""

    id: str
    source: str
    target: str
    condition: HookMetadata | None = None
    is_control_edge: bool = False

    @property
    def is_conditional(self) -> bool:
        return self.condition is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "condition": None if self.condition is None else self.condition.to_dict(),
            "is_control_edge": self.is_control_edge,
        }


@dataclass(frozen=True, slots=True)
class LoopRegionMetadata:
    """Compiled LoopRegion structural metadata."""

    id: str
    header_node_id: str
    node_ids: tuple[str, ...]
    entry_edge_ids: tuple[str, ...]
    back_edge_id: str
    exit_edge_ids: tuple[str, ...]
    parent_loop_region_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "header_node_id": self.header_node_id,
            "node_ids": list(self.node_ids),
            "entry_edge_ids": list(self.entry_edge_ids),
            "back_edge_id": self.back_edge_id,
            "exit_edge_ids": list(self.exit_edge_ids),
            "parent_loop_region_id": self.parent_loop_region_id,
        }


@dataclass(frozen=True, slots=True)
class WorkflowGroupMetadata:
    """Static SubWorkflow placement group projected directly from WorkflowIR.groups."""

    id: str
    parent_group_id: str | None
    label: str
    workflow_id: str
    workflow_version: str
    node_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_group_id": self.parent_group_id,
            "label": self.label,
            "workflow_id": self.workflow_id,
            "workflow_version": self.workflow_version,
            "node_ids": list(self.node_ids),
        }


@dataclass(frozen=True, slots=True)
class EntryInputSchema:
    """Invocation input contract description for a specific structural entry node."""

    entry_node_id: str
    accepts_input: bool
    mode: EntryInputMode
    type_description: str | None = None
    json_schema: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "entry_node_id", exact_str(self.entry_node_id))
        if self.type_description is not None:
            object.__setattr__(
                self, "type_description", exact_str(self.type_description)
            )
        if self.json_schema is not None:
            object.__setattr__(self, "json_schema", freeze_json(self.json_schema))

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_node_id": self.entry_node_id,
            "accepts_input": self.accepts_input,
            "mode": self.mode,
            "type_description": self.type_description,
            "json_schema": thaw_json(self.json_schema),
        }


@dataclass(frozen=True, slots=True)
class WorkflowSummary:
    """Lightweight summary view derived from WorkflowMetadata."""

    workflow_id: str
    version: str
    failure_policy: FailurePolicy
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    node_count: int
    edge_count: int
    loop_count: int
    group_count: int
    runnable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "failure_policy": self.failure_policy,
            "entry_node_ids": list(self.entry_node_ids),
            "exit_node_ids": list(self.exit_node_ids),
            "node_count": self.node_count,
            "edge_count": self.edge_count,
            "loop_count": self.loop_count,
            "group_count": self.group_count,
            "runnable": self.runnable,
        }


@dataclass(frozen=True, slots=True)
class GraphNode:
    """Lightweight node projection for Graph rendering without heavy schemas."""

    id: str
    operator_id: str
    is_async: bool
    is_streaming: bool
    is_mapped: bool
    has_continuations: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operator_id": self.operator_id,
            "is_async": self.is_async,
            "is_streaming": self.is_streaming,
            "is_mapped": self.is_mapped,
            "has_continuations": self.has_continuations,
        }


@dataclass(frozen=True, slots=True)
class GraphEdge:
    """Lightweight edge projection for Graph rendering."""

    id: str
    source: str
    target: str
    is_conditional: bool
    is_control_edge: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "is_conditional": self.is_conditional,
            "is_control_edge": self.is_control_edge,
        }


@dataclass(frozen=True, slots=True)
class WorkflowGraph:
    """Lightweight Graph topology view derived from WorkflowMetadata."""

    workflow_id: str
    version: str
    failure_policy: FailurePolicy
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    loop_regions: tuple[LoopRegionMetadata, ...]
    groups: tuple[WorkflowGroupMetadata, ...]
    runnable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "failure_policy": self.failure_policy,
            "entry_node_ids": list(self.entry_node_ids),
            "exit_node_ids": list(self.exit_node_ids),
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "loop_regions": [region.to_dict() for region in self.loop_regions],
            "groups": [group.to_dict() for group in self.groups],
            "runnable": self.runnable,
        }


@dataclass(frozen=True, slots=True)
class WorkflowMetadata:
    """Single logical static definition metadata of a compiled Workflow."""

    workflow_id: str
    version: str
    failure_policy: FailurePolicy
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    nodes: tuple[NodeMetadata, ...]
    edges: tuple[EdgeMetadata, ...]
    loop_regions: tuple[LoopRegionMetadata, ...] = ()
    groups: tuple[WorkflowGroupMetadata, ...] = ()

    @classmethod
    def from_ir(cls, ir: WorkflowIR) -> WorkflowMetadata:
        """Extract detached, JSON-compatible WorkflowMetadata from a WorkflowIR."""
        return extract_workflow_metadata(ir)

    def to_summary(self, *, runnable: bool = False) -> WorkflowSummary:
        """Project a lightweight WorkflowSummary view."""
        return WorkflowSummary(
            workflow_id=self.workflow_id,
            version=self.version,
            failure_policy=self.failure_policy,
            entry_node_ids=self.entry_node_ids,
            exit_node_ids=self.exit_node_ids,
            node_count=len(self.nodes),
            edge_count=len(self.edges),
            loop_count=len(self.loop_regions),
            group_count=len(self.groups),
            runnable=runnable,
        )

    def to_graph(self, *, runnable: bool = False) -> WorkflowGraph:
        """Project a lightweight WorkflowGraph view without detailed schemas or hooks."""
        return WorkflowGraph(
            workflow_id=self.workflow_id,
            version=self.version,
            failure_policy=self.failure_policy,
            entry_node_ids=self.entry_node_ids,
            exit_node_ids=self.exit_node_ids,
            nodes=tuple(
                GraphNode(
                    id=node.id,
                    operator_id=node.operator_id,
                    is_async=node.entry.is_async,
                    is_streaming=node.is_streaming,
                    is_mapped=node.is_mapped,
                    has_continuations=bool(node.continuations),
                )
                for node in self.nodes
            ),
            edges=tuple(
                GraphEdge(
                    id=edge.id,
                    source=edge.source,
                    target=edge.target,
                    is_conditional=edge.is_conditional,
                    is_control_edge=edge.is_control_edge,
                )
                for edge in self.edges
            ),
            loop_regions=self.loop_regions,
            groups=self.groups,
            runnable=runnable,
        )

    def get_node(self, node_id: str) -> NodeMetadata:
        """Return detailed NodeMetadata by compiled node ID."""
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(
            f"Unknown node ID {node_id!r} in workflow {self.workflow_id!r} version {self.version!r}."
        )

    def get_edge(self, edge_id: str) -> EdgeMetadata:
        """Return detailed EdgeMetadata by compiled edge ID."""
        for edge in self.edges:
            if edge.id == edge_id:
                return edge
        raise KeyError(
            f"Unknown edge ID {edge_id!r} in workflow {self.workflow_id!r} version {self.version!r}."
        )

    def get_group(self, group_id: str) -> WorkflowGroupMetadata:
        """Return WorkflowGroupMetadata by opaque placement group ID."""
        for group in self.groups:
            if group.id == group_id:
                return group
        raise KeyError(
            f"Unknown group ID {group_id!r} in workflow {self.workflow_id!r} version {self.version!r}."
        )

    def get_loop(self, loop_id: str) -> LoopRegionMetadata:
        """Return LoopRegionMetadata by loop region ID."""
        for region in self.loop_regions:
            if region.id == loop_id:
                return region
        raise KeyError(
            f"Unknown loop region ID {loop_id!r} in workflow {self.workflow_id!r} version {self.version!r}."
        )

    def get_entry_input_schema(
        self, entry_node_id: str | None = None
    ) -> EntryInputSchema:
        """Derive EntryInputSchema for a selected or unique structural entry node."""
        if entry_node_id is None:
            if len(self.entry_node_ids) != 1:
                raise ValueError(
                    "A workflow with multiple entries requires an explicit entry_node_id."
                )
            selected_id = self.entry_node_ids[0]
        else:
            if entry_node_id not in self.entry_node_ids:
                raise ValueError(f"{entry_node_id!r} is not a structural entry.")
            selected_id = entry_node_id
        return _entry_schema_from_node(self.get_node(selected_id))

    def get_entry_input_schemas(self) -> tuple[EntryInputSchema, ...]:
        """Derive EntryInputSchema for all structural entry nodes in declaration order."""
        node_by_id = {node.id: node for node in self.nodes}
        return tuple(
            _entry_schema_from_node(node_by_id[entry_id])
            for entry_id in self.entry_node_ids
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "failure_policy": self.failure_policy,
            "entry_node_ids": list(self.entry_node_ids),
            "exit_node_ids": list(self.exit_node_ids),
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "loop_regions": [region.to_dict() for region in self.loop_regions],
            "groups": [group.to_dict() for group in self.groups],
        }


def extract_workflow_metadata(ir: WorkflowIR) -> WorkflowMetadata:
    """Extract complete, detached WorkflowMetadata from a public Core WorkflowIR."""
    if not isinstance(ir, WorkflowIR):
        raise TypeError("Expected WorkflowIR.")
    if not isinstance(ir.workflow_id, str) or not ir.workflow_id.strip():
        raise ValueError("Workflow ID must be a non-empty string.")
    if type(ir.version) is not str or not ir.version.strip():
        raise ValueError("Workflow version must be a non-empty string.")
    if ir.failure_policy not in _FAILURE_POLICIES:
        raise ValueError(f"Unknown Workflow failure policy {ir.failure_policy!r}.")

    nodes = tuple(_extract_node_metadata(node) for node in ir.nodes)
    ordered_node_ids = tuple(node.id for node in nodes)
    known_nodes = set(ordered_node_ids)

    entry_node_ids = tuple(exact_str(node_id) for node_id in ir.entry_node_ids)
    exit_node_ids = tuple(exact_str(node_id) for node_id in ir.exit_node_ids)
    if not entry_node_ids or any(
        node_id not in known_nodes for node_id in entry_node_ids
    ):
        raise ValueError("WorkflowIR entry_node_ids must reference compiled nodes.")
    if not exit_node_ids or any(
        node_id not in known_nodes for node_id in exit_node_ids
    ):
        raise ValueError("WorkflowIR exit_node_ids must reference compiled nodes.")

    control_edges = ir.control_edges
    edges = tuple(
        EdgeMetadata(
            id=exact_str(edge.id),
            source=exact_str(edge.source),
            target=exact_str(edge.target),
            condition=(
                None
                if edge.condition is None
                else HookMetadata(name=callable_name(edge.condition))
            ),
            is_control_edge=edge.id in control_edges,
        )
        for edge in ir.edges
    )

    loop_regions = tuple(
        _extract_loop_metadata(region, ordered_node_ids) for region in ir.loop_regions
    )
    groups = tuple(_extract_group_metadata(group) for group in ir.groups)

    return WorkflowMetadata(
        workflow_id=exact_str(ir.workflow_id),
        version=exact_str(ir.version),
        failure_policy=cast(FailurePolicy, exact_str(ir.failure_policy)),
        entry_node_ids=entry_node_ids,
        exit_node_ids=exit_node_ids,
        nodes=nodes,
        edges=edges,
        loop_regions=loop_regions,
        groups=groups,
    )


def _extract_node_metadata(node: NodeIR) -> NodeMetadata:
    if bool(node.entry.inputs) != node.contract.accepts_input:
        raise ContractError("Node contract does not match entry handler arity.")

    contract = OperatorContractMetadata(
        input=(
            None
            if not node.contract.accepts_input
            else extract_type_description(node.contract.input)
        ),
        output=extract_type_description(node.contract.output),
        chunk=(
            None
            if node.contract.chunk is None
            else extract_type_description(node.contract.chunk)
        ),
    )

    unit_output = (
        None
        if same_annotation(node.unit_output_type, node.contract.output)
        else extract_type_description(node.unit_output_type)
    )
    output = (
        None
        if same_annotation(node.output_type, node.unit_output_type)
        else extract_type_description(node.output_type)
    )

    entry = EntryHandlerMetadata(
        name=callable_name(node.entry.handler),
        is_async=bool(node.entry.is_async),
        stream_kind=_normalize_stream_kind(node.entry.stream_kind),
    )
    continuations = tuple(
        ContinuationMetadata(
            name=exact_str(name),
            inputs=tuple(format_type(param) for param in handler_ir.inputs),
            is_async=bool(handler_ir.is_async),
            stream_kind=_normalize_stream_kind(handler_ir.stream_kind),
        )
        for name, handler_ir in node.continuations.items()
    )

    definition = node.definition
    input_mapping = (
        None
        if definition.input_mapping is None
        else HookMetadata(name=callable_name(definition.input_mapping))
    )
    output_binding = (
        None
        if definition.output_binding is None
        else HookMetadata(name=callable_name(definition.output_binding))
    )
    map_meta = (
        None
        if definition.map is None
        else MapMetadata(
            max_concurrency=int(definition.map.max_concurrency),
            aggregate=(
                None
                if definition.map.aggregate is None
                else HookMetadata(name=callable_name(definition.map.aggregate))
            ),
        )
    )
    stream_meta = (
        None
        if definition.stream is None
        else StreamMetadata(
            reducer=HookMetadata(name=callable_name(definition.stream.reducer))
        )
    )
    retry_meta = (
        None
        if definition.retry is None
        else RetryMetadata(
            max_attempts=int(definition.retry.max_attempts),
            backoff_seconds=float(definition.retry.backoff_seconds),
            retry_on=tuple(format_type(exc) for exc in definition.retry.retry_on),
        )
    )
    timeout_meta = (
        None
        if definition.timeout is None
        else TimeoutMetadata(seconds=float(definition.timeout.seconds))
    )

    user_events_source = (
        node.user_events if node.user_events is not None else definition.user_events
    )
    user_events_meta = _extract_user_events_metadata(user_events_source)

    return NodeMetadata(
        id=exact_str(node.id),
        operator_id=exact_str(definition.operator.id),
        entry=entry,
        contract=contract,
        continuations=continuations,
        unit_output=unit_output,
        output=output,
        input_mapping=input_mapping,
        output_binding=output_binding,
        map=map_meta,
        stream=stream_meta,
        retry=retry_meta,
        timeout=timeout_meta,
        user_events=user_events_meta,
    )


def _normalize_stream_kind(kind: StreamKind | None) -> StreamKind | None:
    if kind is None:
        return None
    if kind not in ("sync", "async"):
        raise ValueError(f"Unknown stream_kind {kind!r}.")
    return cast(StreamKind, exact_str(kind))


def _extract_user_events_metadata(source: Any) -> UserEventsMetadata | None:
    if source is None:
        return None
    phases: list[UserEventPhase] = []
    mappers: dict[UserEventPhase, HookMetadata] = {}
    for phase in _USER_EVENT_PHASES:
        mapper = getattr(source, phase, None)
        if mapper is not None:
            phases.append(phase)
            mappers[phase] = HookMetadata(name=callable_name(mapper))
    if not phases:
        return None
    return UserEventsMetadata(
        phases=tuple(phases),
        mappers=MappingProxyType(mappers),
    )


def _extract_loop_metadata(
    region: LoopRegionIR, ordered_node_ids: tuple[str, ...]
) -> LoopRegionMetadata:
    ordered = [node_id for node_id in ordered_node_ids if node_id in region.node_ids]
    if len(ordered) != len(region.node_ids):
        seen = set(ordered)
        ordered.extend(
            sorted(exact_str(item) for item in region.node_ids if item not in seen)
        )
    return LoopRegionMetadata(
        id=exact_str(region.id),
        header_node_id=exact_str(region.header_node_id),
        node_ids=tuple(ordered),
        entry_edge_ids=tuple(exact_str(edge_id) for edge_id in region.entry_edge_ids),
        back_edge_id=exact_str(region.back_edge_id),
        exit_edge_ids=tuple(exact_str(edge_id) for edge_id in region.exit_edge_ids),
        parent_loop_region_id=(
            None
            if region.parent_loop_region_id is None
            else exact_str(region.parent_loop_region_id)
        ),
    )


def _descriptive_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        try:
            return freeze_json(value)
        except (TypeError, ValueError):
            return exact_str(repr(value))
    if isinstance(value, type):
        return format_type(value)
    return exact_str(repr(value))


def _extract_group_metadata(group: WorkflowGroupIR) -> WorkflowGroupMetadata:
    return WorkflowGroupMetadata(
        id=exact_str(group.id),
        parent_group_id=(
            None if group.parent_group_id is None else exact_str(group.parent_group_id)
        ),
        label=exact_str(group.label),
        workflow_id=_descriptive_value(group.workflow_id),
        workflow_version=_descriptive_value(group.workflow_version),
        node_ids=tuple(exact_str(node_id) for node_id in group.node_ids),
    )


def _entry_schema_from_node(node: NodeMetadata) -> EntryInputSchema:
    contract_input = node.contract.input
    if contract_input is None:
        return EntryInputSchema(
            entry_node_id=node.id,
            accepts_input=False,
            mode="none",
            type_description=None,
            json_schema=None,
        )
    if node.input_mapping is not None:
        return EntryInputSchema(
            entry_node_id=node.id,
            accepts_input=True,
            mode="unconstrained",
            type_description=None,
            json_schema=None,
        )
    if node.map is not None:
        return EntryInputSchema(
            entry_node_id=node.id,
            accepts_input=True,
            mode="map",
            type_description=f"list[{contract_input.display}]",
            json_schema=wrap_array_schema(contract_input.json_schema),
        )
    return EntryInputSchema(
        entry_node_id=node.id,
        accepts_input=True,
        mode="contract",
        type_description=contract_input.display,
        json_schema=contract_input.json_schema,
    )
