"""Read-only indices shared by all invocations of a compiled workflow."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from ..contract import OperatorContract
from ..user_events import UserEvents
from ..workflow import Edge, FailurePolicy, Node

StreamKind = Literal["sync", "async"]
EdgeIR = Edge


@dataclass(frozen=True, slots=True)
class HandlerIR:
    handler: Callable[..., Any]
    is_async: bool
    stream_kind: StreamKind | None
    inputs: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class NodeIR:
    definition: Node
    contract: OperatorContract
    unit_output_type: Any
    output_type: Any
    entry: HandlerIR
    continuations: Mapping[str, HandlerIR]
    user_events: UserEvents | None = None
    _incoming_edge_ids: Mapping[str, str] | None = field(default=None, repr=False)

    @property
    def id(self) -> str:
        return self.definition.id

    @property
    def accepts_input(self) -> bool:
        return bool(self.entry.inputs)

    @property
    def is_streaming(self) -> bool:
        return self.entry.stream_kind is not None or any(
            handler.stream_kind is not None for handler in self.continuations.values()
        )


@dataclass(frozen=True, slots=True)
class LoopRegionIR:
    id: str
    header_node_id: str
    node_ids: frozenset[str]
    entry_edge_ids: tuple[str, ...]
    back_edge_id: str
    exit_edge_ids: tuple[str, ...]
    parent_loop_region_id: str | None = None

    @property
    def back_edge_ids(self) -> tuple[str, ...]:
        return (self.back_edge_id,)


@dataclass(frozen=True, slots=True)
class WorkflowGroupIR:
    """One retained SubWorkflow placement and its direct executable nodes."""

    id: str
    parent_group_id: str | None
    label: str
    workflow_id: str
    workflow_version: str
    node_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkflowIR:
    workflow_id: str
    nodes: tuple[NodeIR, ...]
    edges: tuple[EdgeIR, ...]
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    loop_regions: tuple[LoopRegionIR, ...] = ()
    failure_policy: FailurePolicy = "fail_fast"
    version: str = "1"
    _condition_sources: Mapping[str, str] | None = field(default=None, repr=False)
    groups: tuple[WorkflowGroupIR, ...] = ()
    _nodes: Mapping[str, NodeIR] = field(init=False, repr=False, compare=False)
    _edges: Mapping[str, EdgeIR] = field(init=False, repr=False, compare=False)
    _incoming: Mapping[str, tuple[EdgeIR, ...]] = field(
        init=False, repr=False, compare=False
    )
    _outgoing: Mapping[str, tuple[EdgeIR, ...]] = field(
        init=False, repr=False, compare=False
    )
    _loops: Mapping[str, LoopRegionIR] = field(init=False, repr=False, compare=False)
    _containing: Mapping[str, tuple[LoopRegionIR, ...]] = field(
        init=False, repr=False, compare=False
    )
    _headers: Mapping[str, tuple[LoopRegionIR, ...]] = field(
        init=False, repr=False, compare=False
    )
    _back: Mapping[str, LoopRegionIR] = field(init=False, repr=False, compare=False)
    _exiting: Mapping[str, tuple[LoopRegionIR, ...]] = field(
        init=False, repr=False, compare=False
    )
    control_edges: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        nodes = {node.id: node for node in self.nodes}
        incoming: defaultdict[str, list[EdgeIR]] = defaultdict(list)
        outgoing: defaultdict[str, list[EdgeIR]] = defaultdict(list)
        containing: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        headers: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        exiting: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        control_edges = set()
        for edge in self.edges:
            incoming[edge.target].append(edge)
            outgoing[edge.source].append(edge)
            if not nodes[edge.target].accepts_input:
                control_edges.add(edge.id)
        object.__setattr__(self, "control_edges", frozenset(control_edges))
        for region in sorted(
            self.loop_regions, key=lambda region: (-len(region.node_ids), region.id)
        ):
            headers[region.header_node_id].append(region)
            for node_id in region.node_ids:
                containing[node_id].append(region)
            for edge_id in region.exit_edge_ids:
                exiting[edge_id].append(region)
        object.__setattr__(self, "_nodes", MappingProxyType(nodes))
        object.__setattr__(
            self, "_edges", MappingProxyType({edge.id: edge for edge in self.edges})
        )
        object.__setattr__(
            self,
            "_loops",
            MappingProxyType({loop.id: loop for loop in self.loop_regions}),
        )
        object.__setattr__(
            self,
            "_back",
            MappingProxyType({loop.back_edge_id: loop for loop in self.loop_regions}),
        )
        for name, groups in (
            ("_incoming", incoming),
            ("_outgoing", outgoing),
            ("_containing", containing),
            ("_headers", headers),
            ("_exiting", exiting),
        ):
            object.__setattr__(
                self,
                name,
                MappingProxyType({key: tuple(items) for key, items in groups.items()}),
            )

    def node(self, node_id: str) -> NodeIR:
        return self._nodes[node_id]

    def edge(self, edge_id: str) -> EdgeIR:
        return self._edges[edge_id]

    def incoming(self, node_id: str) -> tuple[EdgeIR, ...]:
        return self._incoming.get(node_id, ())

    def outgoing(self, node_id: str) -> tuple[EdgeIR, ...]:
        return self._outgoing.get(node_id, ())

    def loop(self, loop_id: str) -> LoopRegionIR:
        return self._loops[loop_id]

    def containing_loops(self, node_id: str) -> tuple[LoopRegionIR, ...]:
        return self._containing.get(node_id, ())

    def header_loops(self, node_id: str) -> tuple[LoopRegionIR, ...]:
        return self._headers.get(node_id, ())

    def back_loop(self, edge_id: str) -> LoopRegionIR | None:
        return self._back.get(edge_id)

    def exit_loops(self, edge_id: str) -> tuple[LoopRegionIR, ...]:
        return self._exiting.get(edge_id, ())
