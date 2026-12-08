"""Committed business messages, source identity, and sink isolation."""

import asyncio
import time
import weakref
from collections.abc import AsyncIterator, Iterator
from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from pydantic import BaseModel

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    Edge,
    ErrorInfo,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    UserEvent,
    UserEventContext,
    UserEventSpec,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def identity(value: int) -> int:
    return value


def scalar(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(ctx.phase, ctx.value)


def error_message(ctx: UserEventContext) -> UserEventSpec:
    assert isinstance(ctx.value, ErrorInfo)
    assert ctx.unit_index is ctx.attempt is ctx.handler is None
    return UserEventSpec(ctx.phase, ctx.value.phase)


class RuntimeSink:
    level = "standard"

    def __init__(self) -> None:
        self.events: list[RuntimeEvent] = []

    def append(self, event: RuntimeEvent) -> None:
        self.events.append(event)


def workflow(handler=identity, **options: Any) -> Workflow:
    return Workflow("test", (Node("exit", Operator("op", handler), **options),), ())


@pytest.mark.parametrize("user_on", [False, True])
@pytest.mark.parametrize("runtime_on", [False, True])
async def test_reusable_ir_and_independent_sinks(user_on, runtime_on) -> None:
    contexts = []

    async def produce(value: int) -> int:
        await asyncio.sleep(0)
        return value + 1

    def record(ctx: UserEventContext) -> UserEventSpec:
        contexts.append(ctx)
        return scalar(ctx)

    mappers = {"call_output": record, "node_output": record}
    ir = WorkflowCompiler().compile(workflow(produce, user_events=mappers))
    mappers.clear()
    user: list[UserEvent] = []
    runtime = RuntimeSink()
    started = time.time_ns() // 1_000
    result = await Invocation(
        ir,
        input=41,
        invocation_id="invocation",
        event_sink=runtime if runtime_on else None,
        user_event_sink=user if user_on else None,
    ).run()
    assert result.outputs == {"exit": 42}
    assert bool(runtime.events) is runtime_on
    if runtime_on:
        assert [event.sequence for event in runtime.events] == list(
            range(1, len(runtime.events) + 1)
        )
    if not user_on:
        assert not user and not contexts
        return
    assert [(event.phase, event.sequence) for event in user] == [
        ("call_output", 1),
        ("node_output", 2),
    ]
    assert all(started <= event.timestamp <= time.time_ns() // 1_000 for event in user)
    assert all(
        (e.invocation_id, e.node_id, e.scope, e.payload)
        == ("invocation", "exit", (), 42)
        for e in user
    )
    call, node = contexts
    assert (call.unit_index, call.attempt, call.segment_index, call.handler) == (
        0,
        1,
        1,
        "entry",
    )
    assert node.unit_index is node.attempt is node.segment_index is node.handler is None
    assert not any(hasattr(call, field) for field in ("input", "context", "history"))
    with pytest.raises(FrozenInstanceError):
        user[0].kind = "overwritten"


@pytest.mark.parametrize("config", [[], {"unknown": scalar}, {"node_output": 1}])
def test_invalid_mapper_configuration(config: Any) -> None:
    with pytest.raises(
        WorkflowCompileError, match="UserEventMapper|User Event|user_events"
    ):
        Invocation(workflow(user_events=config), input=1)


def test_asynchronous_mapper_is_rejected() -> None:
    async def mapper(ctx: UserEventContext) -> UserEventSpec:
        return scalar(ctx)

    with pytest.raises(WorkflowCompileError, match="synchronous"):
        Invocation(workflow(user_events={"node_output": mapper}), input=1)


async def test_invalid_results_and_ordinary_sink_failures_are_independent(
    caplog,
) -> None:
    cycle = []
    cycle.append(cycle)
    attempts: list[UserEvent] = []
    authored = {"items": [1]}

    def mapper(ctx: UserEventContext) -> Any:
        match ctx.value:
            case 0:
                return None
            case 1:
                return "wrong"
            case 2:
                return UserEventSpec(" ", None)
            case 3:
                return UserEventSpec("cycle", cycle)
            case 4:
                return UserEventSpec("number", float("nan"))
            case 5:
                raise ValueError("mapping failed")
            case 6:
                return UserEventSpec("nullable", None)
            case _:
                return UserEventSpec("owned", authored)

    class UserSink:
        def append(self, event: UserEvent) -> None:
            attempts.append(event)
            if event.sequence == 1:
                raise ValueError("delivery failed")

    result = await Invocation(
        workflow(map=Map(1), user_events={"call_output": mapper}),
        input=list(range(8)),
        user_event_sink=UserSink(),
    ).run()
    assert result.outputs == {"exit": list(range(8))} and not result.errors
    assert [(e.sequence, e.kind, e.unit_index) for e in attempts] == [
        (1, "nullable", 6),
        (2, "owned", 7),
    ]
    authored["items"].append(2)
    assert attempts[0].payload is None and attempts[1].payload == {"items": [1]}
    with pytest.raises(TypeError):
        attempts[1].payload["items"] = []
    assert "mapping failed" in caplog.text and "delivery failed" in caplog.text
    assert sum("User Event spec failed" in message for message in caplog.messages) == 4


class DTO(BaseModel):
    items: list[int]


async def test_mapper_can_encode_dto_and_node_message_precedes_condition() -> None:
    def produce() -> DTO:
        return DTO(items=[3])

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context["saved"] = ctx.output.items[0]
        calls.append("binding")

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        calls.append("mapper")
        with pytest.raises(AttributeError):
            ctx.value.items.append(9)
        return UserEventSpec("dto", ctx.value.model_dump())

    def condition(ctx: ConditionContext) -> bool:
        assert ctx.context["saved"] == 3 and ctx.output.items == [3]
        calls.append("condition")
        raise ValueError("edge failed")

    def exit_node() -> None:
        pytest.fail("The rejected edge must not run its target.")

    calls = []
    sink: list[UserEvent] = []
    graph = Workflow(
        "route",
        (
            Node(
                "make",
                Operator("make", produce),
                output_binding=bind,
                user_events={"node_output": mapper, "error": error_message},
            ),
            Node("exit", Operator("exit", exit_node)),
        ),
        (Edge("route", "make", "exit", condition),),
    )
    result = await Invocation(graph, user_event_sink=sink).run()
    assert result.state.status == "failed" and result.errors[0].phase == "condition"
    assert calls == ["binding", "mapper", "condition"]
    assert [(e.phase, e.payload) for e in sink] == [("node_output", {"items": [3]})]


class Sum:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("values", [[1, 3], []])
async def test_map_stream_phases(asynchronous, values) -> None:
    def sync_chunks(value: int) -> Iterator[int]:
        yield value
        yield value + 1

    async def async_chunks(value: int) -> AsyncIterator[int]:
        yield value
        await asyncio.sleep(0)
        yield value + 1

    def aggregate(ctx: AggregationContext) -> int:
        return sum(ctx.outputs)

    sink: list[UserEvent] = []
    result = await Invocation(
        workflow(
            async_chunks if asynchronous else sync_chunks,
            map=Map(2, aggregate),
            stream=Stream(Sum()),
            user_events={
                phase: scalar for phase in ("chunk", "call_output", "node_output")
            },
        ),
        input=values,
        user_event_sink=sink,
    ).run()
    assert result.outputs == {"exit": sum(2 * value + 1 for value in values)}
    assert sink[-1].phase == "node_output" and sink[-1].unit_index is None
    assert len(sink) == 3 * len(values) + 1
    for index, value in enumerate(values):
        unit = [e for e in sink if e.unit_index == index]
        assert [(e.phase, e.payload) for e in unit] == [
            ("chunk", value),
            ("chunk", value + 1),
            ("call_output", 2 * value + 1),
        ]
        assert all((event.attempt, event.segment_index) == (1, 1) for event in unit)
    if asynchronous and values:
        assert [e.unit_index for e in sink[:2]] == [0, 1]


@pytest.mark.parametrize(
    "failure", ["chunk_contract", "stream_reducer", "aggregation", "output_binding"]
)
async def test_partial_progress_survives_final_failure(failure) -> None:
    calls = []

    def chunks(value: int) -> Iterator[int]:
        calls.append(value)
        yield value
        if failure == "chunk_contract":
            yield "invalid"

    class Reducer(Sum):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            if failure == "stream_reducer":
                raise ValueError("invalid reducer")
            return super().add(ctx, state, chunk)

    def aggregate(ctx: AggregationContext) -> int:
        if failure == "aggregation":
            raise ValueError("invalid aggregate")
        return sum(ctx.outputs)

    def bind(ctx: OutputBindingContext) -> None:
        if failure == "output_binding":
            raise ValueError("invalid binding")

    sink: list[UserEvent] = []
    result = await Invocation(
        workflow(
            chunks,
            map=Map(1, aggregate),
            stream=Stream(Reducer()),
            retry=RetryPolicy(3),
            output_binding=bind,
            user_events={
                "chunk": scalar,
                "call_output": scalar,
                "node_output": scalar,
                "error": error_message,
            },
        ),
        input=[7],
        user_event_sink=sink,
    ).run()
    assert result.state.status == "failed" and result.errors[0].phase == failure
    assert calls == [7]
    expected = [("chunk", 7)]
    if failure in ("aggregation", "output_binding"):
        expected.append(("call_output", 7))
    assert [(e.phase, e.payload) for e in sink] == [*expected, ("error", failure)]


@pytest.mark.parametrize("timeout", [False, True])
async def test_stream_retry_records_real_chunks_and_final_attempt(timeout) -> None:
    attempts = 0

    async def chunks(value: int) -> AsyncIterator[int]:
        nonlocal attempts
        attempts += 1
        yield value + attempts
        if attempts == 1:
            if timeout:
                await asyncio.Future()
            raise ValueError("retry")

    sink: list[UserEvent] = []
    result = await Invocation(
        workflow(
            chunks,
            stream=Stream(Sum()),
            retry=RetryPolicy(2),
            timeout=TimeoutPolicy(0.02) if timeout else None,
            user_events={
                "chunk": scalar,
                "call_output": scalar,
                "error": error_message,
            },
        ),
        input=7,
        user_event_sink=sink,
    ).run()
    assert result.outputs == {"exit": 9}
    assert [(e.phase, e.payload, e.attempt) for e in sink] == [
        ("chunk", 8, 1),
        ("chunk", 9, 2),
        ("call_output", 9, 2),
    ]


@pytest.mark.parametrize("runtime_on", [False, True])
async def test_immediate_response_and_repeated_suspension(runtime_on) -> None:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"prompt": "first"}, output=value)

    def continue_call(value: int, response: int) -> int | Suspension:
        if response == 2:
            return RuntimeAPI.current().suspend(
                request={"prompt": "again"}, output=value + 2
            )
        return value + response

    def suspended(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("prompt", {"request": ctx.request, "output": ctx.value})

    def append(event: UserEvent) -> None:
        received.append(event)
        if event.phase == "suspended":
            [sid] = invocation.result.state.suspensions
            assert sid == event.suspension_id
            invocation.respond({sid: 2 if event.segment_index == 1 else 4})

    class Sink:
        def append(self, event: UserEvent) -> None:
            append(event)

    node = Node(
        "exit",
        Operator("ask", ask, continuations={"continue": continue_call}),
        user_events={
            "suspended": suspended,
            "responded": scalar,
            "call_output": scalar,
            "node_output": scalar,
        },
    )
    received: list[UserEvent] = []
    invocation = Invocation(
        Workflow("interactive", (node,), ()),
        input=1,
        user_event_sink=Sink(),
        event_sink=RuntimeSink() if runtime_on else None,
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 7} and not result.state.suspensions
    first, answer, second, answer2, call, node = received
    assert [e.phase for e in received] == [
        "suspended",
        "responded",
        "suspended",
        "responded",
        "call_output",
        "node_output",
    ]
    assert [e.sequence for e in received] == list(range(1, 7))
    assert first.payload == {"request": {"prompt": "first"}, "output": 1}
    assert second.payload == {"request": {"prompt": "again"}, "output": 3}
    assert first.suspension_id == answer.suspension_id != second.suspension_id
    assert second.suspension_id == answer2.suspension_id
    assert answer.payload == 2 and answer2.payload == 4
    assert (answer.handler, answer.handler_name, answer.segment_index) == (
        "entry",
        None,
        1,
    )
    assert (answer2.handler_name, answer2.continuation_name, answer2.segment_index) == (
        "continue",
        "continue",
        2,
    )
    assert (call.handler, call.handler_name, call.segment_index) == (
        "continuation",
        "continue",
        3,
    )
    assert node.segment_index is None


async def test_runtime_sink_can_respond_before_user_suspension_delivery() -> None:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"prompt": "reply"}, output=value)

    def finish(value: int, response: int) -> int:
        return value + response

    class RespondingRuntimeSink(RuntimeSink):
        def append(self, event: RuntimeEvent) -> None:
            super().append(event)
            if event.event_type == "OperatorCallSuspended":
                [sid] = invocation.result.state.suspensions
                invocation.respond({sid: 6})

    def prompt(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("prompt", ctx.request)

    sink: list[UserEvent] = []
    runtime = RespondingRuntimeSink()
    invocation = Invocation(
        Workflow(
            "runtime-responder",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"finish": finish}),
                    user_events={
                        "suspended": prompt,
                        "responded": scalar,
                        "call_output": scalar,
                    },
                ),
            ),
            (),
        ),
        input=2,
        event_sink=runtime,
        user_event_sink=sink,
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 8} and not result.state.suspensions
    by_phase = {e.phase: e for e in sink}
    suspended = by_phase["suspended"]
    responded = by_phase["responded"]
    assert suspended.suspension_id == responded.suspension_id
    assert suspended.payload == {"prompt": "reply"} and responded.payload == 6
    assert responded.handler == "entry" and responded.segment_index == 1
    assert by_phase["call_output"].segment_index == 2
    types = [event.event_type for event in runtime.events]
    assert types.index("OperatorCallSuspended") < types.index("SuspensionResponded")


@pytest.mark.parametrize("use_resume", [False, True])
async def test_batch_response_is_atomic_and_preserves_acceptance_order(
    use_resume,
) -> None:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        return value + response

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        assert not invocation.result.state.suspensions
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond({other: 3})
        return scalar(ctx)

    sink: list[UserEvent] = []
    invocation = Invocation(
        Workflow(
            "interactive",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"finish": finish}),
                    map=Map(2),
                    user_events={"responded": mapper, "call_output": scalar},
                ),
            ),
            (),
        ),
        input=[1, 2],
        user_event_sink=sink,
    )
    first = await invocation.run()
    one, other = first.state.suspensions
    with pytest.raises(InvocationControlError, match="Invalid response"):
        invocation.respond({one: 10, other: "wrong"})
    assert set(invocation.result.state.suspensions) == {one, other} and not sink
    batch = {other: 20, one: 10}
    if use_resume:
        result = await invocation.resume(batch)
    else:
        invocation.respond(batch)
        assert invocation.result.state.status == "suspended"
        assert [e.phase for e in sink] == ["responded", "responded"]
        result = await invocation.run()
    assert result.outputs == {"exit": [11, 22]}
    assert [(e.suspension_id, e.unit_index, e.payload) for e in sink[:2]] == [
        (other, 1, 20),
        (one, 0, 10),
    ]
    assert all(e.phase == "call_output" and e.segment_index == 2 for e in sink[2:])


async def test_map_failure_invalidates_suspension_before_error_mapper() -> None:
    def start(value: int) -> Suspension:
        if value == 1:
            return RuntimeAPI.current().suspend(request=None, output=value)
        raise ValueError("unit failed")

    def finish(value: int, response: int) -> int:
        return value + response

    def failure(ctx: UserEventContext) -> UserEventSpec:
        assert not invocation.result.state.suspensions
        assert invocation.result.errors[0].unit_index == 1
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond({sink[0].suspension_id: 9})
        return error_message(ctx)

    sink: list[UserEvent] = []
    invocation = Invocation(
        Workflow(
            "map-failure",
            (
                Node(
                    "exit",
                    Operator("map", start, continuations={"finish": finish}),
                    map=Map(1),
                    user_events={
                        "suspended": scalar,
                        "responded": scalar,
                        "error": failure,
                    },
                ),
            ),
            (),
        ),
        input=[1, 2],
        user_event_sink=sink,
    )
    result = await invocation.run()
    assert result.state.status == "failed"
    assert [e.phase for e in sink] == ["suspended", "error"]


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_only_real_node_failures_are_mapped_under_each_policy(policy) -> None:
    working = asyncio.Event()
    unwound = asyncio.Event()

    async def fail() -> int:
        await working.wait()
        raise ValueError("operator failed")

    async def healthy() -> int:
        working.set()
        try:
            await failure_delivered.wait()
            return 8
        finally:
            unwound.set()

    async def downstream() -> int:
        return 9

    class Sink:
        def append(self, event: UserEvent) -> None:
            events.append(event)
            if event.phase == "error":
                failure_delivered.set()

    failure_delivered = asyncio.Event()
    events: list[UserEvent] = []
    mappers = {"error": error_message, "call_output": scalar, "node_output": scalar}
    graph = Workflow(
        "failure",
        (
            Node("split", Operator("split", identity)),
            Node("bad", Operator("bad", fail), user_events=mappers),
            Node("good", Operator("good", healthy), user_events=mappers),
            Node("downstream", Operator("end", downstream), user_events=mappers),
            Node("join", Operator("join", downstream), user_events=mappers),
        ),
        (
            Edge("bad", "split", "bad"),
            Edge("good", "split", "good"),
            Edge("downstream", "good", "downstream"),
            Edge("bad-join", "bad", "join"),
            Edge("good-join", "good", "join"),
        ),
        failure_policy=policy,
    )
    result = await Invocation(graph, input=0, user_event_sink=Sink()).run()
    assert result.state.status == "failed" and unwound.is_set()
    assert [(e.phase, e.node_id) for e in events if e.phase == "error"] == [
        ("error", "bad")
    ]
    assert [e.node_id for e in events if e.phase == "node_output"] == {
        "fail_fast": [],
        "continue_running_node": ["good"],
        "continue_running_branch": ["good", "downstream"],
    }[policy]


async def test_loop_occurrences_and_skipped_routes() -> None:
    def inc(value: int) -> int:
        return value + 1

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output == 3

    events: list[UserEvent] = []
    mappers = {"error": error_message, "node_output": scalar}
    graph = Workflow(
        "loop",
        (
            Node("start", Operator("start", identity)),
            Node("body", Operator("body", inc), user_events=mappers),
            Node("exit", Operator("exit", identity), user_events=mappers),
        ),
        (
            Edge("enter", "start", "body"),
            Edge("back", "body", "body", again),
            Edge("out", "body", "exit", done),
        ),
    )
    result = await Invocation(graph, input=0, user_event_sink=events).run()
    assert result.outputs == {"exit": 3}
    assert [e.payload for e in events] == [1, 2, 3, 3]
    assert [
        [(frame.loop_region_id, frame.iteration) for frame in e.scope] for e in events
    ] == [[("back", 1)], [("back", 2)], [("back", 3)], []]


async def test_cancellation_does_not_invent_output_or_error() -> None:
    entered = asyncio.Event()

    async def run() -> int:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return 7

    events: list[UserEvent] = []
    invocation = Invocation(
        workflow(
            run,
            user_events={
                "call_output": scalar,
                "node_output": scalar,
                "error": error_message,
            },
        ),
        user_event_sink=events,
    )
    task = asyncio.create_task(invocation.run())
    await entered.wait()
    result = await invocation.cancel()
    assert await task is result and result.state.status == "cancelled"
    assert not events


@pytest.mark.parametrize("source", ["mapper", "sink", "recorder"])
async def test_chunk_delivery_signals_and_core_defects_propagate(
    source, monkeypatch
) -> None:
    from autoagent.core import _user_event_recording

    class Signal(BaseException):
        pass

    error = RuntimeError("recording defect") if source == "recorder" else Signal("stop")
    closed = []

    def chunks() -> Iterator[int]:
        try:
            yield 1
        finally:
            closed.append(True)

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        if source == "mapper":
            raise error
        return scalar(ctx)

    class Sink:
        def append(self, event: UserEvent) -> None:
            raise error

    def bad_clock() -> int:
        raise error

    if source == "recorder":
        monkeypatch.setattr(_user_event_recording, "time_ns", bad_clock)
    invocation = Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events={"chunk": mapper}),
        user_event_sink=Sink(),
    )
    with pytest.raises(type(error)) as captured:
        await invocation.run()
    assert captured.value is error and closed == [True]
    assert invocation.result.state.status == "failed" and not invocation.result.errors


async def test_mapper_does_not_keep_business_objects_alive() -> None:
    raw = []
    snapshots = []
    consuming = asyncio.Event()
    release = asyncio.Event()

    def produce() -> DTO:
        value = DTO(items=[1, 2, 3])
        raw.append(weakref.ref(value))
        return value

    def consume(value: DTO) -> int:
        return len(value.items)

    async def hold(value: int) -> int:
        consuming.set()
        await release.wait()
        return value

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        snapshots.append(weakref.ref(ctx.value))
        return UserEventSpec("count", len(ctx.value.items))

    events: list[UserEvent] = []
    graph = Workflow(
        "lifetime",
        (
            Node(
                "make", Operator("make", produce), user_events={"call_output": mapper}
            ),
            Node("consume", Operator("consume", consume)),
            Node("exit", Operator("hold", hold)),
        ),
        (Edge("consume", "make", "consume"), Edge("hold", "consume", "exit")),
    )
    invocation = Invocation(graph, user_event_sink=events)
    drive = asyncio.create_task(invocation.run())
    await consuming.wait()
    try:
        assert raw[0]() is None and snapshots[0]() is None
    finally:
        release.set()
        result = await drive
    assert result.outputs == {"exit": 3} and [e.payload for e in events] == [3]


async def test_slow_chunk_delivery_consumes_existing_timeout_budget() -> None:
    def chunks(value: int) -> Iterator[int]:
        yield value

    class Slow:
        def append(self, event: UserEvent) -> None:
            time.sleep(0.03)

    result = await Invocation(
        workflow(
            chunks,
            stream=Stream(Sum()),
            timeout=TimeoutPolicy(0.02),
            user_events={"chunk": scalar},
        ),
        input=1,
        user_event_sink=Slow(),
    ).run()
    assert result.state.status == "failed" and result.errors[0].phase == "timeout"


async def test_disabled_or_unmapped_phase_does_not_read_user_event_clock(
    monkeypatch,
) -> None:
    from autoagent.core import _user_event_recording

    def unavailable() -> int:
        pytest.fail("The User Event clock must stay unused.")

    def forbidden(ctx: UserEventContext) -> UserEventSpec:
        pytest.fail("The unmapped or disabled phase must not call a mapper.")

    def chunks(value: int) -> Iterator[int]:
        yield value

    monkeypatch.setattr(_user_event_recording, "time_ns", unavailable)
    disabled = await Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events={"chunk": forbidden}),
        input=1,
    ).run()
    unmapped = await Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events={"suspended": forbidden}),
        input=1,
        user_event_sink=[],
    ).run()
    assert disabled.outputs == unmapped.outputs == {"exit": 1}


async def test_response_to_streaming_continuation_keeps_retry_identity() -> None:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    async def stream(value: int, response: int) -> AsyncIterator[int]:
        yield value + response
        if not response:
            raise ValueError("retry from entry")

    events: list[UserEvent] = []
    invocation = Invocation(
        Workflow(
            "streaming-continuation",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"stream": stream}),
                    stream=Stream(Sum()),
                    retry=RetryPolicy(2),
                    user_events={
                        "suspended": scalar,
                        "responded": scalar,
                        "chunk": scalar,
                        "call_output": scalar,
                        "error": error_message,
                    },
                ),
            ),
            (),
        ),
        input=4,
        user_event_sink=events,
    )
    first = await invocation.run()
    [one] = first.state.suspensions
    second = await invocation.resume({one: 0})
    [two] = second.state.suspensions
    result = await invocation.resume({two: 3})
    assert result.outputs == {"exit": 7}
    assert [(e.phase, e.attempt, e.segment_index, e.handler) for e in events] == [
        ("suspended", 1, 1, "entry"),
        ("responded", 1, 1, "entry"),
        ("chunk", 1, 2, "continuation"),
        ("suspended", 2, 1, "entry"),
        ("responded", 2, 1, "entry"),
        ("chunk", 2, 2, "continuation"),
        ("call_output", 2, 2, "continuation"),
    ]
