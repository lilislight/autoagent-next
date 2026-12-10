"""Phase 4.3.3 Native Data Model behavior, R1/R2 regressions, and preserved isolation."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    ContractError,
    Edge,
    InputMappingContext,
    Invocation,
    JsonValue,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    Suspension,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    ValueContract,
    Workflow,
    serialize_value,
)


class ItemModel(BaseModel):
    name: str
    tags: list[str]
    scores: dict[str, int]

    def headline(self) -> str:
        return f"{self.name}:{len(self.tags)}:{sum(self.scores.values())}"


class AliasPacket(BaseModel):
    model_config = ConfigDict(extra="allow", validate_default=True)
    name: str = Field(alias="wireName", serialization_alias="exportedName")
    child: ItemModel | None = None
    metadata: JsonValue = None

    def display(self) -> str:
        return f"{self.name}({getattr(self, 'note', '')})"


class SummaryRecord(TypedDict):
    a: int
    b: int


class FullSink:
    runtime_event_enabled = True
    user_event_enabled = True
    runtime_level: RuntimeEventLevel = "full"

    def __init__(self) -> None:
        self.runtime_events: list[RuntimeEvent] = []
        self.user_events: list[UserEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        self.runtime_events.append(event)

    def append_user_event(self, event: UserEvent) -> None:
        self.user_events.append(event)


async def test_all_hooks_event_mappers_and_results_receive_native_python_and_pydantic_objects() -> (
    None
):
    observed: dict[str, Any] = {}

    def produce(value: ItemModel) -> ItemModel:
        value.tags.append("op")
        return value

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        out = ctx.output
        assert type(out) is ItemModel
        assert isinstance(out, ItemModel)
        assert type(out.tags) is list
        assert type(out.scores) is dict
        assert out.headline() == "alpha:2:5"
        assert json.loads(out.model_dump_json()) == out.model_dump()
        assert (out.scores | {"bonus": 1}) == {"a": 2, "b": 3, "bonus": 1}
        assert type(out.tags[:1]) is list
        observed["output_binding"] = out.headline()
        return ContextPatch(
            set={"snapshot": {"tags": list(out.tags), "scores": dict(out.scores)}}
        )

    def route(ctx: ConditionContext) -> bool:
        assert type(ctx.output) is ItemModel
        assert type(ctx.context["snapshot"]) is dict
        assert type(ctx.context["snapshot"]["tags"]) is list
        assert json.dumps(ctx.context["snapshot"])
        assert ctx.output.headline() == "alpha:2:5"
        observed["condition"] = ctx.output.model_dump()["name"]
        return True

    def map_inputs(ctx: InputMappingContext) -> list[ItemModel]:
        upstream = ctx.incoming["to_map"]
        assert type(upstream) is ItemModel
        assert upstream.headline() == "alpha:2:5"
        observed["input_mapping"] = upstream.model_dump_json()
        return [upstream, upstream]

    def stream_op(item: ItemModel) -> Iterator[ItemModel]:
        item.tags.append("mutated_in_op")
        yield ItemModel(name=item.name, tags=list(item.tags), scores=dict(item.scores))

    class ModelReducer:
        def initial(self, ctx: StreamContext) -> list[str]:
            assert type(ctx.input) is ItemModel
            assert ctx.input.headline() == "alpha:2:5"
            observed["stream_initial"] = ctx.input.headline()
            return []

        def add(
            self, ctx: StreamContext, state: list[str], chunk: ItemModel
        ) -> list[str]:
            assert type(chunk) is ItemModel
            assert type(chunk.tags) is list and type(chunk.scores) is dict
            assert chunk.headline() == "alpha:3:5"
            state.append(chunk.headline())
            return state

        def finish(self, ctx: StreamContext, state: list[str]) -> ItemModel:
            return ItemModel(name="reduced", tags=state, scores={"count": len(state)})

    def aggregate(ctx: AggregationContext) -> dict[str, Any]:
        for inp in ctx.inputs:
            assert type(inp) is ItemModel
            assert inp.tags == ["init", "op"]
        for out in ctx.outputs:
            assert type(out) is ItemModel
            assert out.headline() == "reduced:1:1"
        return {
            "inputs": [item.model_dump() for item in ctx.inputs],
            "outputs": [item.model_dump() for item in ctx.outputs],
        }

    def map_user_event(ctx: UserEventContext) -> UserEventSpec:
        assert type(ctx.value) is ItemModel and type(ctx.value.tags) is list
        observed["user_event_mapper"] = ctx.value.headline()
        return UserEventSpec("item_seen", ctx.value.model_dump())

    sink = FullSink()
    workflow = Workflow(
        "native-hooks",
        (
            Node(
                "start",
                Operator("produce", produce),
                output_binding=bind,
                user_events=UserEvents(node_output=map_user_event),
            ),
            Node(
                "mapped",
                Operator("stream_op", stream_op),
                input_mapping=map_inputs,
                stream=Stream(ModelReducer()),
                map=Map(2, aggregate=aggregate),
            ),
        ),
        (Edge("to_map", "start", "mapped", condition=route),),
    )
    external = ItemModel(name="alpha", tags=["init"], scores={"a": 2, "b": 3})
    result = await Invocation(workflow, input=external, event_sink=sink).run()
    assert result.state.status == "completed", result.errors
    assert external.tags == ["init"]
    assert observed["output_binding"] == "alpha:2:5"
    assert observed["condition"] == "alpha"
    assert observed["stream_initial"] == "alpha:2:5"
    assert observed["user_event_mapper"] == "alpha:2:5"
    assert type(sink.user_events[0].payload) is dict
    # Result reads still return independent copies in Phase 4.3.3.
    first_read = result.outputs["mapped"]
    first_read["inputs"].clear()
    assert len(result.outputs["mapped"]["inputs"]) == 2


async def test_r1_hooks_normalize_mapping_views_for_typed_dict_and_dict_contracts() -> (
    None
):
    class ReadOnlyView(Mapping[str, int]):
        def __init__(self, data: dict[str, int]) -> None:
            self._data = data

        def __getitem__(self, key: str) -> int:
            return self._data[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    def return_context(ctx: InputMappingContext) -> dict[str, int]:
        return ctx.context  # type: ignore[return-value]

    def return_nested_context(ctx: InputMappingContext) -> dict[str, dict[str, int]]:
        return {"snap": ctx.context, "custom": ReadOnlyView({"x": 5})}  # type: ignore[dict-item]

    def return_typed_dict(ctx: InputMappingContext) -> SummaryRecord:
        return MappingProxyType({"a": ctx.context["a"], "b": ctx.context["b"]})  # type: ignore[return-value]

    def sum_dict(data: dict[str, int]) -> int:
        assert type(data) is dict
        return sum(data.values())

    def sum_nested(data: dict[str, dict[str, int]]) -> int:
        assert type(data) is dict
        assert type(data["snap"]) is dict and type(data["custom"]) is dict
        return sum(data["snap"].values()) + data["custom"]["x"]

    def sum_record(data: SummaryRecord) -> int:
        assert type(data) is dict
        return data["a"] + data["b"]

    wf = Workflow(
        "r1-hook-mapping-norm",
        (
            Node("n1", Operator("s1", sum_dict), input_mapping=return_context),
            Node("n2", Operator("s2", sum_nested), input_mapping=return_nested_context),
            Node("n3", Operator("s3", sum_record), input_mapping=return_typed_dict),
        ),
        (Edge("e1", "n1", "n2"), Edge("e2", "n2", "n3")),
    )
    result = await Invocation(wf, input=0, context={"a": 3, "b": 4}).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == {"n3": 7}

    # Direct ValueContract.capture() still rejects non-dict MappingProxyType
    # for strict dict[str, int], matching Phase 4.3.2 semantics.
    with pytest.raises(ContractError):
        ValueContract(dict[str, int]).capture(MappingProxyType({"a": 1}))
    assert ValueContract(dict[str, int]).capture_hook_value(
        MappingProxyType({"a": 1})
    ) == {"a": 1}


async def test_r2_dto_extras_preserved_and_field_or_alias_shadowing_rejected() -> None:
    contract = ValueContract(AliasPacket)

    # Legal extra is preserved natively with real Pydantic attributes & methods.
    captured = contract.capture({"wireName": "pkt", "note": "hello"})
    assert type(captured) is AliasPacket
    assert captured.name == "pkt" and captured.note == "hello"
    assert captured.display() == "pkt(hello)"

    # Shadowing via existing model instance -> rejected.
    shadowed_model = AliasPacket.model_validate(
        {"name": "pkt", "wireName": "extra"}, by_alias=False, by_name=True
    )
    with pytest.raises(ContractError, match="shadow"):
        contract.capture(shadowed_model)
    with pytest.raises(ContractError, match="shadow"):
        contract.serialize(shadowed_model)

    # Shadowing via raw dict in capture() -> rejected (wireName matches alias, name lands in extra).
    with pytest.raises(ContractError, match="shadow"):
        contract.capture({"name": "pkt", "wireName": "other"})

    # Shadowing via raw JSON record in deserialize() -> rejected (name matches field, wireName lands in extra).
    with pytest.raises(ContractError, match="shadow"):
        contract.deserialize({"name": "pkt", "wireName": "extra"})

    # Model hidden inside extra (even when aliased to a typed field dict) -> rejected.
    class Holder(BaseModel):
        model_config = ConfigDict(extra="allow", validate_default=True)
        typed_items: dict[str, ItemModel]

    item = ItemModel(name="x", tags=["t"], scores={"a": 1})
    shared_typed = {"k": item}
    holder = Holder(typed_items=shared_typed, leaked=shared_typed)
    with pytest.raises(ContractError, match="untyped"):
        ValueContract(Holder).capture(holder)


async def test_stream_chunk_reuse_and_parallel_direct_edge_sharing_isolation() -> None:
    seen_in_conditions: list[ItemModel] = []
    attempts: list[list[str]] = []

    def yield_reused_models(_: int) -> Iterator[ItemModel]:
        buf = ItemModel(name="m0", tags=["t0"], scores={"s": 0})
        for i in range(3):
            buf.name = f"m{i}"
            buf.tags[0] = f"t{i}"
            buf.scores["s"] = i
            yield buf
        buf.name = "corrupted"
        buf.tags.append("corrupted")

    class KeepModels:
        def initial(self, ctx: StreamContext) -> list[ItemModel]:
            return []

        def add(
            self, ctx: StreamContext, state: list[ItemModel], chunk: ItemModel
        ) -> list[ItemModel]:
            assert type(chunk) is ItemModel
            state.append(chunk)
            return state

        def finish(self, ctx: StreamContext, state: list[ItemModel]) -> ItemModel:
            return ItemModel(
                name=",".join(m.name for m in state),
                tags=[m.tags[0] for m in state],
                scores={"total": sum(m.scores["s"] for m in state)},
            )

    def record_output(ctx: ConditionContext) -> bool:
        assert type(ctx.output) is ItemModel
        seen_in_conditions.append(ctx.output)
        return True

    def flaky_branch(item: ItemModel) -> list[str]:
        attempts.append(list(item.tags))
        item.tags.append(f"attempt-{len(attempts)}")
        if len(attempts) == 1:
            raise ValueError("retry")
        return list(item.tags)

    def peer_branch(item: ItemModel) -> list[str]:
        item.tags.append("peer")
        return list(item.tags)

    wf = Workflow(
        "stream-and-parallel-native",
        (
            Node(
                "stream",
                Operator("gen", yield_reused_models),
                stream=Stream(KeepModels()),
            ),
            Node("b1", Operator("flaky", flaky_branch), retry=RetryPolicy(2)),
            Node("b2", Operator("peer", peer_branch)),
        ),
        (
            Edge("e1", "stream", "b1", condition=record_output),
            Edge("e2", "stream", "b2", condition=record_output),
        ),
    )
    res = await Invocation(wf, input=0).run()
    assert res.state.status == "completed", res.errors
    assert seen_in_conditions[0] is seen_in_conditions[1]
    assert seen_in_conditions[0].name == "m0,m1,m2"
    assert attempts == [["t0", "t1", "t2"], ["t0", "t1", "t2"]]
    assert res.outputs["b1"] == ["t0", "t1", "t2", "attempt-2"]
    assert res.outputs["b2"] == ["t0", "t1", "t2", "peer"]


async def test_repeated_references_and_map_full_events_and_suspension_isolation() -> (
    None
):
    # Layered DAG with 4^6 = 4096 logical paths from 7 unique objects must capture in O(V).
    node: Any = {"leaf": [1, 2, 3]}
    for _ in range(6):
        node = [node, node, node, node]

    def inspect_dag(ctx: InputMappingContext) -> int:
        val = ctx.invocation_input
        assert type(val) is list
        assert val[0] is val[1] is val[2] is val[3]
        return len(val)

    def echo_int(v: int) -> int:
        return v

    res_dag = await Invocation(
        Workflow(
            "dag", (Node("a", Operator("id", echo_int), input_mapping=inspect_dag),), ()
        ),
        input=node,
    ).run()
    assert res_dag.outputs == {"a": 4}

    # serialize_value expands repeated aliases into independent detached containers.
    rep = [1]
    encoded = serialize_value({"a": rep, "b": rep})
    encoded["a"].append(2)
    assert encoded["b"] == [1]

    # Map full events keep original input list even after unit slots are released.
    sink = FullSink()

    def ask(v: dict[str, int]) -> Suspension:
        return RuntimeAPI.current().suspend(request={"seen": [v["n"]]}, output=v)

    def cont(out: dict[str, int], resp: dict[str, int]) -> dict[str, int]:
        return {"sum": out["n"] + resp["add"]}

    wf_map = Workflow(
        "map-susp-full",
        (Node("work", Operator("ask", ask, continuations={"cont": cont}), map=Map(2)),),
        (),
    )
    inv = Invocation(wf_map, input=[{"n": 1}, {"n": 2}], event_sink=sink)
    stopped = await inv.run()
    assert stopped.state.status == "suspended"
    # SuspensionInfo.request still returns an isolated copy in Phase 4.3.3.
    first_info = next(iter(stopped.state.suspensions.values()))
    req1 = first_info.request
    req1["seen"].append(999)
    assert len(first_info.request["seen"]) == 1

    final = await inv.resume({sid: {"add": 10} for sid in stopped.state.suspensions})
    assert final.state.status == "completed"
    assert final.outputs == {"work": [{"sum": 11}, {"sum": 12}]}
    created = sink.runtime_events[0]
    assert created.event_type == "InvocationCreated"
    assert created.data["input"] == [{"n": 1}, {"n": 2}]
