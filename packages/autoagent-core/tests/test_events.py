"""Runtime Event delivery at public execution boundaries."""

import asyncio
import inspect
from collections.abc import Iterator
from functools import partial
from time import sleep, time_ns
from types import SimpleNamespace

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    EventSink,
    InputMappingContext,
    Invocation,
    InvocationControlError,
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
    TimeoutPolicy,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


class Sink:
    runtime_event_enabled = True
    user_event_enabled = False

    def append_user_event(self, event: UserEvent) -> None:
        pytest.fail("User Event collection is disabled.")

    def __init__(self, level: RuntimeEventLevel) -> None:
        self.runtime_level = level
        self.events: list[RuntimeEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        self.events.append(event)

    def of(self, kind: str) -> list[RuntimeEvent]:
        return [event for event in self.events if event.event_type == kind]


def identity(value: int) -> int:
    return value


def single(operator: Operator, **options) -> Workflow:
    return Workflow("single", (Node("exit", operator, **options),), ())


def stop_with_none(value: int) -> None:
    pass


@pytest.mark.parametrize("flag", ["runtime_event_enabled", "user_event_enabled"])
@pytest.mark.parametrize("value", [None, 1, "false", "missing"])
def test_sink_requires_boolean_enable_flags(flag: str, value: object) -> None:
    flags = {"runtime_event_enabled": False, "user_event_enabled": False}
    if value == "missing":
        del flags[flag]
    else:
        flags[flag] = value
    with pytest.raises(TypeError, match=flag):
        Invocation(
            single(Operator("id", identity)),
            input=1,
            event_sink=SimpleNamespace(**flags),
        )


@pytest.mark.parametrize("level", [None, "off", "invalid", 1])
def test_enabled_runtime_sink_requires_a_runtime_level(level: object) -> None:
    sink = Sink("basic")
    sink.runtime_level = level
    with pytest.raises(ValueError, match="Runtime Event level"):
        Invocation(single(Operator("id", identity)), input=1, event_sink=sink)
    assert not sink.events


@pytest.mark.parametrize("category", ["runtime", "user"])
@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "non-callable",
        "coroutine",
        "generator",
        "async-generator",
        "partial-coroutine",
        "partial-async-object",
        "no-event-argument",
    ],
)
def test_enabled_sink_method_requires_synchronous_event_callable(
    category: str, invalid: str
) -> None:
    async def coroutine(event) -> None:
        pass

    def generator(event):
        yield event

    async def async_generator(event):
        yield event

    class AsyncCallable:
        async def __call__(self, event) -> None:
            pass

    method = f"append_{category}_event"
    sink = SimpleNamespace(
        runtime_event_enabled=category == "runtime",
        user_event_enabled=category == "user",
        runtime_level="basic",
    )
    if invalid != "missing":
        setattr(
            sink,
            method,
            {
                "non-callable": 7,
                "coroutine": coroutine,
                "generator": generator,
                "async-generator": async_generator,
                "partial-coroutine": partial(coroutine),
                "partial-async-object": partial(AsyncCallable()),
                "no-event-argument": lambda: None,
            }[invalid],
        )
    with pytest.raises(TypeError, match=method):
        Invocation(single(Operator("id", identity)), input=1, event_sink=sink)


def test_inherited_protocol_stub_does_not_count_as_sink_implementation() -> None:
    class Missing(EventSink):
        runtime_event_enabled = False
        user_event_enabled = True

    with pytest.raises(TypeError, match="append_user_event"):
        Invocation(single(Operator("id", identity)), input=1, event_sink=Missing())


def test_checks_all_enabled_methods_before_delivering_invocation_created() -> None:
    sink = Sink("basic")
    sink.user_event_enabled = True
    sink.append_user_event = None
    with pytest.raises(TypeError, match="append_user_event"):
        Invocation(single(Operator("id", identity)), input=1, event_sink=sink)
    assert not sink.events


@pytest.mark.parametrize("runtime_on", [False, True])
@pytest.mark.parametrize("user_on", [False, True])
async def test_sink_only_reads_configuration_for_enabled_categories(
    runtime_on: bool, user_on: bool
) -> None:
    class StructuralSink:
        def __getattr__(self, name: str) -> None:
            pytest.fail(f"Read disabled Sink configuration {name}")

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("result", ctx.value)

    runtime, user = [], []
    sink = StructuralSink()
    sink.runtime_event_enabled = runtime_on
    sink.user_event_enabled = user_on
    if runtime_on:
        sink.runtime_level = "basic"
        sink.append_runtime_event = partial(runtime.append)
    if user_on:
        sink.append_user_event = user.append
    result = await Invocation(
        single(Operator("id", identity), user_events=UserEvents(node_output=mapper)),
        input=7,
        event_sink=sink,
    ).run()
    assert result.outputs == {"exit": 7}
    assert bool(runtime) is runtime_on and bool(user) is user_on


async def test_runtime_sink_rejects_dynamic_async_returns_and_continues_delivery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def coroutine():
        pytest.fail("Sink return must never be executed.")

    def generator():
        yield pytest.fail("Sink return must never be executed.")

    async def async_generator():
        yield pytest.fail("Sink return must never be executed.")

    returns = [coroutine(), generator(), async_generator()]

    class UnexpectedReturn(Sink):
        def append_runtime_event(self, event: RuntimeEvent):
            super().append_runtime_event(event)
            if event.sequence <= len(returns):
                return returns[event.sequence - 1]

    sink = UnexpectedReturn("standard")
    result = await Invocation(
        single(Operator("id", identity)), input=8, event_sink=sink
    ).run()
    assert result.outputs == {"exit": 8} and not result.errors
    assert sink.events[-1].event_type == "InvocationCompleted"
    assert inspect.getcoroutinestate(returns[0]) == inspect.CORO_CLOSED
    assert inspect.getgeneratorstate(returns[1]) == inspect.GEN_CLOSED
    assert (
        sum("Runtime Event sink failed" in record.message for record in caplog.records)
        == 3
    )


@pytest.mark.parametrize("level", ["basic", "standard", "full"])
async def test_event_levels_and_committed_data(level: RuntimeEventLevel) -> None:
    sink = Sink(level)
    before = time_ns() // 1_000

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        assert ctx.context["read"][0] == 9
        return ContextPatch(
            set={"nested": {"value": ctx.output}},
            delete=("remove",),
        )

    def decide(ctx: ConditionContext) -> bool:
        assert sink.events[-1].event_type == "NodeCompleted"
        assert ctx.context["nested"]["value"] == ctx.output
        return True

    def mapping(ctx: InputMappingContext) -> int:
        return ctx.incoming["go"]

    graph = Workflow(
        "levels",
        (
            Node("start", Operator("identity", identity), output_binding=bind),
            Node("end", Operator("none", stop_with_none), input_mapping=mapping),
        ),
        (Edge("go", "start", "end", decide),),
    )
    context = {"nested": {"value": 1}, "remove": 2, "read": [9]}
    invocation = Invocation(graph, input=3, context=context, event_sink=sink)
    with pytest.raises(InvocationControlError):
        await invocation.pause()
    assert [event.event_type for event in sink.events] == ["InvocationCreated"]
    # Top-level caller dict edits after creation do not affect live Context or InvocationCreated.
    context["remove"] = 99
    context["late"] = True
    result = await invocation.run()
    assert result.outputs == {"end": None}
    assert all(event.invocation_id == invocation.id for event in sink.events)
    assert [event.sequence for event in sink.events] == list(
        range(1, len(sink.events) + 1)
    )
    assert all(before <= event.timestamp <= time_ns() // 1_000 for event in sink.events)
    assert sink.events[-1].event_type == "InvocationCompleted"
    [routing] = sink.of("RoutingResolved")
    assert routing.payload["evaluated"] == {"go": True}
    assert routing.payload["committed"]
    [resolution] = routing.payload["resolutions"]
    assert resolution.target_node_id == "end" and resolution.target_scope == ()
    [_, downstream] = sink.of("NodeStarted")
    [incoming] = downstream.payload["incoming"]
    assert incoming.edge_id == "go" and incoming.source_occurrence_id == ("start", ())
    with pytest.raises(TypeError):
        routing.payload["evaluated"]["go"] = False

    if level == "basic":
        assert [event.event_type for event in sink.events] == [
            "InvocationCreated",
            "InvocationStarted",
            "NodeStarted",
            "NodeCompleted",
            "RoutingResolved",
            "NodeStarted",
            "NodeCompleted",
            "InvocationCompleted",
        ]
        assert routing.timing is downstream.timing is None
    else:
        assert (
            len(sink.of("OperatorCallStarted"))
            == len(sink.of("OperatorCallCompleted"))
            == 2
        )
        assert len(sink.of("InputMapped")) == len(sink.of("OutputBound")) == 1
        assert routing.timing.conditions["go"].execution_ns >= 0
        assert downstream.timing.queue_ns >= 0
    if level != "full":
        assert not any(event.has_data for event in sink.events)
    else:
        created = sink.events[0].data
        assert created["input"] == 3 and created["context"]["nested"]["value"] == 1
        [binding] = sink.of("OutputBound")
        assert binding.data == {"set": {"nested": {"value": 3}}, "deleted": ["remove"]}
        assert sink.of("InputMapped")[0].data == 3
        assert sink.of("NodeCompleted")[-1].has_data
        assert sink.of("NodeCompleted")[-1].data is None
        assert sink.of("OperatorCallCompleted")[-1].data is None
        assert sink.events[-1].data == {"end": None}
        assert isinstance(binding.data, dict)
        assert isinstance(binding.data["set"]["nested"], dict)


async def test_shared_sink_captures_level_and_has_invocation_local_sequence() -> None:
    sink = Sink("basic")
    graph = single(Operator("identity", identity))
    first = Invocation(graph, input=1, invocation_id="one", event_sink=sink)
    sink.runtime_level = "full"
    second = Invocation(graph, input=2, invocation_id="two", event_sink=sink)
    await asyncio.gather(first.run(), second.run())
    for name in ("one", "two"):
        events = [event for event in sink.events if event.invocation_id == name]
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        assert any(event.has_data for event in events) == (name == "two")


async def test_off_skips_event_clocks_and_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoagent.core import _event_recording
    from autoagent.core.executor import node
    from autoagent.core.runtime import runtime, state

    def unexpected(*args, **kwargs):
        pytest.fail("Off performed log-only work.")

    for module in (_event_recording, node, runtime, state):
        monkeypatch.setattr(module, "monotonic_ns", unexpected)
    monkeypatch.setattr(_event_recording, "time_ns", unexpected)
    monkeypatch.setattr(_event_recording, "RuntimeEvent", unexpected)

    def aggregate(ctx: AggregationContext) -> int:
        return sum(ctx.outputs)

    assert (
        await Invocation(
            single(Operator("id", identity), map=Map(1, aggregate)), input=[1, 2]
        ).run()
    ).outputs == {"exit": 3}


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_routing_tracks_only_actual_evaluations_and_commits(policy: str) -> None:
    sink = Sink("standard")

    def no(ctx: ConditionContext) -> bool:
        return False

    def fail(ctx: ConditionContext) -> bool:
        raise ValueError("bad condition")

    def yes(ctx: ConditionContext) -> bool:
        return True

    op = Operator("identity", identity)
    graph = Workflow(
        "mixed",
        tuple(Node(key, op) for key in ("source", "before", "false", "fail", "after")),
        (
            Edge("before", "source", "before"),
            Edge("false", "source", "false", no),
            Edge("fail", "source", "fail", fail),
            Edge("after", "source", "after", yes),
        ),
        failure_policy=policy,
    )
    result = await Invocation(graph, input=1, event_sink=sink).run()
    [broken] = sink.of("EdgeFailed")
    [route] = sink.of("RoutingResolved")
    assert broken.payload["error"] == result.errors[0]
    assert broken.payload["edge_id"] == "fail" and broken.timing.execution_ns >= 0
    assert sink.of("NodeCompleted")[0].sequence < broken.sequence < route.sequence
    assert sink.of("NodeFailed") == []
    assert "fail" not in route.payload["evaluated"]
    assert route.payload["evaluated"]["false"] is False
    if policy == "continue_running_branch":
        assert route.payload["evaluated"] == {
            "before": True,
            "false": False,
            "after": True,
        }
        assert route.payload["committed"]
        assert {item.edge_id for item in route.payload["resolutions"]} == {
            "before",
            "after",
        }
        assert result.outputs == {"before": 1, "after": 1}
    else:
        assert route.payload["evaluated"] == {"before": True, "false": False}
        assert not route.payload["committed"] and route.payload["resolutions"] == ()
        assert result.outputs == {}


@pytest.mark.parametrize(
    "hooks", ["mapping", "input_contract", "aggregation", "binding"]
)
async def test_hook_and_contract_failure_have_distinct_facts(hooks: str) -> None:
    sink = Sink("full")

    def mapping(ctx: InputMappingContext):
        if hooks == "mapping":
            raise ValueError("mapping failed")
        return "not-a-list"

    def aggregate(ctx: AggregationContext) -> int:
        raise ValueError("aggregation failed")

    def binding(ctx: OutputBindingContext) -> ContextPatch:
        raise ValueError("binding failed")

    if hooks == "mapping":
        options, input_value, kind = {"input_mapping": mapping}, 1, "InputMapped"
    elif hooks == "input_contract":
        options, input_value, kind = (
            {"input_mapping": mapping, "map": Map(1)},
            1,
            "InputMapped",
        )
    elif hooks == "aggregation":
        options, input_value, kind = {"map": Map(1, aggregate)}, [], "Aggregated"
    else:
        options, input_value, kind = {"output_binding": binding}, 1, "OutputBound"
    result = await Invocation(
        single(Operator("identity", identity), **options),
        input=input_value,
        event_sink=sink,
    ).run()
    [event] = sink.of(kind)
    [failed] = sink.of("NodeFailed")
    assert event.sequence < failed.sequence and not event.has_data
    assert ("error" in event.payload) == (
        hooks in ("mapping", "aggregation", "binding")
    )
    assert result.errors[0] == failed.payload["error"]
    assert result.errors[0].phase == {
        "mapping": "input_mapping",
        "binding": "output_binding",
    }.get(hooks, hooks)
    assert not sink.of("NodeCompleted")


@pytest.mark.parametrize("size", [0, 100])
@pytest.mark.parametrize("level", ["basic", "standard", "full"])
async def test_map_and_stream_aggregation_event_granularity(
    size: int, level: RuntimeEventLevel
) -> None:
    sink = Sink(level)
    basic = level == "basic"
    mapped = await Invocation(
        single(Operator("identity", identity), map=Map(4)),
        input=list(range(size)),
        event_sink=sink,
    ).run()
    assert mapped.outputs == {"exit": list(range(size))}
    assert len(sink.of("OperatorCallCompleted")) == (0 if basic else size)
    assert len(sink.of("NodeCompleted")) == 1 and not sink.of("Aggregated")

    class Count:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + 1

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    def chunks(value: int) -> Iterator[int]:
        yield from range(value)

    sink.events.clear()
    result = await Invocation(
        single(Operator("chunks", chunks), stream=Stream(Count())),
        input=size,
        event_sink=sink,
    ).run()
    assert result.outputs == {"exit": size}
    assert len(sink.events) == (5 if basic else 7)
    if not basic:
        [finished] = sink.of("OperatorCallCompleted")
        assert finished.payload["chunk_count"] == size
        assert finished.timing.execution_ns >= 0


@pytest.mark.parametrize("level", ["basic", "full"])
async def test_suspension_and_response_keep_attempt_segment_identity(
    level: RuntimeEventLevel,
) -> None:
    sink = Sink(level)

    def again(value: int, response: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            continuation="finish", request=value, output=value + response
        )

    def finish(value: int, response: int) -> int:
        return value + response

    def begin_again(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            continuation="again", request=value, output=value
        )

    invocation = Invocation(
        single(
            Operator(
                "ask", begin_again, continuations={"again": again, "finish": finish}
            ),
            map=Map(2),
        ),
        input=[1, 2],
        event_sink=sink,
    )
    boundary = await invocation.run()
    first = tuple(boundary.state.suspensions)
    assert len(first) == 2
    with pytest.raises(InvocationControlError):
        invocation.respond({first[0]: 10, "unknown": 10})
    assert sink.of("SuspensionResponded") == []
    assert (await invocation.run()).state.status == "suspended"
    await invocation.pause()
    invocation.respond(dict.fromkeys(first, 10))
    [accepted] = sink.of("SuspensionResponded")
    assert accepted.payload["suspension_ids"] == first
    assert invocation.result.state.status == "paused"
    assert len(sink.of("OperatorCallSuspended")) == 2
    second = await invocation.run()
    result = await invocation.resume(dict.fromkeys(second.state.suspensions, 1))
    assert result.outputs == {"exit": [12, 13]}
    assert len(sink.of("SuspensionResponded")) == 2
    assert len(sink.of("InvocationResumed")) == 3
    suspended = sink.of("OperatorCallSuspended")
    assert [(e.payload["attempt"], e.payload["segment_index"]) for e in suspended] == [
        (1, 1),
        (1, 1),
        (1, 2),
        (1, 2),
    ]
    assert suspended[-1].payload["handler_name"] == "again"
    if level == "full":
        assert accepted.data == dict.fromkeys(first, 10)
        assert {
            event.data["request"]: event.data["output"] for event in suspended[2:]
        } == {1: 11, 2: 12}
        assert [
            e.payload["segment_index"] for e in sink.of("OperatorCallCompleted")
        ] == [3, 3]
    else:
        assert not sink.of("OperatorCallStarted") and not sink.of(
            "OperatorCallCompleted"
        )


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
async def test_retry_facts_and_timing(outcome: str) -> None:
    sink = Sink("standard")
    calls = 0

    async def work(value: int) -> int:
        nonlocal calls
        calls += 1
        if outcome == "timeout":
            await asyncio.sleep(1)
        if calls == 1 or outcome == "failure":
            raise ValueError("attempt failed")
        return value

    graph = single(
        Operator("work", work),
        retry=RetryPolicy(2, backoff_seconds=0.004),
        timeout=TimeoutPolicy(0.01),
    )
    result = await Invocation(graph, input=2, event_sink=sink).run()
    first, *last = sink.of("OperatorCallFailed")
    started = sink.of("OperatorCallStarted")
    assert calls == 2
    assert [event.payload["attempt"] for event in started] == [1, 2]
    assert [event.payload["segment_index"] for event in started] == [1, 1]
    assert first.payload["will_retry"] and first.timing.backoff_ns == 4_000_000
    assert started[-1].timing.queue_ns >= 0
    finished = (sink.of("NodeFailed") or sink.of("NodeCompleted"))[0]
    assert finished.timing.elapsed_ns > first.timing.backoff_ns
    phases = [error.phase for error in result.errors]
    if outcome == "success":
        assert not last and not phases and result.outputs == {"exit": 2}
    else:
        [failure] = last
        assert not failure.payload["will_retry"] and failure.timing.backoff_ns is None
        assert phases == ["timeout" if outcome == "timeout" else "operator"]


@pytest.mark.parametrize("mode", ["explicit", "native", "map-failure"])
@pytest.mark.parametrize("eager", [False, True], ids=["normal", "eager"])
async def test_only_actual_calls_settle_on_cancellation(mode: str, eager: bool) -> None:
    sink = Sink("standard")
    entered, fail, cleaning, release = (asyncio.Event() for _ in range(4))

    async def work(value: int) -> int:
        if value:
            await fail.wait()
            raise ValueError("unit failed")
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    options = {"map": Map(2)} if mode == "map-failure" else {}
    value = [0, 1, 2] if options else 0
    invocation = Invocation(
        single(Operator("work", work), **options), input=value, event_sink=sink
    )
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    if eager:
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with asyncio.timeout(2):
            drive = asyncio.create_task(invocation.run())
            await entered.wait()
            cancel = None
            if mode == "native":
                drive.cancel()
            elif mode == "explicit":
                cancel = asyncio.create_task(invocation.cancel())
            else:
                fail.set()
            await cleaning.wait()
            try:
                assert not sink.of("NodeCancelled") and not sink.of("NodeFailed")
            finally:
                release.set()
            if mode == "native":
                with pytest.raises(asyncio.CancelledError):
                    await drive
                result = invocation.result
            else:
                result = await drive
                if cancel is not None:
                    assert await cancel is result
    finally:
        loop.set_task_factory(factory)
    [cancelled] = sink.of("OperatorCallCancelled")
    assert cancelled.payload["unit_index"] == 0 and not cancelled.has_data
    assert cancelled.timing.execution_ns >= 0
    assert not sink.of("OperatorCallCompleted")
    if mode == "map-failure":
        assert result.state.status == "failed"
        assert (
            len(sink.of("OperatorCallStarted")) == 2 and len(sink.of("NodeFailed")) == 1
        )
        assert sink.of("OperatorCallFailed")[0].payload["unit_index"] == 1
        assert not sink.of("NodeCancelled")
    else:
        assert result.state.status == "cancelled" and not result.errors
        [node] = sink.of("NodeCancelled")
        assert not sink.of("NodeFailed")
        assert cancelled.sequence < node.sequence < sink.events[-1].sequence
        assert node.timing.elapsed_ns >= cancelled.timing.execution_ns
        assert node.payload["reason"] == "invocation_cancelled"
        assert sink.of("InvocationCancelled")[0].payload["reason"] == (
            "native_cancellation" if mode == "native" else "cancel"
        )


@pytest.mark.parametrize("status", ["paused", "suspended"])
async def test_stopped_node_uses_the_same_explicit_cancel_reason(status: str) -> None:
    def park(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="waiting", output=value)

    def resume(output: int, response: int) -> int:
        return output + response

    sink = Sink("standard")
    invocation = Invocation(
        single(Operator("park", park, continuations={"resume": resume})),
        input=1,
        event_sink=sink,
    )
    result = await invocation.run()
    if status == "paused":
        result = await invocation.pause()
    assert result.state.status == status
    assert (await invocation.cancel()).state.status == "cancelled"
    [node] = sink.of("NodeCancelled")
    assert node.payload["reason"] == "invocation_cancelled"
    assert not sink.of("OperatorCallCancelled")
    [boundary] = sink.of("InvocationCancelled")
    assert boundary.payload["reason"] == "cancel"


async def test_map_failure_sink_only_sees_live_suspensions() -> None:
    parked = asyncio.Event()
    requests = {}
    deliveries = []

    class Responding(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            super().append_runtime_event(event)
            if event.event_type == "OperatorCallSuspended":
                requests[event.payload["node_id"]] = event.payload["suspension_id"]
                if len(requests) == 2:
                    parked.set()
            if event.event_type == "OperatorCallFailed":
                sibling, peer = requests["map"], requests["peer"]
                before = tuple(invocation.result.state.suspensions)
                try:
                    invocation.respond({peer: 1, sibling: 2})
                except InvocationControlError:
                    rejected = True
                else:
                    rejected = False
                deliveries.append(
                    (rejected, before, tuple(invocation.result.state.suspensions))
                )
                if rejected:
                    invocation.respond({peer: 1})

    def park(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="waiting", output=value)

    async def map_work(value: int) -> int | Suspension:
        if value == 0:
            return park(value)
        await parked.wait()
        raise ValueError("unit failed")

    def resume(output: int, response: int) -> int:
        return output + response

    def units(ctx: InputMappingContext) -> list[int]:
        return [0, 1]

    sink = Responding("full")
    workflow = Workflow(
        "map-failure-respond",
        (
            Node("start", Operator("id", identity)),
            Node(
                "map",
                Operator("map", map_work, continuations={"resume": resume}),
                map=Map(2),
                input_mapping=units,
            ),
            Node("peer", Operator("park", park, continuations={"resume": resume})),
        ),
        (Edge("map", "start", "map"), Edge("peer", "start", "peer")),
        failure_policy="continue_running_branch",
    )
    invocation = Invocation(workflow, input=6, event_sink=sink)
    async with asyncio.timeout(2):
        result = await invocation.run()
    assert deliveries == [(True, (requests["peer"],), (requests["peer"],))]
    [response] = sink.of("SuspensionResponded")
    assert response.payload["suspension_ids"] == (requests["peer"],)
    assert response.sequence > sink.of("OperatorCallFailed")[0].sequence
    assert result.outputs == {"peer": 7} and not result.state.suspensions
    assert result.state.status == "failed"
    assert [error.message for error in result.errors] == ["unit failed"]


@pytest.mark.parametrize(
    ("boundary", "runtime_on", "user_on"),
    [
        ("NodeFailed", True, False),
        ("NodeFailed", True, True),
        ("mapper", False, True),
        ("mapper", True, True),
        ("user", False, True),
        ("user", True, True),
        ("EdgeFailed", True, True),
        ("RoutingResolved", True, True),
        ("SchedulerFailed", True, False),
        ("OperatorCallFailed", True, True),
    ],
)
@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_failure_delivery_only_accepts_responses_for_live_work(
    boundary: str, runtime_on: bool, user_on: bool, policy: str
) -> None:
    parked = asyncio.Event()
    requests = []
    entries = []
    responded = []
    samples = []
    retries = []
    scheduler_error = boundary in ("RoutingResolved", "SchedulerFailed")
    edge_error = boundary == "EdgeFailed"

    def ask(value: int) -> Suspension:
        entries.append(value)
        if len(entries) == 2:
            parked.set()
        return RuntimeAPI.current().suspend(request="pending", output=value)

    def resume(output: int, response: int) -> int:
        return output + response

    async def work(value: int) -> int:
        await parked.wait()
        if not requests:
            requests.extend(invocation.result.state.suspensions)
        if scheduler_error or edge_error:
            return value
        raise ValueError("node failed")

    def hook(ctx: ConditionContext) -> bool:
        if edge_error:
            raise ValueError("edge failed")
        return False

    def indexes() -> tuple[set[str], set[str], set[str]]:
        state = invocation._state
        return (
            set(invocation.result.state.suspensions),
            set(state.suspensions),
            {
                suspension_id
                for execution in state.executions.values()
                for suspension_id in execution.suspensions or ()
            },
        )

    def probe() -> None:
        before = indexes()
        status = invocation.result.state.status
        errors = tuple(error.phase for error in invocation.result.errors)
        first, second = requests
        try:
            invocation.respond({first: 1, "unknown-request": 1})
        except InvocationControlError:
            rejected = True
        else:
            rejected = False
        after_invalid = indexes()
        try:
            invocation.respond({first: 1, second: 1})
        except InvocationControlError:
            accepted = False
        else:
            accepted = True
        samples.append(
            (status, errors, before, rejected, after_invalid, accepted, indexes())
        )

    def error_message(ctx: UserEventContext) -> UserEventSpec:
        if boundary == "mapper":
            probe()
        return UserEventSpec("error", ctx.value.phase)

    def response_message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec(
            type="answer",
            data={"suspension_id": ctx.suspension_id, "response": ctx.value},
        )

    class ReentrantSink(Sink):
        runtime_event_enabled = runtime_on
        user_event_enabled = user_on

        def append_runtime_event(self, event: RuntimeEvent) -> None:
            super().append_runtime_event(event)
            if event.event_type != boundary or event.payload.get("node_id") != "work":
                return
            if boundary == "OperatorCallFailed":
                retries.append((event.payload["will_retry"], indexes()))
                if event.payload["will_retry"]:
                    return
            probe()

        def append_user_event(self, event: UserEvent) -> None:
            if event.type == "answer":
                responded.append(event.data["suspension_id"])
            if event.type == "error" and boundary == "user":
                probe()

    waiting = Operator("park", ask, continuations={"resume": resume})
    nodes = [
        Node("start", Operator("id", identity)),
        *(
            Node(node, waiting, user_events=UserEvents(responded=response_message))
            for node in ("a", "b")
        ),
        Node(
            "work",
            Operator("work", work),
            retry=RetryPolicy(2) if boundary == "OperatorCallFailed" else None,
            user_events=UserEvents(error=error_message),
        ),
    ]
    edges = [Edge(node, "start", node) for node in ("a", "b", "work")]
    if scheduler_error or edge_error:
        nodes.append(Node("exit", Operator("id", identity)))
        edges.append(Edge("exit", "work", "exit", hook))
    if scheduler_error:
        edges.append(Edge("back", "work", "work", hook))
    sink = ReentrantSink("standard")
    invocation = Invocation(
        Workflow("failure-response", tuple(nodes), tuple(edges), failure_policy=policy),
        input=1,
        event_sink=sink,
    )
    async with asyncio.timeout(2):
        result = await invocation.run()

    terminal = scheduler_error or policy == "fail_fast"
    can_respond = not terminal or boundary == "OperatorCallFailed"
    live = (set(requests),) * 3
    empty = (set(),) * 3
    expected_before = live if can_respond else empty
    expected_phase = (
        "scheduler" if scheduler_error else "condition" if edge_error else "operator"
    )
    [(status, errors, before, rejected, after_invalid, accepted, after)] = samples
    assert status == "running"
    assert rejected and before == after_invalid == expected_before
    assert accepted is can_respond and after == empty
    assert result.state.status == "failed" and not result.state.suspensions
    assert [error.phase for error in result.errors] == [expected_phase]
    if terminal and boundary not in ("OperatorCallFailed", "RoutingResolved"):
        assert errors == (expected_phase,)
    if scheduler_error:
        assert result.errors[0].code == "LOOP_NO_ROUTE"
    if boundary == "OperatorCallFailed":
        assert retries == [(True, live), (False, live)]
    assert result.outputs == ({} if terminal else {"a": 2, "b": 2})
    if runtime_on:
        assert [
            event.payload["suspension_ids"] for event in sink.of("SuspensionResponded")
        ] == ([tuple(requests)] if can_respond else [])
        assert {event.payload["node_id"] for event in sink.of("NodeCancelled")} == (
            {"a", "b"} if terminal else set()
        )
    assert responded == (requests if user_on and can_respond else [])


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("native", [False, True], ids=["fail-fast", "native-cancel"])
async def test_fail_fast_cancelled_node_sink_cannot_consume_stale_responses(
    batch: bool,
    native: bool,
) -> None:
    parked, active, cleaning, release = (asyncio.Event() for _ in range(4))
    requests = {}
    deliveries = []

    class Responding(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            super().append_runtime_event(event)
            if event.event_type == "OperatorCallSuspended":
                requests[event.payload["node_id"]] = event.payload["suspension_id"]
                if len(requests) == 2:
                    parked.set()
            if event.event_type != "NodeCancelled" or deliveries:
                return
            current = event.payload["node_id"]
            other = next(node for node in requests if node != current)
            targets = (other, current) if batch else (current,)
            visible = tuple(invocation.result.state.suspensions)
            try:
                invocation.respond({requests[node]: 1 for node in targets})
            except (InvocationControlError, AttributeError) as error:
                deliveries.append(
                    (type(error), visible, tuple(invocation.result.state.suspensions))
                )
            else:
                deliveries.append(
                    (None, visible, tuple(invocation.result.state.suspensions))
                )

    def park(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="waiting", output=value)

    def resume(output: int, response: int) -> int:
        pytest.fail("Abandoned work must never resume.")

    async def fail(value: int) -> int:
        await parked.wait()
        await active.wait()
        raise ValueError("stop the invocation")

    async def peer(value: int) -> int:
        active.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    sink = Responding("full")
    waiting = Operator("park", park, continuations={"resume": resume})
    workflow = Workflow(
        "cancel-cleanup",
        (
            Node("start", Operator("id", identity)),
            Node("a", waiting),
            Node("b", waiting),
            Node("fail", Operator("fail", fail)),
            Node("peer", Operator("peer", peer)),
        ),
        tuple(Edge(target, "start", target) for target in ("a", "b", "fail", "peer")),
    )
    invocation = Invocation(workflow, input=1, event_sink=sink)
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        try:
            await cleaning.wait()
            assert {event.payload["node_id"] for event in sink.of("NodeCancelled")} == {
                "a",
                "b",
            }
            if native:
                drive.cancel()
                while invocation.result.state.status != "cancelling":
                    await asyncio.sleep(0)
        finally:
            release.set()
            if drive.cancelling():
                with pytest.raises(asyncio.CancelledError):
                    await drive
                settled = invocation.result
            else:
                settled = await drive
    assert deliveries == [(InvocationControlError, (), ())]
    assert not sink.of("SuspensionResponded")
    assert len(sink.of("OperatorCallSuspended")) == 2
    [call] = sink.of("OperatorCallCancelled")
    cancelled = {event.payload["node_id"]: event for event in sink.of("NodeCancelled")}
    assert len(sink.of("NodeCancelled")) == len(cancelled) == 3
    assert all(
        cancelled[key].payload["reason"] == "invocation_abandoned" for key in ("a", "b")
    )
    peer_cancelled = cancelled["peer"]
    assert call.payload["node_id"] == "peer" and call.sequence < peer_cancelled.sequence
    reason = "invocation_cancelled" if native else "invocation_abandoned"
    assert call.payload["reason"] == peer_cancelled.payload["reason"] == reason
    if native:
        [terminal] = sink.of("InvocationCancelled")
        assert terminal.payload["reason"] == "native_cancellation"
    assert settled.state.status == ("cancelled" if native else "failed")
    assert [error.message for error in settled.errors] == ["stop the invocation"]


@pytest.mark.parametrize("at", ["segment", "scheduler"])
async def test_event_diagnostics_preserve_non_formattable_kernel_defect(
    at: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoagent.core.executor import unit
    from autoagent.core.runtime import runtime

    class BrokenMessage(RuntimeError):
        def __str__(self) -> str:
            raise asyncio.CancelledError

    fault = BrokenMessage("original failure")

    if at == "segment":

        async def broken_invoke(*args, **kwargs):
            raise fault

        monkeypatch.setattr(unit, "_invoke", broken_invoke)
    else:

        def broken_quiescence(*args, **kwargs):
            raise fault

        monkeypatch.setattr(runtime, "check_quiescence", broken_quiescence)

    sink = Sink("standard")
    invocation = Invocation(single(Operator("id", identity)), input=1, event_sink=sink)
    with pytest.raises(BrokenMessage) as received:
        await invocation.run()
    assert received.value is fault and invocation.result.state.status == "failed"
    [terminal] = sink.of("InvocationFailed")
    assert terminal.payload["terminal_error"].message == "original failure"
    if at == "segment":
        [call] = sink.of("OperatorCallFailed")
        assert call.payload["error"].message == "original failure"


async def test_retry_queue_uses_the_scheduler_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    advancement = 0.0
    calls = 0

    class AdvanceClock(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            nonlocal advancement
            super().append_runtime_event(event)
            if event.event_type == "OperatorCallFailed":
                advancement = 12.0

    def work(value: int) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("retry")
        return value

    monkeypatch.setattr(loop, "time", lambda: clock() + advancement)
    sink = AdvanceClock("standard")
    invocation = Invocation(
        single(Operator("work", work), retry=RetryPolicy(2, backoff_seconds=10)),
        input=1,
        event_sink=sink,
    )
    assert (await invocation.run()).outputs == {"exit": 1}
    [_, retry] = sink.of("OperatorCallStarted")
    assert retry.timing.queue_ns >= 2_000_000_000


async def test_synchronous_delivery_timing_excludes_its_own_terminal_append() -> None:
    durations = {}

    class Slow(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            from time import monotonic_ns

            started = monotonic_ns()
            if event.event_type in (
                "OperatorCallStarted",
                "NodeCompleted",
                "InvocationCompleted",
            ):
                sleep(0.008)
            durations[event.event_type] = monotonic_ns() - started
            super().append_runtime_event(event)

    sink = Slow("standard")

    def work(value: int) -> int:
        assert "OperatorCallStarted" in durations
        return value

    result = await Invocation(
        single(Operator("work", work)), input=8, event_sink=sink
    ).run()
    assert result.outputs == {"exit": 8}
    [call] = sink.of("OperatorCallCompleted")
    [node] = sink.of("NodeCompleted")
    [invocation] = sink.of("InvocationCompleted")
    assert node.timing.event_overhead_ns >= durations["OperatorCallStarted"]
    assert invocation.timing.event_overhead_ns >= (
        node.timing.event_overhead_ns + durations["NodeCompleted"]
    )
    assert invocation.timing.elapsed_ns >= invocation.timing.event_overhead_ns
    assert (
        call.timing.execution_ns
        <= node.timing.elapsed_ns - durations["OperatorCallStarted"]
    )


async def test_sink_and_logger_failures_do_not_change_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    class BrokenMessage(ValueError):
        def __str__(self) -> str:
            raise asyncio.CancelledError

    class Broken(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            if 2 <= event.sequence <= 4:
                raise BrokenMessage("delivery failed")
            super().append_runtime_event(event)

    reports = []

    def broken_logger(*args, **kwargs) -> None:
        reports.append(args)
        raise RuntimeError("logger failed")

    monkeypatch.setattr(
        logging.getLogger("autoagent.core.events.sink"), "error", broken_logger
    )
    sink = Broken("standard")
    result = await Invocation(
        single(Operator("id", identity)), input=7, event_sink=sink
    ).run()
    assert result.outputs == {"exit": 7} and not result.errors
    assert [event.sequence for event in sink.events] == [1, 5, 6, 7]
    assert len(reports) == 3


@pytest.mark.parametrize(
    "at", ["InvocationStarted", "NodeStarted", "NodeCompleted", "InvocationCompleted"]
)
async def test_sink_control_signals_propagate_without_duplicate_terminal_events(
    at: str,
) -> None:
    class Stop(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            super().append_runtime_event(event)
            if event.event_type == at:
                raise asyncio.CancelledError

    sink = Stop("standard" if at.startswith("Node") else "basic")
    invocation = Invocation(single(Operator("id", identity)), input=1, event_sink=sink)
    with pytest.raises(asyncio.CancelledError):
        await invocation.run()
    status = "completed" if at == "InvocationCompleted" else "cancelled"
    assert invocation.result.state.status == status
    assert len(sink.of("InvocationCancelled") + sink.of("InvocationCompleted")) == 1
    assert not invocation.result.errors
    if at == "NodeStarted":
        assert len(sink.of("NodeCancelled")) == 1
        assert not sink.of("NodeCompleted") and not sink.of("OperatorCallStarted")
    elif at == "NodeCompleted":
        assert len(sink.of("NodeCompleted")) == 1 and not sink.of("NodeCancelled")


@pytest.mark.parametrize(
    ("interrupted", "signal", "terminal"),
    [
        ("OperatorCallStarted", "slot-cancel", "OperatorCallCancelled"),
        ("OperatorCallStarted", "driver-cancel", "OperatorCallCancelled"),
        ("OperatorCallStarted", "defect", "OperatorCallFailed"),
        ("OperatorCallCompleted", "slot-cancel", "OperatorCallCompleted"),
        ("OperatorCallSuspended", "slot-cancel", "OperatorCallSuspended"),
    ],
)
async def test_operator_call_settles_once_when_event_delivery_is_interrupted(
    interrupted: str,
    signal: str,
    terminal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoagent.core import _event_recording
    from autoagent.core.runtime import runtime, state

    class SinkDefect(BaseException):
        pass

    defect = SinkDefect("interrupted append")
    invoked = []
    clock = 0
    delivery_ns = 10_000_000

    def monotonic_ns() -> int:
        return clock

    for module in (_event_recording, runtime, state):
        monkeypatch.setattr(module, "monotonic_ns", monotonic_ns)

    class Interrupt(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            nonlocal clock
            super().append_runtime_event(event)
            if event.event_type == interrupted:
                clock += delivery_ns
                if signal == "defect":
                    raise defect
                if signal == "driver-cancel":
                    drive.cancel()
                raise asyncio.CancelledError

    def work(value: int) -> int | Suspension:
        invoked.append(value)
        if interrupted == "OperatorCallSuspended":
            return RuntimeAPI.current().suspend(request=value, output=value)
        return value

    def finish(value: int, answer: int) -> int:
        return value + answer

    sink = Interrupt("standard")
    invocation = Invocation(
        single(Operator("work", work, continuations={"finish": finish})),
        input=1,
        event_sink=sink,
    )
    drive = asyncio.create_task(invocation.run())
    if signal == "driver-cancel":
        with pytest.raises(asyncio.CancelledError):
            await drive
        assert invocation.result.state.status == "cancelled"
    elif signal == "defect":
        with pytest.raises(SinkDefect) as received:
            await drive
        assert received.value is defect
        assert invocation.result.state.status == "failed"
    else:
        with pytest.raises(RuntimeError, match="Execution segment was cancelled"):
            await drive
        assert invocation.result.state.status == "failed"

    assert invoked == ([] if interrupted == "OperatorCallStarted" else [1])
    assert not invocation.result.errors and not invocation.result.state.suspensions
    calls = [
        event for event in sink.events if event.event_type.startswith("OperatorCall")
    ]
    assert [event.event_type for event in calls] == ["OperatorCallStarted", terminal]
    started, settled = calls
    assert all(settled.payload[key] == value for key, value in started.payload.items())
    assert settled.timing.execution_ns == 0
    [node] = sink.of("NodeCancelled")
    assert node.timing.event_overhead_ns == delivery_ns
    assert settled.sequence < node.sequence < sink.events[-1].sequence


async def test_running_response_is_delivered_at_acceptance_without_resumed_event() -> (
    None
):
    class Immediate(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            super().append_runtime_event(event)
            if event.event_type == "OperatorCallSuspended":
                invocation.respond({event.payload["suspension_id"]: 5})
            elif event.event_type == "SuspensionResponded":
                sleep(0.008)

    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="value", output=value)

    def finish(value: int, response: int) -> int:
        assert sink.events[-1].event_type == "OperatorCallStarted"
        return value + response

    sink = Immediate("full")
    invocation = Invocation(
        single(Operator("ask", ask, continuations={"finish": finish})),
        input=1,
        event_sink=sink,
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 6}
    [suspended] = sink.of("OperatorCallSuspended")
    [responded] = sink.of("SuspensionResponded")
    [entry, continuation] = sink.of("OperatorCallStarted")
    assert (
        entry.sequence < suspended.sequence < responded.sequence < continuation.sequence
    )
    assert not sink.of("InvocationResumed") and not sink.of("InvocationSuspended")
    [terminal] = sink.of("InvocationCompleted")
    assert terminal.timing.event_overhead_ns <= terminal.timing.elapsed_ns


@pytest.mark.parametrize(
    ("raw_code", "expected_code"),
    [
        ("E_CUSTOM", "E_CUSTOM"),
        (None, None),
        (500, None),
        ("cyclic_list", None),
    ],
)
async def test_error_info_code_is_consistent_across_result_and_events(
    raw_code: object, expected_code: str | None
) -> None:
    from autoagent.core import _event_recording

    assert not hasattr(_event_recording, "event_error")

    class Failure(ValueError):
        def __init__(self) -> None:
            super().__init__("failure")
            if raw_code == "cyclic_list":
                self.code = [self]
            elif raw_code is not None:
                self.code = raw_code

    def fail() -> int:
        raise Failure()

    user_errors = []

    def map_error(ctx: UserEventContext) -> UserEventSpec:
        user_errors.append(ctx.value)
        return UserEventSpec("err", ctx.value.code)

    class CombinedSink(Sink):
        user_event_enabled = True

        def append_user_event(self, event: UserEvent) -> None:
            pass

    sink = CombinedSink("full")
    result = await Invocation(
        single(Operator("fail", fail), user_events=UserEvents(error=map_error)),
        event_sink=sink,
    ).run()
    from dataclasses import replace

    err = result.errors[0]
    assert err.code == expected_code
    assert sink.of("OperatorCallFailed")[0].payload["error"] == replace(
        err, unit_index=0
    )
    assert sink.of("NodeFailed")[0].payload["error"] is err
    assert sink.of("InvocationFailed")[0].payload["errors"][0] is err
    assert user_errors == [err] and user_errors[0] is err


async def test_custom_aggregation_publishes_its_owned_result_before_node_completion() -> (
    None
):
    produced: dict[str, int] = {}

    def aggregate(ctx: AggregationContext) -> dict[str, int]:
        produced["total"] = sum(ctx.outputs)
        return produced

    sink = Sink("full")
    graph = single(Operator("identity", identity), map=Map(2, aggregate))
    settled = await Invocation(graph, input=[1, 2], event_sink=sink).run()
    [event] = sink.of("Aggregated")
    [completed] = sink.of("NodeCompleted")
    assert event.sequence < completed.sequence
    assert event.data is completed.data is settled.outputs["exit"] is produced
    assert settled.outputs == {"exit": {"total": 3}}
