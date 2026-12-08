"""Read-only indices shared by all invocations of a compiled workflow."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from ..contract import OperatorContract, ValueContract
from ..user_events import UserEventMapper, UserEventPhase
from ..workflow import Edge, FailurePolicy, Node

StreamKind = Literal["sync", "async"]
EdgeIR = Edge


@dataclass(frozen=True, slots=True)
class HandlerIR:
    handler: Callable[..., Any]
    is_async: bool
    stream_kind: StreamKind | None
    inputs: tuple[ValueContract, ...] = ()


@dataclass(frozen=True, slots=True)
class NodeIR:
    definition: Node
    contract: OperatorContract
    unit_output_contract: ValueContract
    output_contract: ValueContract
    entry: HandlerIR
    continuations: Mapping[str, HandlerIR]
    user_events: Mapping[UserEventPhase, UserEventMapper] | None = None

    @property
    def id(self) -> str:
        return self.definition.id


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
class WorkflowIR:
    workflow_id: str
    nodes: tuple[NodeIR, ...]
    edges: tuple[EdgeIR, ...]
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    loop_regions: tuple[LoopRegionIR, ...] = ()
    failure_policy: FailurePolicy = "fail_fast"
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
    _shared_input_edges: frozenset[str] = field(init=False, repr=False, compare=False)
    control_edges: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        nodes = {node.id: node for node in self.nodes}
        incoming: defaultdict[str, list[EdgeIR]] = defaultdict(list)
        outgoing: defaultdict[str, list[EdgeIR]] = defaultdict(list)
        containing: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        headers: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        exiting: defaultdict[str, list[LoopRegionIR]] = defaultdict(list)
        shared_input_edges = set()
        control_edges = set()
        for edge in self.edges:
            incoming[edge.target].append(edge)
            outgoing[edge.source].append(edge)
            target = nodes[edge.target]
            if not target.contract.accepts_input:
                control_edges.add(edge.id)
            elif target.definition.input_mapping is None:
                expected = target.contract.input.annotation
                if target.definition.map is not None:
                    expected = list[expected]
                if expected == nodes[edge.source].output_contract.annotation:
                    shared_input_edges.add(edge.id)
        object.__setattr__(self, "_shared_input_edges", frozenset(shared_input_edges))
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

    def shares_validated_input(self, edge_id: str) -> bool:
        """Whether the source snapshot has the exact destination contract."""
        return edge_id in self._shared_input_edges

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
