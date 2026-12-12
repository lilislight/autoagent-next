"""End-to-end verification of Native Data Model, Zero Defensive Copy, and Ownership."""

from __future__ import annotations

import asyncio
import gc
import weakref
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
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
    Workflow,
    log_runtime_event,
)

from .event_helpers import handlers


class CollectorSink:
    def __init__(
        self,
        *,
        runtime_level: RuntimeEventLevel = "full",
        runtime_enabled: bool = True,
        user_enabled: bool = True,
    ) -> None:
        self.collect_runtime = runtime_enabled
        self.collect_user = user_enabled
        self.runtime_level = runtime_level
        self.runtime_events: list[RuntimeEvent] = []
        self.user_events: list[UserEvent] = []

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.runtime_events.append(event)

    def record_user(self, event: UserEvent) -> None:
        self.user_events.append(event)


async def test_pydantic_default_factory_shared_model_is_never_rebuilt_or_mutated() -> (
    None
):
    """Phase 4.3.3 residual regression: Core must never rebuild or mutate BaseModel.__dict__."""
    pydantic = pytest.importorskip("pydantic")

    class SharedConfig(pydantic.BaseModel):
        tags: list[str]
        nested: dict[str, int]

    external_shared = SharedConfig(tags=["v1"], nested={"k": 1})

    class RequestModel(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="allow")

        name: str
        config: SharedConfig = pydantic.Field(default_factory=lambda: external_shared)
        items: list[dict[str, int]] = pydantic.Field(default_factory=lambda: [{"n": 1}])

        @pydantic.field_validator("name")
        @classmethod
        def non_empty(cls, value: str) -> str:
            if not value:
                raise ValueError("empty")
            return value

        @pydantic.computed_field
        @property
        def summary(self) -> str:
            return f"{self.name}:{len(self.config.tags)}"

        def tag_count(self) -> int:
            return len(self.config.tags)

    req = RequestModel(name="alpha", extra_model=external_shared)
    orig_dict_snapshot = dict(req.__dict__)
    orig_config_id = id(req.config)
    orig_tags_id = id(req.config.tags)
    orig_items_id = id(req.items)

    observed: dict[str, Any] = {}

    def step_a(value: RequestModel) -> RequestModel:
        observed["op_a"] = value
        assert isinstance(value, RequestModel)
        assert value.summary == "alpha:1"
        assert value.tag_count() == 1
        return value

    def bind_a(ctx: OutputBindingContext) -> ContextPatch:
        observed["bind_a"] = ctx.output
        return ContextPatch(set={"req": ctx.output})

    def cond_ab(ctx: ConditionContext) -> bool:
        observed["cond_ab"] = ctx.output
        observed["cond_ctx_req"] = ctx.context["req"]
        return True

    def step_b(value: RequestModel) -> RequestModel:
        observed["op_b"] = value
        return value

    def to_user_event(ctx: UserEventContext) -> UserEventSpec:
        observed["user_mapper"] = ctx.value
        return UserEventSpec("req.done", ctx.value)

    sink = CollectorSink()
    wf = Workflow(
        "pydantic-identity",
        (
            Node(
                "a",
                Operator("a", step_a),
                output_binding=bind_a,
                user_events=UserEvents(node_output=to_user_event),
            ),
            Node("b", Operator("b", step_b)),
        ),
        (Edge("ab", "a", "b", condition=cond_ab),),
    )

    result = await Invocation(wf, input=req, **handlers(sink)).run()
    assert result.state.status == "completed", result.errors

    # Exact identity preserved everywhere — zero reconstruction, zero mutation.
    assert observed["op_a"] is req
    assert observed["bind_a"] is req
    assert observed["cond_ab"] is req
    assert observed["cond_ctx_req"] is req
    assert observed["op_b"] is req
    assert observed["user_mapper"] is req
    assert result.outputs["b"] is req
    assert sink.user_events[0].data is req
    assert req.config is external_shared
    assert id(req.config) == orig_config_id
    assert id(req.config.tags) == orig_tags_id
    assert id(req.items) == orig_items_id
    assert req.__dict__ == orig_dict_snapshot
    assert req.model_extra["extra_model"] is external_shared


async def test_parallel_branches_and_map_share_large_object_without_slot_pollution() -> (
    None
):
    """Map slot clearing must not mutate caller list, upstream list, or Event data."""
    shared_items = [{"id": i, "blob": "x" * 64} for i in range(50)]
    original_snapshot = list(shared_items)
    left_seen: list[int] = []
    right_seen: list[int] = []

    def source(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return items

    async def map_left(item: dict[str, Any]) -> int:
        left_seen.append(id(item))
        await asyncio.sleep(0)
        return item["id"]

    async def read_right(items: list[dict[str, Any]]) -> int:
        await asyncio.sleep(0)
        for item in items:
            right_seen.append(id(item))
        return len(items)

    sink = CollectorSink(user_enabled=False)
    wf = Workflow(
        "parallel-map-share",
        (
            Node("src", Operator("src", source)),
            Node("left", Operator("left", map_left), map=Map(8)),
            Node("right", Operator("right", read_right)),
        ),
        (Edge("e1", "src", "left"), Edge("e2", "src", "right")),
    )
    res = await Invocation(wf, input=shared_items, **handlers(sink)).run()
    assert res.state.status == "completed", res.errors
    assert res.outputs == {"left": list(range(50)), "right": 50}
    # Caller's list and published Full Event lists are untouched by Map slot clearing.
    assert shared_items == original_snapshot
    assert len(shared_items) == 50 and all(item is not None for item in shared_items)
    created = next(
        e for e in sink.runtime_events if e.event_type == "InvocationCreated"
    )
    src_done = next(
        e
        for e in sink.runtime_events
        if e.event_type == "NodeCompleted" and e.payload["node_id"] == "src"
    )
    assert created.data["input"] is shared_items
    assert src_done.data is shared_items
    assert set(left_seen) == {id(item) for item in shared_items}
    assert set(right_seen) == {id(item) for item in shared_items}


async def test_stream_chunk_identity_reducer_state_isolation_and_retry() -> None:
    emitted_chunks: list[dict[str, int]] = []
    seen_chunks: list[dict[str, int]] = []
    reducer_states: list[list[int]] = []
    attempts = 0
    mapping_runs = 0

    def map_in(ctx: InputMappingContext) -> dict[str, int]:
        nonlocal mapping_runs
        mapping_runs += 1
        return {"base": ctx.invocation_input}

    def produce(value: dict[str, int]) -> Iterator[dict[str, int]]:
        nonlocal attempts
        attempts += 1
        c1 = {"n": value["base"]}
        emitted_chunks.append(c1)
        yield c1
        if attempts == 1:
            raise ValueError("transient")
        c2 = {"n": value["base"] + 1}
        emitted_chunks.append(c2)
        yield c2

    class StateReducer:
        def initial(self, ctx: StreamContext) -> list[int]:
            state: list[int] = []
            reducer_states.append(state)
            return state

        def add(
            self, ctx: StreamContext, state: list[int], chunk: dict[str, int]
        ) -> list[int]:
            seen_chunks.append(chunk)
            state.append(chunk["n"])
            return state

        def finish(self, ctx: StreamContext, state: list[int]) -> list[int]:
            return state

    wf = Workflow(
        "stream-retry",
        (
            Node(
                "s",
                Operator("produce", produce),
                input_mapping=map_in,
                stream=Stream(StateReducer()),
                retry=RetryPolicy(2),
            ),
        ),
        (),
    )
    res = await Invocation(wf, input=10).run()
    assert res.state.status == "completed", res.errors
    assert mapping_runs == 1
    assert attempts == 2
    assert len(reducer_states) == 2 and reducer_states[0] is not reducer_states[1]
    assert reducer_states[0] == [10] and reducer_states[1] == [10, 11]
    assert res.outputs["s"] is reducer_states[1]
    assert [id(c) for c in seen_chunks] == [id(c) for c in emitted_chunks]


async def test_suspension_request_output_response_and_boundary_snapshot() -> None:
    req_obj = {"prompt": "approve", "meta": ("a", "b")}
    resp_obj = {"approved": True}
    seen: dict[str, Any] = {}

    def entry(value: dict[str, Any]) -> Suspension:
        seen["entry_in"] = value
        return RuntimeAPI.current().suspend(request=req_obj, output=value)

    def finish(output: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
        seen["cont_out"] = output
        seen["cont_resp"] = response
        return {"in": output, "resp": response}

    initial_payload = {"ticket": 7}
    inv = Invocation(
        Workflow(
            "suspend-identity",
            (Node("exit", Operator("ask", entry, continuations={"finish": finish})),),
            (),
        ),
        input=initial_payload,
    )
    suspended = await inv.run()
    assert suspended.state.status == "suspended"
    [(sid, info)] = suspended.state.suspensions.items()
    assert info.request is req_obj

    completed = await inv.resume({sid: resp_obj})
    assert completed.state.status == "completed"
    # Boundary snapshot stays unchanged after resume.
    assert suspended.state.status == "suspended"
    assert sid in suspended.state.suspensions
    assert suspended.outputs == {}
    # Identity preserved across suspend/resume.
    assert seen["entry_in"] is initial_payload
    assert seen["cont_out"] is initial_payload
    assert seen["cont_resp"] is resp_obj
    assert completed.outputs["exit"]["in"] is initial_payload
    assert completed.outputs["exit"]["resp"] is resp_obj


async def test_consumer_driven_release_and_logging_sink_with_custom_objects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    @dataclass
    class LargePayload:
        tag: str

    ref_holder: list[weakref.ref[LargePayload]] = []
    entered_third = asyncio.Event()
    release_third = asyncio.Event()

    def make() -> LargePayload:
        obj = LargePayload("ephemeral")
        ref_holder.append(weakref.ref(obj))
        return obj

    def consume(obj: LargePayload) -> str:
        return obj.tag

    async def hold(tag: str) -> str:
        entered_third.set()
        await release_third.wait()
        return tag

    wf = Workflow(
        "release-check",
        (
            Node("a", Operator("make", make)),
            Node("b", Operator("consume", consume)),
            Node("c", Operator("hold", hold)),
        ),
        (Edge("ab", "a", "b"), Edge("bc", "b", "c")),
    )
    # 1. Without a retaining sink, upstream payload is released once consumed.
    inv = Invocation(wf)
    task = asyncio.create_task(inv.run())
    await entered_third.wait()
    gc.collect()
    assert ref_holder[0]() is None
    release_third.set()
    res = await task
    assert res.outputs == {"c": "ephemeral"}

    # 2. log_runtime_event formats arbitrary custom objects directly under Full level.
    entered_third.clear()
    with caplog.at_level("INFO", logger="autoagent.core.events.runtime"):
        logged_res = await Invocation(
            wf,
            runtime_event_handler=log_runtime_event,
            runtime_event_level="full",
        ).run()
    assert logged_res.outputs == {"c": "ephemeral"}
    assert "LargePayload(tag='ephemeral')" in caplog.text


async def test_map_aggregation_receives_exact_inputs_and_outputs_identity() -> None:
    @dataclass
    class Item:
        n: int

    items = [Item(1), Item(2), Item(3)]
    seen_inputs: list[tuple[Any, ...]] = []

    def work(item: Item) -> Item:
        return Item(item.n * 10)

    def agg(ctx: AggregationContext) -> list[Item]:
        seen_inputs.append(ctx.inputs)
        return list(ctx.outputs)

    res = await Invocation(
        Workflow("agg", (Node("m", Operator("w", work), map=Map(2, agg)),), ()),
        input=items,
    ).run()
    assert res.state.status == "completed"
    assert [id(x) for x in seen_inputs[0]] == [id(x) for x in items]
    assert [x.n for x in res.outputs["m"]] == [10, 20, 30]
