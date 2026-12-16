"""Metadata completeness, stage output deduplication, loops, SubWorkflow groups, and purity tests."""

from __future__ import annotations

import functools
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import FrozenInstanceError, dataclass, field
from types import MappingProxyType
from typing import Any

import pytest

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
    WorkflowGroupIR,
    WorkflowIR,
)
from autoagent.core.compiler.ir import HandlerIR, LoopRegionIR, NodeIR
from autoagent.host import (
    TypeDescription,
    WorkflowGroupMetadata,
    WorkflowMetadata,
    WorkflowRegistry,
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
        "Business functions must never execute during registration or metadata query."
    )


class _TrapCallable:
    """Callable object whose __getattr__ explodes if accessed during Host metadata extraction."""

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
    """StreamReducer whose instance __getattr__ traps accidental dynamic probing."""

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
class _ModelWithSideEffectFactory:
    items: list[int] = field(default_factory=_never_run)


def test_complete_metadata_extraction_and_zero_business_execution() -> None:
    service = _Service()

    trigger_op = Operator("trigger-op", _zero_trigger)
    interactive_op = Operator(
        "interactive-op",
        service.fetch,
        continuations={"approved": service.on_resume},
    )
    stream_map_op = Operator("stream-op", _sync_stream)
    partial_op = Operator("partial-op", functools.partial(_partial_base, "item:"))
    trap_callable = _TrapCallable()
    trap_reducer = _TrapReducer()
    callable_obj_op = Operator("trap-op", trap_callable)
    factory_model_op = Operator(
        "factory-op",
        lambda payload: 0,
        contract=OperatorContract(input=_ModelWithSideEffectFactory, output=int),
    )

    workflow = Workflow(
        id="full-featured",
        version="2026.12",
        failure_policy="continue_running_branch",
        nodes=(
            Node(
                "ask",
                interactive_op,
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
            Node("gate", trigger_op, user_events=UserEvents()),
            Node(
                "stream_workers",
                stream_map_op,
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
            Node("format_item", partial_op, input_mapping=_map_input),
            Node("trap_finish", callable_obj_op, input_mapping=_map_input),
            Node("side_effect_model", factory_model_op, input_mapping=_map_input),
        ),
        edges=(
            Edge("e_ask_gate", "ask", "gate", condition=_edge_guard),
            Edge("e_gate_stream", "gate", "stream_workers"),
            Edge("e_stream_same", "stream_workers", "same_type_map"),
            Edge("e_same_format", "same_type_map", "format_item"),
            Edge("e_format_trap", "format_item", "trap_finish"),
            Edge("e_trap_model", "trap_finish", "side_effect_model"),
        ),
    )

    registry = WorkflowRegistry()
    entry = registry.register(workflow)
    # Also verify direct IR registration with armed __getattr__ traps:
    trap_callable.armed = True
    trap_reducer.armed = True
    assert WorkflowMetadata.from_ir(entry.ir) == entry.metadata
    meta = entry.metadata

    assert meta.workflow_id == "full-featured"
    assert meta.version == "2026.12"
    assert meta.failure_policy == "continue_running_branch"
    assert meta.entry_node_ids == ("ask",)
    assert meta.exit_node_ids == ("side_effect_model",)
    assert meta.groups == ()
    assert meta.loop_regions == ()

    # 1. Interactive async node with continuation, retry, timeout, output_binding, user_events.
    ask = meta.get_node("ask")
    assert ask.operator_id == "interactive-op"
    assert ask.entry.name == "_Service.fetch"
    assert ask.entry.is_async is True
    assert ask.entry.stream_kind is None
    assert ask.contract.accepts_input is True
    assert ask.contract.input == TypeDescription("str", {"type": "string"})
    assert ask.contract.output == TypeDescription("int", {"type": "integer"})
    assert ask.contract.chunk is None
    # Same semantics: unit_output and output are NOT duplicated!
    assert ask.unit_output is None
    assert ask.output is None
    assert ask.resolved_unit_output == ask.contract.output
    assert ask.resolved_output == ask.contract.output
    assert len(ask.continuations) == 1
    cont = ask.continuations[0]
    assert cont.name == "approved"
    assert cont.inputs == ("dict[str, int]", "bool")
    assert cont.is_async is False
    assert cont.stream_kind is None
    assert ask.input_mapping is None
    assert ask.output_binding is not None and ask.output_binding.name == "_bind_output"
    assert ask.retry is not None
    assert ask.retry.max_attempts == 3
    assert ask.retry.backoff_seconds == 1.5
    assert ask.retry.retry_on == ("TimeoutError", "ValueError")
    assert ask.timeout is not None and ask.timeout.seconds == 30.0
    assert ask.user_events is not None
    assert ask.user_events.phases == ("node_output", "error")
    assert ask.user_events.mappers["node_output"].name == "_on_node_output_event"
    assert ask.user_events.mappers["error"].name == "_on_error_event"

    # 2. Zero-arg target node & control edge + empty UserEvents normalized to None.
    gate = meta.get_node("gate")
    assert gate.accepts_input is False
    assert gate.contract.input is None
    assert gate.contract.output == TypeDescription("None", {"type": "null"})
    assert gate.user_events is None

    e_ask_gate = meta.get_edge("e_ask_gate")
    assert e_ask_gate.source == "ask"
    assert e_ask_gate.target == "gate"
    assert e_ask_gate.is_conditional is True
    assert (
        e_ask_gate.condition is not None and e_ask_gate.condition.name == "_edge_guard"
    )
    assert e_ask_gate.is_control_edge is True  # gate does not accept input

    e_gate_stream = meta.get_edge("e_gate_stream")
    assert e_gate_stream.is_conditional is False
    assert e_gate_stream.condition is None
    assert e_gate_stream.is_control_edge is False

    # 3. Streaming + Map + Aggregation node preserves all 3 distinct stage outputs!
    stream_node = meta.get_node("stream_workers")
    assert stream_node.entry.name == "_sync_stream"
    assert stream_node.entry.is_async is False
    assert stream_node.entry.stream_kind == "sync"
    assert stream_node.is_streaming is True
    assert stream_node.is_mapped is True
    assert stream_node.contract.input == TypeDescription("int", {"type": "integer"})
    assert stream_node.contract.chunk == TypeDescription("str", {"type": "string"})
    # OperatorContract.output for streaming without explicit contract is Any;
    # unit_output is ChunkBatch (from StreamReducer.finish);
    # output is AggregatedReport (from Map.aggregate).
    assert stream_node.contract.output == TypeDescription("Any", None)
    assert stream_node.unit_output is not None
    assert stream_node.unit_output.display == "ChunkBatch"
    assert stream_node.unit_output.json_schema is not None
    assert stream_node.unit_output.json_schema["type"] == "object"
    assert stream_node.output is not None
    assert stream_node.output.display == "AggregatedReport"
    assert stream_node.output.json_schema is not None
    assert stream_node.output.json_schema["type"] == "object"
    assert stream_node.map is not None
    assert stream_node.map.max_concurrency == 4
    assert (
        stream_node.map.aggregate is not None
        and stream_node.map.aggregate.name == "_aggregate_batches"
    )
    assert (
        stream_node.stream is not None
        and stream_node.stream.reducer.name == "_TrapReducer"
    )
    assert stream_node.user_events is not None
    assert stream_node.user_events.phases == ("chunk",)

    # 4. Map node whose aggregate returns the same type as unit_output avoids duplicate schema.
    same_map = meta.get_node("same_type_map")
    assert same_map.contract.output == TypeDescription("int", {"type": "integer"})
    assert same_map.unit_output is None
    assert same_map.output is None
    assert same_map.resolved_output == TypeDescription("int", {"type": "integer"})

    # 5. Partial & callable instance names.
    assert meta.get_node("format_item").entry.name == "_partial_base"
    assert meta.get_node("trap_finish").entry.name == "_TrapCallable"
    assert meta.get_node("side_effect_model").entry.name == "<lambda>"


def test_streaming_continuation_marks_node_as_streaming() -> None:
    service = _Service()

    def _suspend_entry(seed: int) -> Suspension:
        raise AssertionError("Must not execute.")

    op = Operator(
        "suspend-then-stream",
        _suspend_entry,
        continuations={"stream": service.stream_resume},
    )
    wf = Workflow(
        id="cont-stream",
        nodes=(Node("step", op, stream=Stream(reducer=_TrapReducer())),),
        edges=(),
    )
    meta = WorkflowRegistry([wf]).get_metadata("cont-stream", "1")
    step = meta.get_node("step")
    assert step.entry.stream_kind is None
    assert step.continuations[0].name == "stream"
    assert step.continuations[0].is_async is False
    assert step.continuations[0].stream_kind == "async"
    assert step.continuations[0].inputs == ("int", "str")
    assert step.is_streaming is True
    assert step.contract.chunk == TypeDescription("str", {"type": "string"})
    assert step.unit_output is not None and step.unit_output.display == "ChunkBatch"


def test_map_without_aggregate_and_explicit_streaming_contract_deduplication() -> None:
    # 1. Non-streaming Map without aggregate: unit_output is None, output is list[ChunkBatch].
    item_op = Operator(
        "produce-batch",
        lambda n: ChunkBatch(tokens=[], total=n),
        contract=OperatorContract(input=int, output=ChunkBatch),
    )
    # 2. Streaming with explicit OperatorContract matching StreamReducer.finish:
    #    contract.output is ChunkBatch, unit_output_type is also ChunkBatch -> unit_output is None!
    explicit_stream_op = Operator(
        "explicit-stream",
        _sync_stream,
        contract=OperatorContract(input=int, output=ChunkBatch, chunk=str),
    )
    wf = Workflow(
        id="stage-dedup",
        nodes=(
            Node("mapped_plain", item_op, map=Map(max_concurrency=5)),
            Node(
                "explicit_stream",
                explicit_stream_op,
                input_mapping=_map_input,
                stream=Stream(reducer=_TrapReducer()),
            ),
        ),
        edges=(Edge("e1", "mapped_plain", "explicit_stream"),),
    )
    meta = WorkflowRegistry([wf]).get_metadata("stage-dedup", "1")

    mapped_plain = meta.get_node("mapped_plain")
    assert mapped_plain.contract.output.display == "ChunkBatch"
    assert mapped_plain.unit_output is None
    assert mapped_plain.output is not None
    assert mapped_plain.output.display == "list[ChunkBatch]"
    assert mapped_plain.output.json_schema is not None
    assert mapped_plain.output.json_schema["type"] == "array"

    explicit_stream = meta.get_node("explicit_stream")
    assert explicit_stream.contract.output.display == "ChunkBatch"
    assert explicit_stream.unit_output is None
    assert explicit_stream.output is None
    assert explicit_stream.resolved_unit_output == explicit_stream.contract.output
    assert explicit_stream.resolved_output == explicit_stream.contract.output


def test_deeply_nested_subworkflow_groups_exceeding_recursion_limit() -> None:
    op = Operator("leaf", lambda x: x, contract=OperatorContract(int, int))
    current = Workflow("leaf-wf", (Node("leaf", op),), ())
    depth = 1050
    for idx in range(depth):
        current = Workflow(
            f"wrap-{idx}",
            (SubWorkflow(f"g{idx}", current),),
            (),
        )

    registry = WorkflowRegistry()
    entry = registry.register(current)
    assert len(entry.metadata.groups) == depth
    assert entry.metadata.groups[-1].node_ids != ()
    assert entry.metadata.groups[0].node_ids == ()
    graph_json = json.dumps(
        entry.metadata.to_graph(runnable=True).to_dict(), allow_nan=False
    )
    assert "leaf" in graph_json


def test_nested_loops_metadata_extraction() -> None:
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

    registry = WorkflowRegistry([wf])
    meta = registry.get_metadata("nested-loops", "1")
    assert len(meta.loop_regions) == 2

    by_header = {loop.header_node_id: loop for loop in meta.loop_regions}
    outer = by_header["outer_head"]
    inner = by_header["inner_head"]

    assert outer.parent_loop_region_id is None
    assert outer.back_edge_id == "e_outer_back"
    assert outer.entry_edge_ids == ("e_enter",)
    assert outer.exit_edge_ids == ("e_outer_exit",)
    assert outer.node_ids == (
        "outer_head",
        "inner_head",
        "inner_body",
        "outer_tail",
    )

    assert inner.parent_loop_region_id == outer.id
    assert inner.back_edge_id == "e_inner_back"
    assert inner.entry_edge_ids == ("e_to_inner",)
    assert inner.exit_edge_ids == ("e_inner_exit",)
    assert inner.node_ids == ("inner_head", "inner_body")

    assert registry.get_loop_definition("nested-loops", "1", inner.id) == inner


def test_subworkflow_groups_nested_pruned_and_unambiguous() -> None:
    op = Operator("echo", lambda x: x, contract=OperatorContract(int, int))

    # 1. Anti-guessing pruning scenario from Core SUBWORKFLOW-GROUP-METADATA §3:
    # SubWorkflow "a" selects entry="keep", pruning inner SubWorkflow "b" ("a/b/x").
    # Sibling SubWorkflow "a/b" owns compiled node "a/b/x".
    leaf_b = Workflow("leaf-b", (Node("x", op),), (), version="7")
    branch_a = Workflow(
        "branch-a",
        (Node("keep", op), SubWorkflow("b", leaf_b)),
        (),
        version="3",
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

    registry = WorkflowRegistry()
    ir = WorkflowCompiler().compile(root_anti_guess)
    registry.register(ir)
    meta = registry.get_metadata("anti-guess", "1")

    assert len(meta.groups) == 2
    g_a, g_ab = meta.groups
    assert (
        g_a.label,
        g_a.parent_group_id,
        g_a.workflow_id,
        g_a.workflow_version,
        g_a.node_ids,
    ) == (
        "a",
        None,
        "branch-a",
        "3",
        ("a/keep",),
    )
    assert (
        g_ab.label,
        g_ab.parent_group_id,
        g_ab.workflow_id,
        g_ab.workflow_version,
        g_ab.node_ids,
    ) == (
        "a/b",
        None,
        "slash-ab",
        "9",
        ("a/b/x",),
    )
    assert g_a.id != g_ab.id
    assert registry.get_group_definition("anti-guess", "1", g_ab.id) == g_ab

    # 2. Parent group with no direct nodes (only nested child group) + multiple placements
    #    of the same child Workflow + descriptive empty child workflow_id/version.
    descriptive_child = Workflow("", (Node("work", op),), (), version=" ")
    wrapper_only = Workflow(
        "wrapper",
        (SubWorkflow("inner", descriptive_child),),
        (),
        version="2",
    )
    multi_nested = Workflow(
        "multi-nested",
        (
            SubWorkflow("first", wrapper_only),
            SubWorkflow("second", wrapper_only),
        ),
        (Edge("chain", "first", "second"),),
    )
    nested_meta = registry.register(multi_nested).metadata
    assert [
        (
            g.label,
            g.parent_group_id is not None,
            g.workflow_id,
            g.workflow_version,
            g.node_ids,
        )
        for g in nested_meta.groups
    ] == [
        ("first", False, "wrapper", "2", ()),
        ("inner", True, "", " ", ("first/inner/work",)),
        ("second", False, "wrapper", "2", ()),
        ("inner", True, "", " ", ("second/inner/work",)),
    ]
    group_ids = [g.id for g in nested_meta.groups]
    assert len(set(group_ids)) == 4
    assert nested_meta.groups[1].parent_group_id == nested_meta.groups[0].id
    assert nested_meta.groups[3].parent_group_id == nested_meta.groups[2].id

    # 3. Runtime non-str descriptive child values (e.g. None / 0) accepted by Core are preserved as JSON primitives.
    raw_child = Workflow(None, (Node("w", op),), (), version=0)  # type: ignore[arg-type]
    raw_parent = Workflow("raw-child-parent", (SubWorkflow("box", raw_child),), ())
    raw_group = registry.register(raw_parent).metadata.groups[0]
    assert raw_group.workflow_id is None
    assert raw_group.workflow_version == 0
    assert json.loads(json.dumps(raw_group.to_dict(), allow_nan=False)) == {
        "id": raw_group.id,
        "parent_group_id": None,
        "label": "box",
        "workflow_id": None,
        "workflow_version": 0,
        "node_ids": ["box/w"],
    }


def test_metadata_holds_no_callables_irs_types_or_deprecated_v2_fields() -> None:
    class _StrSub(str):
        pass

    op = Operator(
        _StrSub("op-id"),
        _Service().fetch,
        continuations={_StrSub("resume"): _Service().on_resume},
    )
    wf = Workflow(
        id=_StrSub("purity-wf"),
        nodes=(
            Node(
                _StrSub("n1"),
                op,
                output_binding=_bind_output,
                retry=RetryPolicy(max_attempts=2, retry_on=(RuntimeError,)),
                timeout=TimeoutPolicy(seconds=5.0),
                user_events=UserEvents(node_output=_on_node_output_event),
            ),
        ),
        edges=(),
        version="1",
    )

    registry = WorkflowRegistry([wf])
    meta = registry.get_metadata("purity-wf", "1")
    summary = registry.get_summary("purity-wf", "1")
    graph = registry.get_graph("purity-wf", "1")
    entry_schema = registry.get_entry_input_schema("purity-wf", "1")

    core_ir_classes = (
        Workflow,
        WorkflowIR,
        NodeIR,
        HandlerIR,
        OperatorContract,
        LoopRegionIR,
        WorkflowGroupIR,
        Operator,
        Node,
        Edge,
    )
    allowed_metadata_classes = {
        type(meta),
        type(summary),
        type(graph),
        type(entry_schema),
        type(meta.nodes[0]),
        type(meta.nodes[0].entry),
        type(meta.nodes[0].contract),
        type(meta.nodes[0].contract.input),
        type(meta.nodes[0].continuations[0]),
        type(meta.nodes[0].output_binding),
        type(meta.nodes[0].retry),
        type(meta.nodes[0].timeout),
        type(meta.nodes[0].user_events),
        type(graph.nodes[0]),
        WorkflowGroupMetadata,
    }

    # Walk the entire reachable object graph of all views via gc.get_referents.
    visited: set[int] = set()
    stack: list[Any] = [meta, summary, graph, entry_schema]
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in visited:
            continue
        visited.add(obj_id)

        assert not isinstance(current, type), (
            f"Metadata retained a type object: {current!r}"
        )
        assert not isinstance(current, core_ir_classes), (
            f"Metadata retained a Core object: {current!r}"
        )
        assert not callable(current), f"Metadata retained a callable: {current!r}"
        assert not isinstance(current, _StrSub), (
            f"Metadata retained a user str subclass: {current!r}"
        )

        if isinstance(current, (str, int, float, bool)) or current is None:
            continue
        if isinstance(current, (tuple, list)):
            stack.extend(current)
            continue
        if isinstance(current, (dict, MappingProxyType)):
            stack.extend(current.keys())
            stack.extend(current.values())
            continue
        assert type(current) in allowed_metadata_classes, (
            f"Unexpected object in Metadata graph: {type(current)!r}"
        )
        for slot in getattr(type(current), "__slots__", ()):
            stack.append(getattr(current, slot))

    # Check immutability and detached JSON serialization.
    with pytest.raises(FrozenInstanceError):
        meta.workflow_id = "tampered"  # type: ignore[misc]
    assert meta.nodes[0].contract.input is not None
    assert meta.nodes[0].contract.input.json_schema is not None
    with pytest.raises(TypeError):
        meta.nodes[0].contract.input.json_schema["type"] = "number"  # type: ignore[index]
    assert meta.nodes[0].user_events is not None
    with pytest.raises(TypeError):
        meta.nodes[0].user_events.mappers["chunk"] = meta.nodes[0].output_binding  # type: ignore[index]

    as_dict = meta.to_dict()
    round_tripped = json.loads(json.dumps(as_dict, allow_nan=False))
    assert round_tripped == as_dict

    # Mutating to_dict() output never affects stored Metadata.
    as_dict["nodes"][0]["contract"]["input"]["json_schema"]["type"] = "mutated"
    assert meta.nodes[0].contract.input.json_schema["type"] == "string"

    # Confirm deprecated V2 fields do not exist anywhere in serialized Metadata or Graph.
    serialized_text = json.dumps(
        {
            "meta": meta.to_dict(),
            "summary": summary.to_dict(),
            "graph": graph.to_dict(),
        },
        allow_nan=False,
    )
    for deprecated_key in (
        "revision_id",
        "workflow_revision_id",
        "definition_hash",
        "signal_endpoints",
        "recovery_mode",
        "source_file",
        "capability",
    ):
        assert deprecated_key not in serialized_text
    for edge_dict in meta.to_dict()["edges"]:
        assert "on" not in edge_dict
