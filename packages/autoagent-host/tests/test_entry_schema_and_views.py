"""Entry Input Schema semantics, unknown-type fallbacks, and single-source query view tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NewType, TypedDict

import pytest
from pydantic import BaseModel, Field

from autoagent.core import (
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OperatorContract,
    SubWorkflow,
    Workflow,
)
from autoagent.host import (
    EntryInputSchema,
    WorkflowRegistry,
)

UserId = NewType("UserId", int)


class CustomOpaqueHandle:
    """Arbitrary runtime class with no Pydantic schema support."""


@dataclass
class Address:
    city: str
    zip_code: str = "00000"


class OrderInput(BaseModel):
    order_id: str = Field(min_length=1)
    quantity: Annotated[int, Field(gt=0)]
    shipping: Address


@dataclass
class RecursiveTree:
    label: str
    children: list[RecursiveTree]


class FilterQuery(TypedDict):
    tags: list[str]
    mode: Literal["all", "any"]


@dataclass
class NanDefaultInput:
    score: float = float("nan")
    limit: float = float("inf")


def _passthrough_map(ctx: InputMappingContext) -> Any:
    return ctx.invocation_input


def test_entry_input_distinguishes_zero_arg_from_explicit_null() -> None:
    zero_wf = Workflow(
        "zero-entry",
        (Node("start", Operator("zero", lambda: "ready")),),
        (),
    )
    null_wf = Workflow(
        "null-entry",
        (
            Node(
                "start",
                Operator(
                    "explicit-null",
                    lambda x: "ok",
                    contract=OperatorContract(input=type(None), output=str),
                ),
            ),
        ),
        (),
    )

    registry = WorkflowRegistry([zero_wf, null_wf])

    zero_schema = registry.get_entry_input_schema("zero-entry", "1")
    assert zero_schema == EntryInputSchema(
        entry_node_id="start",
        accepts_input=False,
        mode="none",
        type_description=None,
        json_schema=None,
    )

    null_schema = registry.get_entry_input_schema("null-entry", "1")
    assert null_schema == EntryInputSchema(
        entry_node_id="start",
        accepts_input=True,
        mode="contract",
        type_description="None",
        json_schema={"type": "null"},
    )
    assert zero_schema != null_schema


def test_entry_input_contract_and_map_schemas_including_nested_and_recursive() -> None:
    def _handle_order(order: OrderInput) -> str:
        return order.order_id

    def _handle_tree(tree: RecursiveTree) -> str:
        return tree.label

    def _handle_query(query: FilterQuery) -> int:
        return len(query["tags"])

    def _handle_uid(uid: UserId) -> int:
        return int(uid)

    registry = WorkflowRegistry(
        [
            Workflow("order-single", (Node("in", Operator("ord", _handle_order)),), ()),
            Workflow(
                "order-map",
                (Node("in", Operator("ord", _handle_order), map=Map(3)),),
                (),
            ),
            Workflow(
                "tree-map",
                (Node("in", Operator("tree", _handle_tree), map=Map(2)),),
                (),
            ),
            Workflow("typed-dict", (Node("in", Operator("q", _handle_query)),), ()),
            Workflow("newtype-uid", (Node("in", Operator("u", _handle_uid)),), ()),
        ]
    )

    single = registry.get_entry_input_schema("order-single", "1")
    assert single.accepts_input is True
    assert single.mode == "contract"
    assert single.type_description == "OrderInput"
    assert single.json_schema is not None
    assert single.json_schema["type"] == "object"
    assert "Address" in single.json_schema["$defs"]
    # Contract entry shares exact frozen json_schema with NodeMetadata.contract.input!
    node_contract_input = registry.get_node_definition(
        "order-single", "1", "in"
    ).contract.input
    assert node_contract_input is not None
    assert single.json_schema is node_contract_input.json_schema

    mapped = registry.get_entry_input_schema("order-map", "1")
    assert mapped.accepts_input is True
    assert mapped.mode == "map"
    assert mapped.type_description == "list[OrderInput]"
    assert mapped.json_schema is not None
    assert mapped.json_schema["type"] == "array"
    assert mapped.json_schema["items"]["type"] == "object"
    # Root $defs hoisted cleanly for nested Address reference!
    assert "Address" in mapped.json_schema["$defs"]
    assert "$defs" not in mapped.json_schema["items"]

    tree_mapped = registry.get_entry_input_schema("tree-map", "1")
    assert tree_mapped.mode == "map"
    assert tree_mapped.type_description == "list[RecursiveTree]"
    assert tree_mapped.json_schema is not None
    assert tree_mapped.json_schema["type"] == "array"
    assert tree_mapped.json_schema["items"] == {"$ref": "#/$defs/RecursiveTree"}
    assert "RecursiveTree" in tree_mapped.json_schema["$defs"]

    td_schema = registry.get_entry_input_schema("typed-dict", "1")
    assert td_schema.type_description == "FilterQuery"
    assert td_schema.json_schema is not None
    assert td_schema.json_schema["properties"]["mode"]["enum"] == ("all", "any")

    uid_schema = registry.get_entry_input_schema("newtype-uid", "1")
    assert uid_schema.type_description == "UserId"
    assert uid_schema.json_schema == {"type": "integer"}


def test_entry_input_mapping_falls_back_to_unconstrained_even_with_map() -> None:
    def _take_int(value: int) -> int:
        return value

    plain_mapped_input = Workflow(
        "with-input-mapping",
        (
            Node(
                "entry",
                Operator("op", _take_int),
                input_mapping=_passthrough_map,
            ),
        ),
        (),
    )
    map_with_input_mapping = Workflow(
        "map-plus-input-mapping",
        (
            Node(
                "entry",
                Operator("op", _take_int),
                input_mapping=_passthrough_map,
                map=Map(max_concurrency=4),
            ),
        ),
        (),
    )

    registry = WorkflowRegistry([plain_mapped_input, map_with_input_mapping])
    for wf_id in ("with-input-mapping", "map-plus-input-mapping"):
        entry_schema = registry.get_entry_input_schema(wf_id, "1")
        assert entry_schema == EntryInputSchema(
            entry_node_id="entry",
            accepts_input=True,
            mode="unconstrained",
            type_description=None,
            json_schema=None,
        )


async def test_any_and_unresolvable_types_fallback_gracefully_and_keep_native_execution() -> (
    None
):
    def _any_op(x: Any) -> Any:
        return x

    def _opaque_op(x: CustomOpaqueHandle) -> CustomOpaqueHandle:
        return x

    def _forward_ref_op(x: "MissingDomainModel") -> "MissingDomainResult":  # noqa: F821, UP037
        return x

    def _callable_input_op(fn: Callable[[int], str]) -> str:
        return fn(7)

    def _opaque_list_op(items: list[CustomOpaqueHandle]) -> int:
        return len(items)

    def _opaque_dict_op(items: dict[str, CustomOpaqueHandle]) -> int:
        return len(items)

    def _partial_tuple_op(pair: tuple[int, CustomOpaqueHandle]) -> int:
        return pair[0]

    def _nan_default_op(payload: NanDefaultInput) -> float:
        return payload.score

    registry = WorkflowRegistry(
        [
            Workflow("any-entry", (Node("e", Operator("any", _any_op)),), ()),
            Workflow(
                "any-map",
                (Node("e", Operator("any", _any_op), map=Map(2)),),
                (),
            ),
            Workflow("opaque-entry", (Node("e", Operator("opq", _opaque_op)),), ()),
            Workflow(
                "opaque-map",
                (Node("e", Operator("opq", _opaque_op), map=Map(2)),),
                (),
            ),
            Workflow(
                "forward-entry",
                (Node("e", Operator("fwd", _forward_ref_op)),),
                (),
            ),
            Workflow(
                "forward-map",
                (Node("e", Operator("fwd", _forward_ref_op), map=Map(2)),),
                (),
            ),
            Workflow(
                "callable-entry",
                (Node("e", Operator("cb", _callable_input_op)),),
                (),
            ),
            Workflow(
                "opaque-list",
                (Node("e", Operator("ol", _opaque_list_op)),),
                (),
            ),
            Workflow(
                "opaque-dict",
                (Node("e", Operator("od", _opaque_dict_op)),),
                (),
            ),
            Workflow(
                "partial-tuple",
                (Node("e", Operator("pt", _partial_tuple_op)),),
                (),
            ),
            Workflow(
                "nan-default",
                (Node("e", Operator("nd", _nan_default_op)),),
                (),
            ),
            Workflow(
                "int-unvalidated",
                (
                    Node(
                        "e",
                        Operator("echo-int", lambda x: x, OperatorContract(int, int)),
                    ),
                ),
                (),
            ),
        ]
    )

    assert registry.get_entry_input_schema("any-entry", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="Any",
        json_schema=None,
    )
    assert registry.get_entry_input_schema("any-map", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="map",
        type_description="list[Any]",
        json_schema={"type": "array"},
    )
    assert registry.get_entry_input_schema("opaque-entry", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="CustomOpaqueHandle",
        json_schema=None,
    )
    assert registry.get_entry_input_schema("opaque-map", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="map",
        type_description="list[CustomOpaqueHandle]",
        json_schema={"type": "array"},
    )
    assert registry.get_entry_input_schema("forward-entry", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="MissingDomainModel",
        json_schema=None,
    )
    assert registry.get_entry_input_schema("forward-map", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="map",
        type_description="list[MissingDomainModel]",
        json_schema={"type": "array"},
    )
    assert registry.get_entry_input_schema("callable-entry", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="Callable[[int], str]",
        json_schema=None,
    )

    # Known outer container structures are preserved without forcing fake leaf schemas.
    assert registry.get_entry_input_schema("opaque-list", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="list[CustomOpaqueHandle]",
        json_schema={"type": "array"},
    )
    assert registry.get_entry_input_schema("opaque-dict", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="dict[str, CustomOpaqueHandle]",
        json_schema={"type": "object"},
    )
    assert registry.get_entry_input_schema("partial-tuple", "1") == EntryInputSchema(
        entry_node_id="e",
        accepts_input=True,
        mode="contract",
        type_description="tuple[int, CustomOpaqueHandle]",
        json_schema={
            "type": "array",
            "minItems": 2,
            "maxItems": 2,
            "prefixItems": [{"type": "integer"}, {}],
        },
    )

    # Non-finite float defaults are stripped so JSON serialization never fails with allow_nan=False.
    nan_schema = registry.get_entry_input_schema("nan-default", "1")
    assert nan_schema.json_schema is not None
    assert "default" not in nan_schema.json_schema["properties"]["score"]
    json.dumps(nan_schema.to_dict(), allow_nan=False)

    # Native Python execution runs arbitrary Python objects and does not enforce JSON Schema!
    handle = CustomOpaqueHandle()
    opaque_res = await Invocation(
        registry.get_ir("opaque-entry", "1"), input=handle
    ).run()
    assert opaque_res.outputs["e"] is handle

    # Even when contract declares int, native Core Invocation imposes no Schema validation.
    unvalidated_res = await Invocation(
        registry.get_ir("int-unvalidated", "1"), input="native-string-allowed"
    ).run()
    assert unvalidated_res.outputs == {"e": "native-string-allowed"}


def test_multi_entry_schemas_and_single_source_query_views_consistency() -> None:
    child = Workflow(
        "sub-wf",
        (Node("work", Operator("work-op", lambda x: x, OperatorContract(int, int))),),
        (),
        version="4",
    )
    wf = Workflow(
        id="multi-view",
        version="1.2",
        failure_policy="continue_running_node",
        nodes=(
            Node("entry_zero", Operator("z", lambda: 1)),
            Node(
                "entry_batch",
                Operator("b", lambda x: x, OperatorContract(str, str)),
                map=Map(max_concurrency=3),
            ),
            SubWorkflow("sub", child),
            Node(
                "sink",
                Operator("s", lambda x: x, OperatorContract(Any, str)),
                input_mapping=_passthrough_map,
            ),
        ),
        edges=(
            Edge("e1", "entry_zero", "sub"),
            Edge("e2", "entry_batch", "sink", condition=lambda ctx: True),
            Edge("e3", "sub", "sink"),
        ),
    )

    registry = WorkflowRegistry([wf])
    meta = registry.get_metadata("multi-view", "1.2")
    wf_def = registry.get_workflow_definition("multi-view", "1.2")
    summary = registry.get_summary("multi-view", "1.2")
    graph = registry.get_graph("multi-view", "1.2")

    # Single logical Metadata backs all views without duplicating definitions.
    assert wf_def is meta
    for node in meta.nodes:
        assert registry.get_node_definition("multi-view", "1.2", node.id) is node
    for edge in meta.edges:
        assert registry.get_edge_definition("multi-view", "1.2", edge.id) is edge
    for group in meta.groups:
        assert registry.get_group_definition("multi-view", "1.2", group.id) is group

    assert summary.workflow_id == "multi-view"
    assert summary.version == "1.2"
    assert summary.failure_policy == "continue_running_node"
    assert summary.entry_node_ids == ("entry_zero", "entry_batch")
    assert summary.exit_node_ids == ("sink",)
    assert summary.node_count == 4
    assert summary.edge_count == 3
    assert summary.loop_count == 0
    assert summary.group_count == 1
    assert summary.runnable is True

    # Detached WorkflowMetadata defaults runnable=False when projected standalone,
    # whereas Registry dynamically supplies runnable=True.
    assert meta.to_summary().runnable is False
    assert meta.to_graph().runnable is False
    assert graph.runnable is True

    assert [n.id for n in graph.nodes] == [
        "entry_zero",
        "entry_batch",
        "sub/work",
        "sink",
    ]
    graph_batch = next(n for n in graph.nodes if n.id == "entry_batch")
    assert graph_batch.is_mapped is True
    assert "contract" not in graph_batch.to_dict()
    graph_e2 = next(e for e in graph.edges if e.id == "e2")
    assert graph_e2.is_conditional is True
    assert "condition" not in graph_e2.to_dict()
    assert graph.groups == meta.groups

    # Multi-entry EntryInputSchema selection rules match Core Invocation entry rules.
    all_entries = registry.get_entry_input_schemas("multi-view", "1.2")
    assert [e.entry_node_id for e in all_entries] == ["entry_zero", "entry_batch"]
    assert all_entries[0].mode == "none"
    assert all_entries[1].mode == "map"
    assert all_entries[1].type_description == "list[str]"
    assert all_entries[1].json_schema == {
        "type": "array",
        "items": {"type": "string"},
    }

    with pytest.raises(ValueError, match="multiple entries"):
        registry.get_entry_input_schema("multi-view", "1.2")
    with pytest.raises(ValueError, match="not a structural entry"):
        registry.get_entry_input_schema("multi-view", "1.2", entry_node_id="sink")
    assert (
        registry.get_entry_input_schema(
            "multi-view", "1.2", entry_node_id="entry_batch"
        )
        == all_entries[1]
    )

    # Unknown definition IDs raise KeyError.
    with pytest.raises(KeyError):
        registry.get_node_definition("multi-view", "1.2", "missing")
    with pytest.raises(KeyError):
        registry.get_edge_definition("multi-view", "1.2", "missing")
    with pytest.raises(KeyError):
        registry.get_group_definition("multi-view", "1.2", "missing")
    with pytest.raises(KeyError):
        registry.get_loop_definition("multi-view", "1.2", "missing")
