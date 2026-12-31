"""Metadata completeness, stage output deduplication, loops, SubWorkflow groups, and JSON purity tests."""

from __future__ import annotations

import functools
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Map,
    Node,
    Operator,
    OperatorContract,
    OutputBindingContext,
    RetryPolicy,
    Stream,
    StreamContext,
    SubWorkflow,
    Suspension,
    TimeoutPolicy,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    Host,
    extract_workflow_metadata,
    get_definition,
    get_entry_input,
)


@dataclass
class ChunkBatch:
    tokens: list[str]
    total: int


@dataclass
class AggregatedReport:
    batches: int
    merged: str


def _never_run(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError(
        "Business code must never execute during registration or metadata query."
    )


class _TrapCallable:
    def __init__(self) -> None:
        self.armed = False

    def __call__(self, value: int) -> str:
        raise AssertionError("Callable instance must not execute.")

    def __getattr__(self, name: str) -> Any:
        if not self.armed and (
            (name.startswith("__") and name.endswith("__")) or name == "_partialmethod"
        ):
            raise AttributeError(name)
        raise AssertionError(f"Unexpected instance attribute lookup: {name!r}")


class _TrapReducer:
    def __init__(self) -> None:
        self.armed = False

    def initial(self, ctx: StreamContext) -> list[str]:
        raise AssertionError("StreamReducer.initial must not execute.")

    def add(self, ctx: StreamContext, state: list[str], chunk: str) -> list[str]:
        raise AssertionError("StreamReducer.add must not execute.")

    def finish(self, ctx: StreamContext, state: list[str]) -> ChunkBatch:
        raise AssertionError("StreamReducer.finish must not execute.")

    def __getattr__(self, name: str) -> Any:
        if not self.armed and name in ("initial", "add", "finish"):
            raise AttributeError(name)
        raise AssertionError(f"Unexpected reducer attribute lookup: {name!r}")


class _BrokenAnnotation:
    """Native object whose __repr__, __str__, and __eq__ all raise RuntimeError."""

    def __repr__(self) -> str:
        raise RuntimeError("repr unavailable")

    def __str__(self) -> str:
        raise RuntimeError("str unavailable")

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("eq unavailable")


class _BadInt(int):
    def __int__(self) -> int:
        raise RuntimeError("__int__ unavailable")


class _BadFloat(float):
    def __float__(self) -> float:
        raise RuntimeError("__float__ unavailable")


class _Service:
    async def fetch(self, query: str) -> int | Suspension:
        raise AssertionError("Bound method handler must not execute.")

    def on_resume(self, state: dict[str, int], approval: bool) -> int:
        raise AssertionError("Continuation must not execute.")

    async def stream_resume(self, state: int, prompt: str) -> AsyncIterator[str]:
        raise AssertionError("Streaming continuation must not execute.")
        yield prompt  # pragma: no cover


def _zero_trigger() -> None:
    raise AssertionError("Zero-arg trigger must not execute.")


def _partial_base(prefix: str, item: int) -> str:
    raise AssertionError("Partial target must not execute.")


def _sync_stream(seed: int) -> Iterator[str]:
    raise AssertionError("Generator must not execute.")
    yield str(seed)  # pragma: no cover


def _map_input(ctx: InputMappingContext) -> int:
    raise AssertionError("InputMapping must not execute.")


def _bind_output(ctx: OutputBindingContext) -> ContextPatch | None:
    raise AssertionError("OutputBinding must not execute.")


def _aggregate_batches(ctx: AggregationContext) -> AggregatedReport:
    raise AssertionError("Aggregation must not execute.")


def _sum_ints(ctx: AggregationContext) -> int:
    raise AssertionError("Same-type aggregation must not execute.")


def _edge_guard(ctx: ConditionContext) -> bool:
    raise AssertionError("Condition must not execute.")


def _on_chunk_event(ctx: UserEventContext) -> UserEventSpec | None:
    raise AssertionError("UserEventMapper[chunk] must not execute.")


def _on_node_output_event(ctx: UserEventContext) -> UserEventSpec | None:
    raise AssertionError("UserEventMapper[node_output] must not execute.")


def _on_error_event(ctx: UserEventContext) -> UserEventSpec | None:
    raise AssertionError("UserEventMapper[error] must not execute.")


@dataclass
class _ModelWithFactory:
    items: list[int] = field(default_factory=_never_run)


def _assert_pure_json_primitives(value: Any) -> None:
    """Recursively assert value contains only built-in JSON primitives (no callables, IRs, types)."""
    if value is None or type(value) in (bool, int, float, str):
        return
    if type(value) is list:
        for item in value:
            _assert_pure_json_primitives(item)
        return
    if type(value) is dict:
        for k, v in value.items():
            assert type(k) is str, f"Non-str dict key: {type(k)!r}"
            _assert_pure_json_primitives(v)
        return
    raise AssertionError(f"Non-JSON primitive found in metadata: {type(value)!r}")


async def test_complete_metadata_extraction_and_zero_business_execution() -> None:
    service = _Service()
    trap_callable = _TrapCallable()
    trap_reducer = _TrapReducer()

    workflow = Workflow(
        id="full-featured",
        version="2026.12",
        failure_policy="continue_running_branch",
        nodes=(
            Node(
                "ask",
                Operator(
                    "interactive-op",
                    service.fetch,
                    continuations={"approved": service.on_resume},
                ),
                output_binding=_bind_output,
                retry=RetryPolicy(
                    max_attempts=3,
                    backoff_seconds=1.5,
                    retry_on=(TimeoutError, ValueError),
                ),
                timeout=TimeoutPolicy(seconds=30.0),
                user_events=UserEvents(
                    node_output=_on_node_output_event,
                    error=_on_error_event,
                ),
            ),
            Node(
                "gate", Operator("trigger-op", _zero_trigger), user_events=UserEvents()
            ),
            Node(
                "stream_workers",
                Operator("stream-op", _sync_stream),
                input_mapping=_map_input,
                map=Map(max_concurrency=4, aggregate=_aggregate_batches),
                stream=Stream(reducer=trap_reducer),
                user_events=UserEvents(chunk=_on_chunk_event),
            ),
            Node(
                "same_type_map",
                Operator("int-step", lambda x: 1, contract=OperatorContract(int, int)),
                input_mapping=_map_input,
                map=Map(max_concurrency=2, aggregate=_sum_ints),
            ),
            Node(
                "format_item",
                Operator("partial-op", functools.partial(_partial_base, "item:")),
                input_mapping=_map_input,
            ),
            Node(
                "trap_finish",
                Operator("trap-op", trap_callable),
                input_mapping=_map_input,
            ),
            Node(
                "factory_model",
                Operator(
                    "factory-op",
                    lambda payload: 0,
                    contract=OperatorContract(input=_ModelWithFactory, output=int),
                ),
                input_mapping=_map_input,
            ),
        ),
        edges=(
            Edge("e_ask_gate", "ask", "gate", condition=_edge_guard),
            Edge("e_gate_stream", "gate", "stream_workers"),
            Edge("e_stream_same", "stream_workers", "same_type_map"),
            Edge("e_same_format", "same_type_map", "format_item"),
            Edge("e_format_trap", "format_item", "trap_finish"),
            Edge("e_trap_model", "trap_finish", "factory_model"),
        ),
    )

    ir = WorkflowCompiler().compile(workflow)
    # Armed __getattr__ traps confirm Host never probes instance attributes during extraction.
    trap_callable.armed = True
    trap_reducer.armed = True

    async with Host() as host:
        await host.register(ir)
        meta = await host.get_workflow_metadata("full-featured", "2026.12")
        assert extract_workflow_metadata(ir) == meta

    _assert_pure_json_primitives(meta)
    assert json.loads(json.dumps(meta, allow_nan=False)) == meta

    assert meta["workflow_id"] == "full-featured"
    assert meta["version"] == "2026.12"
    assert meta["failure_policy"] == "continue_running_branch"
    assert meta["entry_node_ids"] == ["ask"]
    assert meta["exit_node_ids"] == ["factory_model"]
    assert meta["loop_regions"] == []
    assert meta["groups"] == []

    # 1. Interactive async node with continuation, retry, timeout, output_binding, user_events.
    ask = get_definition(meta, "node", "ask")
    assert ask["operator_id"] == "interactive-op"
    assert ask["entry"] == {
        "name": "_Service.fetch",
        "is_async": True,
        "stream_kind": None,
    }
    assert ask["contract"] == {
        "accepts_input": True,
        "input": {"type": "str", "schema": {"type": "string"}},
        "output": {"type": "int", "schema": {"type": "integer"}},
        "chunk": None,
    }
    # Same-stage outputs are not duplicated; absent configs are omitted.
    assert "unit_output_type" not in ask
    assert "output_type" not in ask
    assert "input_mapping" not in ask
    assert "map" not in ask
    assert "stream" not in ask
    assert ask["continuations"] == [
        {
            "name": "approved",
            "inputs": ["dict", "bool"],
            "is_async": False,
            "stream_kind": None,
        }
    ]
    assert ask["output_binding"] == "_bind_output"
    assert ask["retry"] == {
        "max_attempts": 3,
        "backoff_seconds": 1.5,
        "retry_on": ["TimeoutError", "ValueError"],
    }
    assert ask["timeout"] == {"seconds": 30.0}
    assert ask["user_events"] == {
        "node_output": "_on_node_output_event",
        "error": "_on_error_event",
    }

    # 2. Zero-arg target node, control edge, and empty UserEvents omitted.
    gate = get_definition(meta, "node", "gate")
    assert gate["contract"]["accepts_input"] is False
    assert gate["contract"]["input"] is None
    assert gate["contract"]["output"] == {"type": "None", "schema": {"type": "null"}}
    assert "user_events" not in gate

    e_ask_gate = get_definition(meta, "edge", "e_ask_gate")
    assert e_ask_gate == {
        "id": "e_ask_gate",
        "source": "ask",
        "target": "gate",
        "condition": "_edge_guard",
        "is_control_edge": True,
    }
    e_gate_stream = get_definition(meta, "edge", "e_gate_stream")
    assert e_gate_stream == {
        "id": "e_gate_stream",
        "source": "gate",
        "target": "stream_workers",
        "is_control_edge": False,
    }

    # 3. Streaming + Map + Aggregation preserves distinct contract/unit/node outputs.
    stream_node = get_definition(meta, "node", "stream_workers")
    assert stream_node["entry"] == {
        "name": "_sync_stream",
        "is_async": False,
        "stream_kind": "sync",
    }
    assert stream_node["contract"]["chunk"] == {
        "type": "str",
        "schema": {"type": "string"},
    }
    assert stream_node["contract"]["output"] == {"type": "Any", "schema": None}
    assert stream_node["unit_output_type"]["type"] == "ChunkBatch"
    assert stream_node["unit_output_type"]["schema"]["type"] == "object"
    assert stream_node["output_type"]["type"] == "AggregatedReport"
    assert stream_node["output_type"]["schema"]["type"] == "object"
    assert stream_node["map"] == {
        "max_concurrency": 4,
        "aggregate": "_aggregate_batches",
    }
    assert stream_node["stream"] == {"reducer": "_TrapReducer"}
    assert stream_node["user_events"] == {"chunk": "_on_chunk_event"}

    # 4. Same-type aggregation avoids duplicate output_type.
    same_map = get_definition(meta, "node", "same_type_map")
    assert "unit_output_type" not in same_map
    assert "output_type" not in same_map

    # 5. Partial and callable instance names.
    assert (
        get_definition(meta, "node", "format_item")["entry"]["name"] == "_partial_base"
    )
    assert (
        get_definition(meta, "node", "trap_finish")["entry"]["name"] == "_TrapCallable"
    )

    # 6. No deprecated V2 keys anywhere.
    text = json.dumps(meta, allow_nan=False)
    for forbidden in (
        "revision_id",
        "definition_hash",
        "signal_endpoints",
        "recovery_mode",
        "source_file",
        "capability",
    ):
        assert forbidden not in text


async def test_streaming_continuation_and_map_without_aggregate() -> None:
    service = _Service()

    def _suspend_entry(seed: int) -> Suspension:
        raise AssertionError("Must not execute.")

    wf = Workflow(
        id="stream-and-map",
        nodes=(
            Node(
                "cont_stream",
                Operator(
                    "suspend-stream",
                    _suspend_entry,
                    continuations={"stream": service.stream_resume},
                ),
                stream=Stream(reducer=_TrapReducer()),
            ),
            Node(
                "map_list",
                Operator(
                    "batch",
                    lambda n: ChunkBatch(tokens=[], total=n),
                    contract=OperatorContract(int, ChunkBatch),
                ),
                input_mapping=_map_input,
                map=Map(max_concurrency=3),
            ),
        ),
        edges=(Edge("e1", "cont_stream", "map_list"),),
    )

    async with Host([wf]) as host:
        meta = await host.get_workflow_metadata("stream-and-map", "1")
    cont_node = get_definition(meta, "node", "cont_stream")
    assert cont_node["continuations"] == [
        {
            "name": "stream",
            "inputs": ["int", "str"],
            "is_async": False,
            "stream_kind": "async",
        }
    ]
    assert cont_node["contract"]["chunk"] == {
        "type": "str",
        "schema": {"type": "string"},
    }
    assert cont_node["unit_output_type"]["type"] == "ChunkBatch"

    map_node = get_definition(meta, "node", "map_list")
    assert "unit_output_type" not in map_node
    assert map_node["output_type"]["type"] == "list"
    assert map_node["output_type"]["schema"]["type"] == "array"


async def test_nested_loops_metadata_extraction() -> None:
    step = Operator("step", lambda x: x, contract=OperatorContract(int, int))
    wf = Workflow(
        id="nested-loops",
        nodes=(
            Node("enter", step),
            Node("outer_head", step),
            Node("inner_head", step),
            Node("inner_body", step),
            Node("outer_tail", step),
            Node("done", step),
        ),
        edges=(
            Edge("e_enter", "enter", "outer_head"),
            Edge("e_to_inner", "outer_head", "inner_head"),
            Edge("e_inner_step", "inner_head", "inner_body"),
            Edge("e_inner_back", "inner_body", "inner_head", condition=_edge_guard),
            Edge("e_inner_exit", "inner_body", "outer_tail", condition=_edge_guard),
            Edge("e_outer_back", "outer_tail", "outer_head", condition=_edge_guard),
            Edge("e_outer_exit", "outer_tail", "done", condition=_edge_guard),
        ),
    )

    async with Host([wf]) as host:
        meta = await host.get_workflow_metadata("nested-loops", "1")
    by_header = {loop["header_node_id"]: loop for loop in meta["loop_regions"]}
    assert set(by_header) == {"outer_head", "inner_head"}

    outer = by_header["outer_head"]
    inner = by_header["inner_head"]
    assert outer["parent_loop_region_id"] is None
    assert outer["back_edge_id"] == "e_outer_back"
    assert outer["entry_edge_ids"] == ["e_enter"]
    assert outer["exit_edge_ids"] == ["e_outer_exit"]
    assert outer["node_ids"] == ["outer_head", "inner_head", "inner_body", "outer_tail"]

    assert inner["parent_loop_region_id"] == outer["id"]
    assert inner["back_edge_id"] == "e_inner_back"
    assert inner["entry_edge_ids"] == ["e_to_inner"]
    assert inner["exit_edge_ids"] == ["e_inner_exit"]
    assert inner["node_ids"] == ["inner_head", "inner_body"]


async def test_subworkflow_groups_nested_pruned_deep_and_descriptive_identity() -> None:
    op = Operator("echo", lambda x: x, contract=OperatorContract(int, int))

    # 1. Anti-guessing pruning case: "a/b/x" belongs to sibling placement "a/b", not pruned ("a", "b").
    leaf_b = Workflow("leaf-b", (Node("x", op),), (), version="7")
    branch_a = Workflow(
        "branch-a", (Node("keep", op), SubWorkflow("b", leaf_b)), (), version="3"
    )
    slash_ab = Workflow("slash-ab", (Node("x", op),), (), version="9")
    root_anti_guess = Workflow(
        "anti-guess",
        (
            SubWorkflow("a", branch_a, entry_node_id="keep", exit_node_id="keep"),
            SubWorkflow("a/b", slash_ab),
        ),
        (Edge("link", "a", "a/b"),),
    )

    async with Host() as host:
        ir = WorkflowCompiler().compile(root_anti_guess)
        await host.register(ir)
        meta = await host.get_workflow_metadata("anti-guess", "1")

        assert len(meta["groups"]) == 2
        g_a, g_ab = meta["groups"]
        assert (
            g_a["label"],
            g_a["parent_group_id"],
            g_a["workflow_id"],
            g_a["workflow_version"],
            g_a["node_ids"],
        ) == (
            "a",
            None,
            "branch-a",
            "3",
            ["a/keep"],
        )
        assert (
            g_ab["label"],
            g_ab["parent_group_id"],
            g_ab["workflow_id"],
            g_ab["workflow_version"],
            g_ab["node_ids"],
        ) == (
            "a/b",
            None,
            "slash-ab",
            "9",
            ["a/b/x"],
        )
        assert g_a["id"] != g_ab["id"]
        assert get_definition(meta, "group", g_ab["id"]) == g_ab

        # 2. Ancestor group without direct nodes + multiple placements + descriptive None/0/broken-repr values.
        broken_obj = _BrokenAnnotation()
        child_none_zero = Workflow(None, (Node("work", op),), (), version=0)  # type: ignore[arg-type]
        child_broken_desc = Workflow(
            broken_obj, (Node("work", op),), (), version=broken_obj
        )  # type: ignore[arg-type]
        wrapper = Workflow(
            "wrapper", (SubWorkflow("inner", child_none_zero),), (), version="2"
        )
        multi_nested = Workflow(
            "multi-nested",
            (
                SubWorkflow("first", wrapper),
                SubWorkflow("second", wrapper),
                SubWorkflow("third", child_broken_desc),
            ),
            (Edge("e1", "first", "second"), Edge("e2", "second", "third")),
        )
        await host.register(multi_nested)
        nested_meta = await host.get_workflow_metadata("multi-nested", "1")
        _assert_pure_json_primitives(nested_meta)
        json.dumps(nested_meta, allow_nan=False)

        groups = nested_meta["groups"]
        assert [
            (
                g["label"],
                g["parent_group_id"] is not None,
                g["workflow_id"],
                g["workflow_version"],
                g["node_ids"],
            )
            for g in groups
        ] == [
            ("first", False, "wrapper", "2", []),
            ("inner", True, None, 0, ["first/inner/work"]),
            ("second", False, "wrapper", "2", []),
            ("inner", True, None, 0, ["second/inner/work"]),
            ("third", False, "_BrokenAnnotation", "_BrokenAnnotation", ["third/work"]),
        ]
        assert len({g["id"] for g in groups}) == 5
        assert groups[1]["parent_group_id"] == groups[0]["id"]
        assert groups[3]["parent_group_id"] == groups[2]["id"]

        # 3. Deep nesting (>1000 levels) succeeds iteratively.
        current = Workflow("leaf", (Node("leaf", op),), ())
        depth = 1050
        for idx in range(depth):
            current = Workflow(f"wrap-{idx}", (SubWorkflow(f"g{idx}", current),), ())
        await host.register(current)
        deep_meta = await host.get_workflow_metadata(f"wrap-{depth - 1}", "1")
        assert len(deep_meta["groups"]) == depth
        assert deep_meta["groups"][0]["node_ids"] == []
        assert len(deep_meta["groups"][-1]["node_ids"]) == 1


async def test_broken_repr_and_eq_native_annotation_never_blocks_registration_or_run() -> (
    None
):
    """R2 regression: Core-legal annotations with broken __repr__/__str__/__eq__ must succeed."""
    broken_in = _BrokenAnnotation()
    broken_out = _BrokenAnnotation()

    def _echo(val: Any) -> Any:
        return val

    def _cont(state: Any, resp: Any) -> Any:
        return (state, resp)

    _cont.__annotations__ = {"state": broken_in, "resp": broken_out, "return": Any}

    op = Operator(
        "native-broken",
        _echo,
        contract=OperatorContract(input=broken_in, output=broken_out),
        continuations={"resume": _cont},
    )
    broken_dict_op = Operator(
        "broken-dict-key",
        _echo,
        contract=OperatorContract(input=dict[broken_in, int], output=int),  # type: ignore[misc]
    )
    wf = Workflow("broken-annot-wf", (Node("n", op),), ())
    wf_dict = Workflow("broken-dict-wf", (Node("n", broken_dict_op),), ())

    async with Host([wf, wf_dict]) as host:
        dict_meta = await host.get_workflow_metadata("broken-dict-wf", "1")
        assert get_entry_input(dict_meta)["schema"] is None
        meta = await host.get_workflow_metadata("broken-annot-wf", "1")
        _assert_pure_json_primitives(meta)
        json.dumps(meta, allow_nan=False)

        node = get_definition(meta, "node", "n")
        assert node["contract"]["input"] == {
            "type": "_BrokenAnnotation",
            "schema": None,
        }
        assert node["contract"]["output"] == {
            "type": "_BrokenAnnotation",
            "schema": None,
        }
        assert "unit_output_type" not in node
        assert "output_type" not in node
        assert node["continuations"][0]["inputs"] == [
            "_BrokenAnnotation",
            "_BrokenAnnotation",
        ]

        # Native Core execution still runs normally with arbitrary objects.
        sentinel = object()
        inv_id = await host.create_invocation(
            "broken-annot-wf", version="1", input=sentinel
        )
        result = await host.run(inv_id)
        assert result.outputs["n"] is sentinel


async def test_p2_numeric_subclass_group_metadata_never_calls_user_conversion() -> None:
    """P2 regression: int/float subclasses with failing __int__/__float__ in child Workflow."""
    op = Operator("echo", lambda x: x, OperatorContract(int, int))
    bad_int_child = Workflow(_BadInt(1), (Node("a", op),), (), version=_BadInt(2))  # type: ignore[arg-type]
    bad_float_child = Workflow(
        _BadFloat(1.5),
        (Node("b", op),),
        (),
        version=_BadFloat(2.5),  # type: ignore[arg-type]
    )

    parent_wf = Workflow(
        "p2-wf",
        (
            SubWorkflow("int_sub", bad_int_child),
            SubWorkflow("float_sub", bad_float_child),
        ),
        (Edge("e", "int_sub", "float_sub"),),
        version="1",
    )
    parent_ir = WorkflowCompiler().compile(
        Workflow(
            "p2-ir",
            (
                SubWorkflow("int_sub", bad_int_child),
                SubWorkflow("float_sub", bad_float_child),
            ),
            (Edge("e", "int_sub", "float_sub"),),
            version="1",
        )
    )

    async with Host() as host:
        await host.register(parent_wf)
        await host.register(parent_ir)

        for wid in ("p2-wf", "p2-ir"):
            meta = await host.get_workflow_metadata(wid, "1")
            _assert_pure_json_primitives(meta)
            assert json.loads(json.dumps(meta, allow_nan=False)) == meta
            assert [
                (g["label"], g["workflow_id"], g["workflow_version"], g["node_ids"])
                for g in meta["groups"]
            ] == [
                ("int_sub", "_BadInt", "_BadInt", ["int_sub/a"]),
                ("float_sub", "_BadFloat", "_BadFloat", ["float_sub/b"]),
            ]
            result = await host.run(
                await host.create_invocation(wid, version="1", input=42)
            )
            assert result.outputs == {"float_sub/b": 42}


async def test_returned_metadata_views_are_detached_copies() -> None:
    wf = Workflow(
        "detached",
        (Node("n", Operator("op", lambda x: x, OperatorContract(int, int))),),
        (),
    )
    async with Host([wf]) as host:
        meta = await host.get_workflow_metadata("detached", "1")
        meta["nodes"][0]["contract"]["input"]["schema"]["type"] = "mutated"
        meta["nodes"].clear()

        fresh = await host.get_workflow_metadata("detached", "1")
        assert len(fresh["nodes"]) == 1
        assert fresh["nodes"][0]["contract"]["input"]["schema"]["type"] == "integer"
