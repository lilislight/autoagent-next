"""Entry Input Schema semantics, R1/R2/R3 regressions, $ref integrity, and single-source views tests."""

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
    Map,
    Node,
    Operator,
    OperatorContract,
    SubWorkflow,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    Host,
    get_definition,
    get_entry_input,
    get_entry_inputs,
    workflow_graph,
    workflow_summary,
)

UserId = NewType("UserId", int)


class CustomOpaque:
    """Arbitrary runtime class without Pydantic schema support."""


class BrokenClassAttr:
    """Native object whose __class__ property raises RuntimeError."""

    @property
    def __class__(self) -> type:
        raise RuntimeError("__class__ unavailable")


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


# R1 test types: unresolved TypeAliasType and recursive TypeAliasType with opaque member.
type DeferredAlias = MissingFutureModel  # type: ignore[name-defined]  # noqa: F821
type RecursiveOpaqueTuple = tuple[RecursiveOpaqueTuple, CustomOpaque]


def _passthrough_map(ctx: InputMappingContext) -> Any:
    return ctx.invocation_input


def _assert_all_refs_resolvable(schema: dict[str, Any] | None) -> None:
    """Verify every internal JSON Pointer $ref in schema resolves from the root."""
    if schema is None:
        return
    # Also ensure strict JSON compliance.
    json.dumps(schema, allow_nan=False)

    def _resolve_pointer(root: dict[str, Any], pointer: str) -> Any:
        assert pointer.startswith("#/"), f"Unexpected non-root ref: {pointer!r}"
        current: Any = root
        for part in pointer[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            assert isinstance(current, dict) and key in current, (
                f"Dangling $ref {pointer!r} failed at segment {key!r}"
            )
            current = current[key]
        return current

    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                _resolve_pointer(schema, ref)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


async def test_entry_input_distinguishes_zero_arg_from_explicit_null() -> None:
    zero_wf = Workflow("zero-entry", (Node("start", Operator("z", lambda: "ok")),), ())
    null_wf = Workflow(
        "null-entry",
        (
            Node(
                "start",
                Operator("n", lambda x: "ok", OperatorContract(type(None), str)),
            ),
        ),
        (),
    )

    async with Host([zero_wf, null_wf]) as host:
        zero_meta = await host.get_workflow_metadata("zero-entry", "1")
        null_meta = await host.get_workflow_metadata("null-entry", "1")

    assert get_entry_input(zero_meta) == {
        "entry_node_id": "start",
        "accepts_input": False,
        "mode": "none",
        "type": None,
        "schema": None,
    }
    assert get_entry_input(null_meta) == {
        "entry_node_id": "start",
        "accepts_input": True,
        "mode": "contract",
        "type": "None",
        "schema": {"type": "null"},
    }


async def test_entry_input_contract_and_map_schemas_preserve_valid_refs() -> None:
    def _order_op(order: OrderInput) -> str:
        return order.order_id

    def _tree_op(tree: RecursiveTree) -> str:
        return tree.label

    def _query_op(query: FilterQuery) -> int:
        return len(query["tags"])

    def _uid_op(uid: UserId) -> int:
        return int(uid)

    async with Host(
        [
            Workflow("order-single", (Node("in", Operator("o", _order_op)),), ()),
            Workflow(
                "order-map", (Node("in", Operator("o", _order_op), map=Map(3)),), ()
            ),
            Workflow(
                "tree-map", (Node("in", Operator("t", _tree_op), map=Map(2)),), ()
            ),
            Workflow("typed-dict", (Node("in", Operator("q", _query_op)),), ()),
            Workflow("newtype-uid", (Node("in", Operator("u", _uid_op)),), ()),
        ]
    ) as host:
        # Ordinary single entry reuses contract input without storing duplicate entry schema in metadata.
        single_meta = await host.get_workflow_metadata("order-single", "1")
        assert "entry_input" not in single_meta["nodes"][0]
        single = get_entry_input(single_meta)
        assert single["mode"] == "contract"
        assert single["accepts_input"] is True
        assert single["type"] == "OrderInput"
        assert single["schema"]["type"] == "object"
        assert "Address" in single["schema"]["$defs"]
        _assert_all_refs_resolvable(single["schema"])

        # Map entries generate complete list[T] schema via TypeAdapter with intact $defs/$ref.
        mapped = get_entry_input(await host.get_workflow_metadata("order-map", "1"))
        assert mapped["mode"] == "map"
        assert mapped["accepts_input"] is True
        assert mapped["type"] == "list[OrderInput]"
        assert mapped["schema"]["type"] == "array"
        assert "Address" in mapped["schema"]["$defs"]
        assert "OrderInput" in mapped["schema"]["$defs"]
        _assert_all_refs_resolvable(mapped["schema"])

        tree_mapped = get_entry_input(await host.get_workflow_metadata("tree-map", "1"))
        assert tree_mapped["mode"] == "map"
        assert tree_mapped["type"] == "list[RecursiveTree]"
        assert tree_mapped["schema"]["type"] == "array"
        assert "RecursiveTree" in tree_mapped["schema"]["$defs"]
        _assert_all_refs_resolvable(tree_mapped["schema"])

        td = get_entry_input(await host.get_workflow_metadata("typed-dict", "1"))
        assert td["type"] == "FilterQuery"
        assert td["schema"]["properties"]["mode"]["enum"] == ["all", "any"]

        uid = get_entry_input(await host.get_workflow_metadata("newtype-uid", "1"))
        assert uid["type"] == "UserId"
        assert uid["schema"] == {"type": "integer"}


async def test_entry_input_mapping_always_unconstrained_even_with_map() -> None:
    def _take_int(v: int) -> int:
        return v

    async with Host(
        [
            Workflow(
                "plain-mapping",
                (Node("e", Operator("op", _take_int), input_mapping=_passthrough_map),),
                (),
            ),
            Workflow(
                "map-plus-mapping",
                (
                    Node(
                        "e",
                        Operator("op", _take_int),
                        input_mapping=_passthrough_map,
                        map=Map(4),
                    ),
                ),
                (),
            ),
        ]
    ) as host:
        for wid in ("plain-mapping", "map-plus-mapping"):
            meta = await host.get_workflow_metadata(wid, "1")
            assert get_entry_input(meta) == {
                "entry_node_id": "e",
                "accepts_input": True,
                "mode": "unconstrained",
                "type": None,
                "schema": None,
            }


async def test_r1_r3_unknown_aliases_recursive_opaque_and_native_execution() -> None:
    """R1 & R3 regressions: unresolved/recursive aliases, recursive+opaque tuples, NaN defaults."""

    def _any_op(x: Any) -> Any:
        return x

    def _opaque_op(x: CustomOpaque) -> CustomOpaque:
        return x

    def _forward_ref_op(x: "MissingDomainModel") -> Any:  # noqa: F821, UP037
        return x

    def _callable_op(fn: Callable[[int], str]) -> str:
        return fn(7)

    def _deferred_op(x: DeferredAlias) -> Any:
        return x

    def _recursive_alias_op(x: RecursiveOpaqueTuple) -> Any:
        return x

    def _recursive_opaque_tuple_op(x: tuple[RecursiveTree, CustomOpaque]) -> Any:
        return x

    def _opaque_list_op(items: list[CustomOpaque]) -> int:
        return len(items)

    def _opaque_dict_op(items: dict[str, CustomOpaque]) -> int:
        return len(items)

    def _nan_default_op(payload: NanDefaultInput) -> float:
        return payload.score

    async with Host(
        [
            Workflow("any-entry", (Node("e", Operator("a", _any_op)),), ()),
            Workflow("any-map", (Node("e", Operator("a", _any_op), map=Map(2)),), ()),
            Workflow("opaque-entry", (Node("e", Operator("o", _opaque_op)),), ()),
            Workflow(
                "opaque-map", (Node("e", Operator("o", _opaque_op), map=Map(2)),), ()
            ),
            Workflow("fwd-entry", (Node("e", Operator("f", _forward_ref_op)),), ()),
            Workflow(
                "fwd-map", (Node("e", Operator("f", _forward_ref_op), map=Map(2)),), ()
            ),
            Workflow("cb-entry", (Node("e", Operator("c", _callable_op)),), ()),
            # R1: unresolved TypeAliasType (ordinary + Map)
            Workflow("deferred-entry", (Node("e", Operator("d", _deferred_op)),), ()),
            Workflow(
                "deferred-map",
                (Node("e", Operator("d", _deferred_op), map=Map(2)),),
                (),
            ),
            # R1: recursive TypeAliasType with opaque member (ordinary + Map)
            Workflow(
                "rec-alias-entry", (Node("e", Operator("r", _recursive_alias_op)),), ()
            ),
            Workflow(
                "rec-alias-map",
                (Node("e", Operator("r", _recursive_alias_op), map=Map(2)),),
                (),
            ),
            # R3: tuple[RecursiveTree, CustomOpaque] (ordinary + Map) must NOT emit dangling $ref!
            Workflow(
                "rec-tuple-entry",
                (Node("e", Operator("rt", _recursive_opaque_tuple_op)),),
                (),
            ),
            Workflow(
                "rec-tuple-map",
                (Node("e", Operator("rt", _recursive_opaque_tuple_op), map=Map(2)),),
                (),
            ),
            # Known direct outer container shapes
            Workflow("opaque-list", (Node("e", Operator("ol", _opaque_list_op)),), ()),
            Workflow("opaque-dict", (Node("e", Operator("od", _opaque_dict_op)),), ()),
            # Non-finite default safely omits schema
            Workflow("nan-default", (Node("e", Operator("nd", _nan_default_op)),), ()),
            # Typed operator still allows native Python values without forced schema validation
            Workflow(
                "int-native",
                (Node("e", Operator("i", lambda x: x, OperatorContract(int, int))),),
                (),
            ),
        ]
    ) as host:

        async def _entry(wid: str) -> dict[str, Any]:
            return get_entry_input(await host.get_workflow_metadata(wid, "1"))

        # Verify every registered workflow produces valid JSON and zero dangling $refs.
        for info in (await host.list_workflows()).items:
            meta = await host.get_workflow_metadata(info.workflow_id, info.version)
            json.dumps(meta, allow_nan=False)
            entry = get_entry_input(meta)
            _assert_all_refs_resolvable(entry["schema"])

        assert (await _entry("any-entry"))["schema"] is None
        assert (await _entry("any-map"))["schema"] == {"type": "array"}
        assert (await _entry("opaque-entry"))["schema"] is None
        assert (await _entry("opaque-map"))["schema"] == {"type": "array"}
        assert (await _entry("fwd-entry"))["schema"] is None
        assert (await _entry("fwd-map"))["schema"] == {"type": "array"}
        assert (await _entry("cb-entry"))["schema"] is None

        # R1 assertions
        assert await _entry("deferred-entry") == {
            "entry_node_id": "e",
            "accepts_input": True,
            "mode": "contract",
            "type": "DeferredAlias",
            "schema": None,
        }
        assert await _entry("deferred-map") == {
            "entry_node_id": "e",
            "accepts_input": True,
            "mode": "map",
            "type": "list[DeferredAlias]",
            "schema": {"type": "array"},
        }
        assert await _entry("rec-alias-entry") == {
            "entry_node_id": "e",
            "accepts_input": True,
            "mode": "contract",
            "type": "RecursiveOpaqueTuple",
            "schema": None,
        }
        assert await _entry("rec-alias-map") == {
            "entry_node_id": "e",
            "accepts_input": True,
            "mode": "map",
            "type": "list[RecursiveOpaqueTuple]",
            "schema": {"type": "array"},
        }

        # R3 assertions: ordinary entry omits schema, Map entry keeps basic array shape, zero dangling $ref
        assert (await _entry("rec-tuple-entry"))["schema"] is None
        assert (await _entry("rec-tuple-map"))["schema"] == {"type": "array"}

        # Unschemable generic containers omit schema on ordinary entry rather than parsing type args
        assert (await _entry("opaque-list"))["schema"] is None
        assert (await _entry("opaque-dict"))["schema"] is None

        # Non-finite float default omits schema rather than crashing or emitting NaN
        assert (await _entry("nan-default"))["schema"] is None

        # End-to-end native execution succeeds for R1/R3/opaque/unvalidated workflows!
        handle = CustomOpaque()
        pair = (RecursiveTree("root", []), handle)
        assert (
            await host.run(
                await host.create_invocation(
                    "deferred-entry", version="1", input=handle
                )
            )
        ).outputs["e"] is handle
        assert (
            await host.run(
                await host.create_invocation("rec-alias-entry", version="1", input=pair)
            )
        ).outputs["e"] == pair
        assert (
            await host.run(
                await host.create_invocation("rec-tuple-map", version="1", input=[pair])
            )
        ).outputs["e"] == [pair]
        assert (
            await host.run(
                await host.create_invocation(
                    "int-native", version="1", input="native-str"
                )
            )
        ).outputs == {"e": "native-str"}


async def test_p1_broken_class_attr_annotation_workflow_ir_ordinary_and_map() -> None:
    """P1 regression: __class__ throwing annotation in ordinary & Map Workflow/WorkflowIR."""
    broken_in = BrokenClassAttr()
    broken_out = BrokenClassAttr()
    ordinary_op = Operator(
        "broken-class-op",
        lambda x: x,
        contract=OperatorContract(input=broken_in, output=broken_out),
    )
    map_op = Operator(
        "broken-class-map-op",
        lambda x: x,
        contract=OperatorContract(input=broken_in, output=int),
    )

    ordinary_wf = Workflow("p1-ordinary-wf", (Node("e", ordinary_op),), ())
    ordinary_ir = WorkflowCompiler().compile(
        Workflow("p1-ordinary-ir", (Node("e", ordinary_op),), ())
    )
    map_wf = Workflow("p1-map-wf", (Node("e", map_op, map=Map(max_concurrency=2)),), ())
    map_ir = WorkflowCompiler().compile(
        Workflow("p1-map-ir", (Node("e", map_op, map=Map(max_concurrency=2)),), ())
    )

    async with Host() as host:
        await host.register(ordinary_wf)
        await host.register(ordinary_ir)
        await host.register(map_wf)
        await host.register(map_ir)

        for wid in ("p1-ordinary-wf", "p1-ordinary-ir"):
            meta = await host.get_workflow_metadata(wid, "1")
            assert json.loads(json.dumps(meta, allow_nan=False)) == meta
            assert get_entry_input(meta) == {
                "entry_node_id": "e",
                "accepts_input": True,
                "mode": "contract",
                "type": "BrokenClassAttr",
                "schema": None,
            }
            sentinel = object()
            res = await host.run(
                await host.create_invocation(wid, version="1", input=sentinel)
            )
            assert res.outputs["e"] is sentinel

        for wid in ("p1-map-wf", "p1-map-ir"):
            meta = await host.get_workflow_metadata(wid, "1")
            assert json.loads(json.dumps(meta, allow_nan=False)) == meta
            assert get_entry_input(meta) == {
                "entry_node_id": "e",
                "accepts_input": True,
                "mode": "map",
                "type": "list[BrokenClassAttr]",
                "schema": {"type": "array"},
            }
            items = [object(), object()]
            res = await host.run(
                await host.create_invocation(wid, version="1", input=items)
            )
            assert res.outputs["e"] == items


async def test_single_source_queries_graph_definitions_and_multi_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.metadata as metadata_mod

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

    async with Host([wf]) as host:
        # Subsequent list/metadata/entry/graph/definition queries must NOT re-invoke Pydantic TypeAdapter!
        def _forbid_schema(_annotation: Any) -> None:
            raise AssertionError("Schema generator must not run during queries")

        monkeypatch.setattr(metadata_mod, "_pydantic_schema", _forbid_schema)

        meta = await host.get_workflow_metadata("multi-view", "1.2")
        [info] = (await host.list_workflows()).items

    summary = workflow_summary(meta, runnable=True)
    graph = workflow_graph(meta, runnable=True)

    assert (
        info.workflow_id,
        info.version,
        info.failure_policy,
        list(info.entry_node_ids),
        list(info.exit_node_ids),
        info.node_count,
        info.edge_count,
        info.loop_count,
        info.group_count,
        info.runnable,
    ) == (
        summary["workflow_id"],
        summary["version"],
        summary["failure_policy"],
        summary["entry_node_ids"],
        summary["exit_node_ids"],
        summary["node_count"],
        summary["edge_count"],
        summary["loop_count"],
        summary["group_count"],
        summary["runnable"],
    )
    assert workflow_summary(meta)["runnable"] is False
    assert summary == {
        "workflow_id": "multi-view",
        "version": "1.2",
        "failure_policy": "continue_running_node",
        "entry_node_ids": ["entry_zero", "entry_batch"],
        "exit_node_ids": ["sink"],
        "node_count": 4,
        "edge_count": 3,
        "loop_count": 0,
        "group_count": 1,
        "runnable": True,
    }

    assert workflow_graph(meta)["runnable"] is False
    assert graph["nodes"] == [
        {"id": "entry_zero", "operator_id": "z", "mapped": False},
        {"id": "entry_batch", "operator_id": "b", "mapped": True},
        {"id": "sub/work", "operator_id": "work-op", "mapped": False},
        {"id": "sink", "operator_id": "s", "mapped": False},
    ]
    assert graph["edges"] == [
        {
            "id": "e1",
            "source": "entry_zero",
            "target": "sub/work",
            "conditional": False,
            "is_control_edge": False,
        },
        {
            "id": "e2",
            "source": "entry_batch",
            "target": "sink",
            "conditional": True,
            "is_control_edge": False,
        },
        {
            "id": "e3",
            "source": "sub/work",
            "target": "sink",
            "conditional": False,
            "is_control_edge": False,
        },
    ]
    assert graph["groups"] == meta["groups"]
    # Graph is lightweight: no contract/schemas or detailed hook names on nodes/edges.
    for gnode in graph["nodes"]:
        assert "contract" not in gnode
        assert "input_mapping" not in gnode
    for gedge in graph["edges"]:
        assert "condition" not in gedge

    # Definition queries agree with single Metadata source.
    assert get_definition(meta, "workflow") == meta
    assert get_definition(meta, "node", "sink")["id"] == "sink"
    assert get_definition(meta, "edge", "e2")["id"] == "e2"
    group_id = meta["groups"][0]["id"]
    assert get_definition(meta, "group", group_id)["id"] == group_id

    with pytest.raises(ValueError, match="workflow"):
        get_definition(meta, "workflow", "extra")
    with pytest.raises(ValueError, match="Unknown definition kind"):
        get_definition(meta, "bad", "id")  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        get_definition(meta, "node", "missing")
    with pytest.raises(KeyError):
        get_definition(meta, "edge", "missing")
    with pytest.raises(KeyError):
        get_definition(meta, "group", "missing")

    # Multi-entry selection rules.
    entries = get_entry_inputs(meta)
    assert entries == [
        {
            "entry_node_id": "entry_zero",
            "accepts_input": False,
            "mode": "none",
            "type": None,
            "schema": None,
        },
        {
            "entry_node_id": "entry_batch",
            "accepts_input": True,
            "mode": "map",
            "type": "list[str]",
            "schema": {"items": {"type": "string"}, "type": "array"},
        },
    ]
    assert get_entry_input(meta, "entry_batch") == entries[1]
    assert get_entry_input(meta, "entry_zero") == entries[0]

    with pytest.raises(ValueError, match="multiple entries"):
        get_entry_input(meta)
    with pytest.raises(ValueError, match="not a structural entry"):
        get_entry_input(meta, "sink")
