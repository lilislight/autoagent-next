"""Resolve static Workflow references before compiling the execution graph."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from ..errors import WorkflowCompileError
from ..workflow import Edge, Node, SubWorkflow, Workflow
from .ir import WorkflowGroupIR


@dataclass(frozen=True, slots=True)
class _AuthoredEdge:
    edge: Edge
    local_id: str
    local_source: str
    invalid_source: bool = False
    invalid_target: bool = False


@dataclass(slots=True)
class _Frame:
    workflow: Workflow
    prefix: str
    placement: SubWorkflow | None
    definitions: Iterator[Node | SubWorkflow]
    group_id: str | None = None
    declared: set[str] = field(default_factory=set)
    endpoints: dict[str, tuple[str, str]] = field(default_factory=dict)
    nodes: list[tuple[Node, str | None]] = field(default_factory=list)
    edges: list[_AuthoredEdge] = field(default_factory=list)


def expand(
    workflow: Workflow, nodes: tuple[Node | SubWorkflow, ...], edges: tuple[Edge, ...]
) -> tuple[
    tuple[Node, ...],
    tuple[Edge, ...],
    dict[str, str],
    dict[str, str],
    tuple[WorkflowGroupIR, ...],
]:
    """Flatten in declaration order, retaining Hook identities and placement ownership."""
    placements: list[tuple[str, str | None, SubWorkflow]] = []
    root = _Frame(workflow, "", None, iter(nodes))
    stack = [root]
    ancestors = {id(workflow)}
    while stack:
        frame = stack[-1]
        for node in frame.definitions:
            identifier(node.id, "Node")
            _require_unique(frame.declared, node.id, "Node")
            node_id = frame.prefix + node.id
            if isinstance(node, SubWorkflow):
                child = node.workflow
                if not isinstance(child, Workflow):
                    raise WorkflowCompileError(
                        f"SubWorkflow {node_id!r} must reference a Workflow.",
                        code="SUBWORKFLOW_INVALID",
                    )
                if id(child) in ancestors:
                    raise WorkflowCompileError(
                        f"Recursive Workflow reference at {node_id!r}.",
                        code="SUBWORKFLOW_RECURSION",
                    )
                ancestors.add(id(child))
                # Length-prefixed segments keep arbitrary labels unambiguous.
                segment = f"{len(node.id)}:" + node.id
                group_id = (frame.group_id or "") + segment
                placements.append((group_id, frame.group_id, node))
                stack.append(
                    _Frame(child, node_id + "/", node, iter(child.nodes), group_id)
                )
                break
            else:
                resolved = replace(node, id=node_id) if frame.prefix else node
                frame.nodes.append((resolved, frame.group_id))
                frame.endpoints[node.id] = (node_id, node_id)
        else:
            stack.pop()
            ancestors.remove(id(frame.workflow))
            node_ids = _add_edges(frame, frame.workflow.edges if stack else edges)
            if stack:
                entry, exit, reachable = _select(frame, node_ids)
                parent = stack[-1]
                parent.endpoints[frame.placement.id] = (entry, exit)
                parent.nodes.extend(
                    item for item in frame.nodes if item[0].id in reachable
                )
                parent.edges.extend(
                    item
                    for item in frame.edges
                    if (not item.invalid_source and item.edge.source in reachable)
                    or (
                        item.invalid_source
                        and not item.invalid_target
                        and item.edge.target in reachable
                    )
                )

    for item in root.edges:
        if item.invalid_source or item.invalid_target:
            raise WorkflowCompileError(
                f"Unknown endpoint on edge {item.edge.id!r}.",
                code="EDGE_ENDPOINT_UNKNOWN",
            )

    # Ownership travels with each node through every selection. A discarded
    # node's qualified ID may now belong to an unrelated placement.
    members: dict[str, list[str]] = defaultdict(list)
    for node, owner in root.nodes:
        if owner is not None:
            members[owner].append(node.id)
    # Reverse declaration order retains the complete parent chain.
    for group_id, parent_id, _ in reversed(placements):
        if group_id in members and parent_id is not None:
            members.setdefault(parent_id, [])

    return (
        tuple(node for node, _ in root.nodes),
        tuple(item.edge for item in root.edges),
        {
            item.edge.id: item.local_id
            for item in root.edges
            if item.edge.id != item.local_id
        },
        {
            item.edge.id: item.local_source
            for item in root.edges
            if item.edge.condition is not None and item.edge.source != item.local_source
        },
        tuple(
            WorkflowGroupIR(
                group_id,
                parent_id,
                placement.id,
                placement.workflow.id,
                placement.workflow.version,
                tuple(members[group_id]),
            )
            for group_id, parent_id, placement in placements
            if group_id in members
        ),
    )


def _add_edges(frame: _Frame, edges: tuple[Edge, ...]) -> set[str]:
    node_ids: set[str] = set()
    for node, _ in frame.nodes:
        _require_unique(node_ids, node.id, "Node")
    edge_ids: set[str] = set()
    for item in frame.edges:
        _require_unique(edge_ids, item.edge.id, "Edge")

    for edge in edges:
        identifier(edge.id, "Edge")
        edge_id = frame.prefix + edge.id
        _require_unique(edge_ids, edge_id, "Edge")
        source, valid_source = _endpoint(frame, node_ids, edge.source, 1)
        target, valid_target = _endpoint(frame, node_ids, edge.target, 0)
        resolved = (
            edge
            if (edge_id, source, target) == (edge.id, edge.source, edge.target)
            else replace(edge, id=edge_id, source=source, target=target)
        )
        frame.edges.append(
            _AuthoredEdge(
                resolved,
                edge.id,
                edge.source,
                not valid_source,
                not valid_target,
            )
        )
    return node_ids


def _endpoint(
    frame: _Frame, nodes: set[str], original: str, index: int
) -> tuple[str, bool]:
    if not isinstance(original, str):
        return original, False
    if (endpoints := frame.endpoints.get(original)) is not None:
        return endpoints[index], True
    qualified = frame.prefix + original
    # Keep explicit references to expanded IDs available to normal graph validation.
    if qualified in nodes:
        return qualified, True
    return original, False


def _select(frame: _Frame, nodes: set[str]) -> tuple[str, str, set[str]]:
    placement = frame.placement
    incoming: set[str] = set()
    outgoing: dict[str, list[str]] = defaultdict(list)
    for item in frame.edges:
        edge = item.edge
        if not item.invalid_target:
            incoming.add(edge.target)
        if not item.invalid_source:
            outgoing[edge.source].append("" if item.invalid_target else edge.target)

    entries = {
        name: entry
        for name, (entry, _) in frame.endpoints.items()
        if entry not in incoming
    }
    subject = frame.prefix.removesuffix("/")
    entry = _boundary("entry", placement.entry_node_id, entries, subject)
    reachable: set[str] = set()
    pending = [entry]
    while pending:
        current = pending.pop()
        if current not in reachable:
            reachable.add(current)
            pending.extend(
                target for target in outgoing.get(current, ()) if target in nodes
            )
    exits = {
        name: exit
        for name, (_, exit) in frame.endpoints.items()
        if exit in reachable and exit not in outgoing
    }
    exit = _boundary("exit", placement.exit_node_id, exits, subject)
    return entry, exit, reachable


def _boundary(
    kind: str, selector: str | None, candidates: dict[str, str], subject: str
) -> str:
    if isinstance(selector, str) and selector in candidates:
        return candidates[selector]
    if selector is None and len(candidates) == 1:
        return next(iter(candidates.values()))
    if selector is not None:
        detail = f"selected {kind} {selector!r} is not a valid boundary"
        reason = "INVALID"
    elif candidates:
        detail = f"select a structural {kind} explicitly"
        reason = "REQUIRED"
    else:
        detail = f"no structural {kind} is available"
        reason = "MISSING"
    raise WorkflowCompileError(
        f"SubWorkflow {subject!r}: {detail}. Candidates: {tuple(candidates)!r}.",
        code=f"SUBWORKFLOW_{kind.upper()}_{reason}",
    )


def identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowCompileError(f"{label} ID must be a non-empty string.")


def _require_unique(ids: set[str], name: str, label: str) -> None:
    if name in ids:
        raise WorkflowCompileError(
            f"Duplicate {label.lower()} ID {name!r}.",
            code=f"{label.upper()}_ID_DUPLICATE",
        )
    ids.add(name)
