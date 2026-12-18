"""Static Workflow Metadata extraction and query projections."""

from __future__ import annotations

import copy
import functools
import inspect
import json
import math
import warnings
from collections.abc import (
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    MutableSequence,
    MutableSet,
    Sequence,
)
from collections.abc import Set as AbstractSet
from types import UnionType
from typing import (
    Annotated,
    Any,
    ForwardRef,
    Literal,
    NewType,
    TypeAliasType,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from pydantic import TypeAdapter
from pydantic.json_schema import PydanticJsonSchemaWarning

from autoagent.core import UserEventPhase, WorkflowIR

DefinitionKind = Literal["workflow", "node", "edge", "group"]

_USER_EVENT_PHASES: tuple[UserEventPhase, ...] = (
    "chunk",
    "call_output",
    "node_output",
    "suspended",
    "responded",
    "error",
)
_ARRAY_ORIGINS = (
    list,
    tuple,
    set,
    frozenset,
    Sequence,
    MutableSequence,
    AbstractSet,
    MutableSet,
    Collection,
    Iterable,
)
_OBJECT_ORIGINS = (dict, Mapping, MutableMapping)
_DEFINITION_SECTIONS = {
    "node": "nodes",
    "edge": "edges",
    "group": "groups",
}


def extract_workflow_metadata(ir: WorkflowIR) -> dict[str, Any]:
    """Project a detached, JSON-compatible static Metadata dict from a compiled WorkflowIR."""
    entry_ids = [_exact_str(node_id) for node_id in ir.entry_node_ids]
    entry_set = set(entry_ids)
    control_edges = ir.control_edges

    nodes = [_extract_node(node, node.id in entry_set) for node in ir.nodes]
    node_order = [node["id"] for node in nodes]

    edges: list[dict[str, Any]] = []
    for edge in ir.edges:
        item: dict[str, Any] = {
            "id": _exact_str(edge.id),
            "source": _exact_str(edge.source),
            "target": _exact_str(edge.target),
            "is_control_edge": edge.id in control_edges,
        }
        if edge.condition is not None:
            item["condition"] = _callable_name(edge.condition)
        edges.append(item)

    loop_regions: list[dict[str, Any]] = []
    for region in ir.loop_regions:
        ordered_nodes = [nid for nid in node_order if nid in region.node_ids]
        if len(ordered_nodes) != len(region.node_ids):
            seen = set(ordered_nodes)
            ordered_nodes.extend(
                sorted(_exact_str(nid) for nid in region.node_ids if nid not in seen)
            )
        loop_regions.append(
            {
                "id": _exact_str(region.id),
                "header_node_id": _exact_str(region.header_node_id),
                "node_ids": ordered_nodes,
                "entry_edge_ids": [_exact_str(eid) for eid in region.entry_edge_ids],
                "back_edge_id": _exact_str(region.back_edge_id),
                "exit_edge_ids": [_exact_str(eid) for eid in region.exit_edge_ids],
                "parent_loop_region_id": (
                    None
                    if region.parent_loop_region_id is None
                    else _exact_str(region.parent_loop_region_id)
                ),
            }
        )

    groups = [
        {
            "id": _exact_str(group.id),
            "parent_group_id": (
                None
                if group.parent_group_id is None
                else _exact_str(group.parent_group_id)
            ),
            "label": _exact_str(group.label),
            "workflow_id": _descriptive_scalar(group.workflow_id),
            "workflow_version": _descriptive_scalar(group.workflow_version),
            "node_ids": [_exact_str(nid) for nid in group.node_ids],
        }
        for group in ir.groups
    ]

    return {
        "workflow_id": _exact_str(ir.workflow_id),
        "version": _exact_str(ir.version),
        "failure_policy": _exact_str(ir.failure_policy),
        "entry_node_ids": entry_ids,
        "exit_node_ids": [_exact_str(node_id) for node_id in ir.exit_node_ids],
        "nodes": nodes,
        "edges": edges,
        "loop_regions": loop_regions,
        "groups": groups,
    }


def workflow_summary(
    metadata: dict[str, Any], *, runnable: bool = False
) -> dict[str, Any]:
    """Project a lightweight Workflow summary from static Metadata."""
    return {
        "workflow_id": metadata["workflow_id"],
        "version": metadata["version"],
        "failure_policy": metadata["failure_policy"],
        "entry_node_ids": list(metadata["entry_node_ids"]),
        "exit_node_ids": list(metadata["exit_node_ids"]),
        "node_count": len(metadata["nodes"]),
        "edge_count": len(metadata["edges"]),
        "loop_count": len(metadata["loop_regions"]),
        "group_count": len(metadata["groups"]),
        "runnable": runnable,
    }


def workflow_graph(
    metadata: dict[str, Any], *, runnable: bool = False
) -> dict[str, Any]:
    """Project a lightweight Graph view from static Metadata without heavy schemas."""
    return {
        "workflow_id": metadata["workflow_id"],
        "version": metadata["version"],
        "failure_policy": metadata["failure_policy"],
        "entry_node_ids": list(metadata["entry_node_ids"]),
        "exit_node_ids": list(metadata["exit_node_ids"]),
        "nodes": [
            {
                "id": node["id"],
                "operator_id": node["operator_id"],
                "mapped": "map" in node,
            }
            for node in metadata["nodes"]
        ],
        "edges": [
            {
                "id": edge["id"],
                "source": edge["source"],
                "target": edge["target"],
                "conditional": "condition" in edge,
                "is_control_edge": edge["is_control_edge"],
            }
            for edge in metadata["edges"]
        ],
        "loop_regions": copy.deepcopy(metadata["loop_regions"]),
        "groups": copy.deepcopy(metadata["groups"]),
        "runnable": runnable,
    }


def get_definition(
    metadata: dict[str, Any],
    kind: DefinitionKind,
    item_id: str | None = None,
) -> dict[str, Any]:
    """Read a workflow, node, edge, or group definition from static Metadata."""
    if kind == "workflow":
        if item_id is not None:
            raise ValueError("item_id must be omitted when kind is 'workflow'.")
        return copy.deepcopy(metadata)
    section = _DEFINITION_SECTIONS.get(kind)
    if section is None:
        raise ValueError(f"Unknown definition kind {kind!r}.")
    if not isinstance(item_id, str):
        raise TypeError(f"{kind!r} definition requires a string item_id.")
    for item in metadata[section]:
        if item["id"] == item_id:
            return copy.deepcopy(item)
    raise KeyError(
        f"Unknown {kind} ID {item_id!r} in workflow "
        f"{metadata['workflow_id']!r} version {metadata['version']!r}."
    )


def get_entry_input(
    metadata: dict[str, Any], entry_node_id: str | None = None
) -> dict[str, Any]:
    """Read Entry Input Schema for a selected or unique structural entry node."""
    entry_ids: list[str] = metadata["entry_node_ids"]
    if entry_node_id is None:
        if len(entry_ids) != 1:
            raise ValueError(
                "A workflow with multiple entries requires an explicit entry_node_id."
            )
        selected_id = entry_ids[0]
    else:
        if entry_node_id not in entry_ids:
            raise ValueError(f"{entry_node_id!r} is not a structural entry.")
        selected_id = entry_node_id

    for node in metadata["nodes"]:
        if node["id"] == selected_id:
            return _entry_input_from_node(node)
    raise KeyError(f"Entry node {selected_id!r} not found in metadata.")


def get_entry_inputs(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Read Entry Input Schema for every structural entry node in declaration order."""
    by_id = {node["id"]: node for node in metadata["nodes"]}
    return [_entry_input_from_node(by_id[eid]) for eid in metadata["entry_node_ids"]]


def _entry_input_from_node(node: dict[str, Any]) -> dict[str, Any]:
    entry_id = node["id"]
    contract = node["contract"]
    if not contract["accepts_input"]:
        return {
            "entry_node_id": entry_id,
            "accepts_input": False,
            "mode": "none",
            "type": None,
            "schema": None,
        }
    if "input_mapping" in node:
        return {
            "entry_node_id": entry_id,
            "accepts_input": True,
            "mode": "unconstrained",
            "type": None,
            "schema": None,
        }
    if "map" in node:
        entry_in = node["map"].get("entry_input")
        return {
            "entry_node_id": entry_id,
            "accepts_input": True,
            "mode": "map",
            "type": (
                entry_in["type"]
                if entry_in is not None
                else f"list[{contract['input']['type']}]"
            ),
            "schema": (
                copy.deepcopy(entry_in["schema"])
                if entry_in is not None
                else {"type": "array"}
            ),
        }
    ci = contract["input"]
    return {
        "entry_node_id": entry_id,
        "accepts_input": True,
        "mode": "contract",
        "type": ci["type"],
        "schema": copy.deepcopy(ci["schema"]),
    }


def _extract_node(node: Any, is_entry: bool) -> dict[str, Any]:
    defn = node.definition
    contract = node.contract

    result: dict[str, Any] = {
        "id": _exact_str(node.id),
        "operator_id": _exact_str(defn.operator.id),
        "entry": {
            "name": _callable_name(node.entry.handler),
            "is_async": bool(node.entry.is_async),
            "stream_kind": (
                None
                if node.entry.stream_kind is None
                else _exact_str(node.entry.stream_kind)
            ),
        },
        "contract": {
            "accepts_input": bool(contract.accepts_input),
            "input": _type_desc(contract.input) if contract.accepts_input else None,
            "output": _type_desc(contract.output),
            "chunk": (
                _type_desc(contract.chunk) if contract.chunk is not None else None
            ),
        },
    }

    if node.unit_output_type is not contract.output:
        result["unit_output_type"] = _type_desc(node.unit_output_type)
    if node.output_type is not node.unit_output_type:
        result["output_type"] = _type_desc(node.output_type)

    if node.continuations:
        result["continuations"] = [
            {
                "name": _exact_str(name),
                "inputs": [_type_name(param) for param in handler_ir.inputs],
                "is_async": bool(handler_ir.is_async),
                "stream_kind": (
                    None
                    if handler_ir.stream_kind is None
                    else _exact_str(handler_ir.stream_kind)
                ),
            }
            for name, handler_ir in node.continuations.items()
        ]

    if defn.input_mapping is not None:
        result["input_mapping"] = _callable_name(defn.input_mapping)
    if defn.output_binding is not None:
        result["output_binding"] = _callable_name(defn.output_binding)

    if defn.map is not None:
        map_info: dict[str, Any] = {"max_concurrency": int(defn.map.max_concurrency)}
        if defn.map.aggregate is not None:
            map_info["aggregate"] = _callable_name(defn.map.aggregate)
        if is_entry and defn.input_mapping is None and contract.accepts_input:
            map_info["entry_input"] = _map_entry_desc(contract.input)
        result["map"] = map_info

    if defn.stream is not None:
        result["stream"] = {"reducer": _callable_name(defn.stream.reducer)}

    if defn.retry is not None:
        result["retry"] = {
            "max_attempts": int(defn.retry.max_attempts),
            "backoff_seconds": float(defn.retry.backoff_seconds),
            "retry_on": [_type_name(exc) for exc in defn.retry.retry_on],
        }

    if defn.timeout is not None:
        result["timeout"] = {"seconds": float(defn.timeout.seconds)}

    ue = node.user_events if node.user_events is not None else defn.user_events
    if ue is not None:
        configured = {
            phase: _callable_name(mapper)
            for phase in _USER_EVENT_PHASES
            if (mapper := getattr(ue, phase, None)) is not None
        }
        if configured:
            result["user_events"] = configured

    return result


def _type_desc(annotation: Any) -> dict[str, Any]:
    return {
        "type": _type_name(annotation),
        "schema": _json_schema(annotation),
    }


def _map_entry_desc(unit_annotation: Any) -> dict[str, Any]:
    unit_name = _type_name(unit_annotation)
    schema: dict[str, Any] | None = None
    if unit_annotation is Any:
        schema = {"type": "array"}
    elif _is_type_expression(unit_annotation):
        try:
            schema = _pydantic_schema(list[unit_annotation])
        except Exception:  # noqa: BLE001 - Fall back to plain array shape.
            schema = None
    return {
        "type": f"list[{unit_name}]",
        "schema": schema if schema is not None else {"type": "array"},
    }


def _is_type_expression(annotation: Any) -> bool:
    if annotation is None or annotation is type(None):
        return True
    if annotation is Any or isinstance(annotation, str):
        return False
    if isinstance(annotation, (type, TypeAliasType, TypeVar, NewType)):
        return True
    return get_origin(annotation) is not None


def _pydantic_schema(annotation: Any) -> dict[str, Any] | None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
        generated = TypeAdapter(annotation).json_schema()
    if not isinstance(generated, dict) or not generated:
        return None
    normalized = json.loads(json.dumps(generated, allow_nan=False))
    return normalized if isinstance(normalized, dict) and normalized else None


def _json_schema(annotation: Any) -> dict[str, Any] | None:
    if annotation is None or annotation is type(None):
        return {"type": "null"}
    if not _is_type_expression(annotation):
        return None
    try:
        return _pydantic_schema(annotation)
    except Exception:  # noqa: BLE001 - Best-effort fallback to direct outer shape.
        return _outer_container_shape(annotation)


def _outer_container_shape(annotation: Any) -> dict[str, Any] | None:
    origin = get_origin(annotation)
    if any(origin is item for item in _ARRAY_ORIGINS):
        return {"type": "array"}
    if any(origin is item for item in _OBJECT_ORIGINS):
        args = get_args(annotation)
        if not args or args[0] is str or args[0] is Any:
            return {"type": "object"}
    return None


def _leaf_name(tp: Any) -> str:
    if tp is None or tp is type(None):
        return "None"
    if tp is Any:
        return "Any"
    if tp is Ellipsis:
        return "..."
    if isinstance(tp, str):
        return str.__str__(tp)
    if isinstance(tp, ForwardRef):
        arg = tp.__forward_arg__
        return str.__str__(arg) if isinstance(arg, str) else "Unknown"
    if isinstance(tp, (TypeAliasType, TypeVar, NewType)):
        name = tp.__name__
        return str.__str__(name) if isinstance(name, str) and name else "Unknown"
    if isinstance(tp, type):
        name = getattr(tp, "__name__", None)
        return str.__str__(name) if isinstance(name, str) and name else "Unknown"
    origin = get_origin(tp)
    if origin is not None:
        if origin is Annotated:
            args = get_args(tp)
            return _leaf_name(args[0]) if args else "Annotated"
        if origin is Union or origin is UnionType:
            return "Union"
        if origin is Literal:
            return "Literal"
        return _leaf_name(origin)
    cls_name = getattr(type(tp), "__name__", None)
    return (
        str.__str__(cls_name) if isinstance(cls_name, str) and cls_name else "Unknown"
    )


def _type_name(annotation: Any) -> str:
    try:
        origin = get_origin(annotation)
        if origin is None:
            return _leaf_name(annotation)
        args = get_args(annotation)
        if origin is Annotated and args:
            inner = args[0]
            return (
                _type_name(inner)
                if get_origin(inner) is not Annotated
                else _leaf_name(inner)
            )
        if (origin is Union or origin is UnionType) and args:
            return " | ".join(_leaf_name(arg) for arg in args)
        if origin is Literal:
            return "Literal"
        origin_name = _leaf_name(origin)
        if not args:
            return origin_name
        return f"{origin_name}[{', '.join(_leaf_name(arg) for arg in args)}]"
    except Exception:  # noqa: BLE001 - Best-effort type name only.
        return "Unknown"


def _callable_name(obj: Any) -> str:
    try:
        target = obj
        while isinstance(target, functools.partial):
            target = target.func
        if inspect.ismethod(target):
            owner = getattr(type(target.__self__), "__name__", None)
            func_name = getattr(target.__func__, "__name__", None)
            if (
                isinstance(owner, str)
                and owner
                and isinstance(func_name, str)
                and func_name
            ):
                return f"{str.__str__(owner)}.{str.__str__(func_name)}"
        if inspect.isroutine(target) or isinstance(target, type):
            name = getattr(target, "__name__", None)
            if isinstance(name, str) and name:
                return str.__str__(name)
        cls_name = getattr(type(target), "__name__", None)
        return (
            str.__str__(cls_name)
            if isinstance(cls_name, str) and cls_name
            else "Unknown"
        )
    except Exception:  # noqa: BLE001 - Best-effort callable name only.
        return "Unknown"


def _descriptive_scalar(value: Any) -> str | int | float | bool | None:
    if value is None or type(value) is bool:
        return value
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else "Unknown"
    if isinstance(value, str):
        return str.__str__(value)
    return _type_name(value)


def _exact_str(value: str) -> str:
    return value if type(value) is str else str.__str__(value)
