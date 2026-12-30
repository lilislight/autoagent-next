"""Committed business messages, source identity, and sink isolation."""

import asyncio
import time
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import FrozenInstanceError, fields
from types import MappingProxyType
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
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
    UserEventMapper,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)

from .event_helpers import handlers


def identity(value: int) -> int:
    return value


def scalar(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(type=ctx.phase, data=ctx.value)


def error_message(ctx: UserEventContext) -> UserEventSpec:
    assert isinstance(ctx.value, ErrorInfo)
    assert ctx.unit_index is ctx.attempt is ctx.handler is None
    return UserEventSpec(ctx.phase, ctx.value.phase, persist=False)


def capture_contexts(
    contexts: list[UserEventContext], mapper: UserEventMapper = scalar
) -> UserEventMapper:
    def record(ctx: UserEventContext) -> UserEventSpec | None:
        contexts.append(ctx)
        return mapper(ctx)

    return record


def test_public_user_event_fields() -> None:
    spec = UserEventSpec(type="notice", data=None)
    event = UserEvent(
        invocation_id="inv", sequence=1, timestamp=2, type="notice", data=None
    )
    assert spec.persist is event.persist is True
    assert UserEventSpec("notice", None) == spec
    assert UserEvent("inv", 1, 2, "notice", None) == event
    assert tuple(field.name for field in fields(spec)) == ("type", "data", "persist")
    assert tuple(field.name for field in fields(event)) == (
        "invocation_id",
        "sequence",
        "timestamp",
        "type",
        "data",
        "persist",
    )
    assert not hasattr(spec, "__dict__") and not hasattr(event, "__dict__")
    for field in (
        "kind",
        "payload",
        "phase",
        "node_id",
        "scope",
        "unit_index",
        "attempt",
        "segment_index",
        "handler",
        "handler_name",
        "suspension_id",
        "continuation_name",
        "source",
        "details",
        "metadata",
    ):
        assert not hasattr(event, field)
    assert not hasattr(spec, "kind") and not hasattr(spec, "payload")
    with pytest.raises(FrozenInstanceError):
        spec.data = "overwritten"
    with pytest.raises(FrozenInstanceError):
        event.persist = False


class RecordEvents:
    runtime_level = "standard"

    def __init__(
        self,
        user: Callable[[UserEvent], None] | None = None,
        *,
        runtime_enabled: bool = False,
        user_enabled: bool = True,
    ) -> None:
        self.collect_runtime = runtime_enabled
        self.collect_user = user_enabled
        self.runtime_events: list[RuntimeEvent] = []
        self._user = user

    def record_runtime(self, event: RuntimeEvent) -> None:
        assert self.collect_runtime
        self.runtime_events.append(event)

    def record_user(self, event: UserEvent) -> None:
        assert self.collect_user
        if self._user is not None:
            self._user(event)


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

    mappers = UserEvents(call_output=record, node_output=record)
    ir = WorkflowCompiler().compile(workflow(produce, user_events=mappers))
    with pytest.raises(FrozenInstanceError):
        mappers.call_output = None
    user: list[UserEvent] = []
    sink = RecordEvents(user.append, runtime_enabled=runtime_on, user_enabled=user_on)
    started = time.time_ns() // 1_000
    result = await Invocation(
        ir,
        input=41,
        invocation_id="invocation",
        **handlers(sink),
    ).run()
    assert result.outputs == {"exit": 42}
    assert bool(sink.runtime_events) is runtime_on
    if runtime_on:
        assert [event.sequence for event in sink.runtime_events] == list(
            range(1, len(sink.runtime_events) + 1)
        )
    if not user_on:
        assert not user and not contexts
        return
    assert [(event.type, event.sequence) for event in user] == [
        ("call_output", 1),
        ("node_output", 2),
    ]
    assert all(started <= event.timestamp <= time.time_ns() // 1_000 for event in user)
    assert [(e.invocation_id, e.data) for e in user] == [("invocation", 42)] * 2
    assert [(ctx.invocation_id, ctx.node_id, ctx.scope) for ctx in contexts] == [
        ("invocation", "exit", ())
    ] * 2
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
        user[0].type = "overwritten"


@pytest.mark.parametrize(
    "config",
    [
        [],
        {"node_output": scalar},
        UserEvents(node_output=1),
        UserEvents(error=lambda: None),
    ],
)
def test_invalid_mapper_configuration(config: Any) -> None:
    with pytest.raises(
        WorkflowCompileError, match="UserEventMapper|User Event|user_events"
    ):
        Invocation(workflow(user_events=config), input=1)


def test_asynchronous_mapper_is_rejected() -> None:
    async def mapper(ctx: UserEventContext) -> UserEventSpec:
        return scalar(ctx)

    with pytest.raises(WorkflowCompileError, match="synchronous"):
        Invocation(workflow(user_events=UserEvents(node_output=mapper)), input=1)


async def test_invalid_results_and_ordinary_sink_failures_are_independent(
    caplog,
) -> None:
    cycle = []
    cycle.append(cycle)
    attempts: list[UserEvent] = []
    units = []
    authored = {"items": [1]}

    def mapper(ctx: UserEventContext) -> Any:
        units.append(ctx.unit_index)
        match ctx.value:
            case 0:
                return None
            case 1:
                return "wrong"
            case 2:
                return UserEventSpec(" ", None)
            case 3:
                return UserEventSpec("cycle", cycle, persist=False)
            case 4:
                return UserEventSpec("number", float("nan"))
            case 5:
                raise ValueError("mapping failed")
            case 6:
                return UserEventSpec("nullable", None, persist=False)
            case _:
                return UserEventSpec("owned", authored)

    class BrokenSink(RecordEvents):
        def record_user(self, event: UserEvent) -> None:
            attempts.append(event)
            if event.sequence == 1:
                raise ValueError("delivery failed")

    result = await Invocation(
        workflow(map=Map(1), user_events=UserEvents(call_output=mapper)),
        input=list(range(8)),
        **handlers(BrokenSink()),
    ).run()
    assert result.outputs == {"exit": list(range(8))} and not result.errors
    assert units == list(range(8))
    assert [(e.sequence, e.type) for e in attempts] == [
        (1, "cycle"),
        (2, "number"),
        (3, "nullable"),
        (4, "owned"),
    ]
    assert attempts[0].data is cycle
    assert attempts[0].persist is attempts[2].persist is False
    assert attempts[2].data is None and attempts[3].data is authored
    assert type(attempts[3].data) is dict
    assert "mapping failed" in caplog.text and "delivery failed" in caplog.text
    assert sum("User Event spec failed" in message for message in caplog.messages) == 2


async def test_disabled_runtime_does_not_read_level() -> None:
    class UserOnly(RecordEvents):
        @property
        def runtime_level(self) -> str:
            pytest.fail(
                "Runtime level must be read only when Runtime Event is enabled."
            )

    events: list[UserEvent] = []
    sink = UserOnly(events.append)
    graph = workflow(user_events=UserEvents(node_output=scalar))
    first = Invocation(graph, input=1, **handlers(sink))
    second = Invocation(graph, input=2, **handlers(sink))
    await asyncio.gather(first.run(), second.run())
    assert [(e.invocation_id, e.sequence, e.data) for e in events] == [
        (first.id, 1, 1),
        (second.id, 1, 2),
    ]
    assert not sink.runtime_events


async def test_shared_sink_captures_enablement_per_invocation() -> None:
    class Configurable(RecordEvents):
        def record_runtime(self, event: RuntimeEvent) -> None:
            self.runtime_events.append(event)

        def record_user(self, event: UserEvent) -> None:
            events.append(event)

    events: list[UserEvent] = []
    sink = Configurable(runtime_enabled=True)
    graph = workflow(user_events=UserEvents(call_output=scalar, node_output=scalar))
    first = Invocation(graph, input=7, **handlers(sink))
    sink.collect_runtime = sink.collect_user = False
    off = Invocation(graph, input=8, **handlers(sink))
    sink.collect_runtime = sink.collect_user = True
    second = Invocation(graph, input=9, **handlers(sink))
    sink.collect_runtime = sink.collect_user = False
    await asyncio.gather(first.run(), off.run(), second.run())
    for invocation in (first, second):
        assert [
            event.sequence
            for event in sink.runtime_events
            if event.invocation_id == invocation.id
        ] == list(range(1, 8))
        assert [
            event.sequence for event in events if event.invocation_id == invocation.id
        ] == [1, 2]
    assert not any(e.invocation_id == off.id for e in [*sink.runtime_events, *events])


async def test_malformed_specs_are_isolated_and_native_data_passes_through(
    caplog,
) -> None:
    class UntrustedType(type):
        def __hash__(self) -> int:
            raise ValueError("untrusted type hash")

        def __getattribute__(self, name: str) -> Any:
            if name == "__name__":
                raise ValueError("untrusted name")
            return super().__getattribute__(name)

    class UntrustedValue(metaclass=UntrustedType):
        @property
        def __class__(self) -> type:
            raise ValueError("untrusted class")

    class MessageType(str):
        def strip(self, chars=None) -> str:
            raise ValueError("untrusted strip")

        def __str__(self) -> str:
            raise ValueError("untrusted conversion")

    malformed = UntrustedValue()
    proxy_payload = MappingProxyType({"answer": [42]})
    specs = [
        UserEventSpec(malformed, 1),
        UserEventSpec("   ", 2),
        UserEventSpec(MessageType(" object "), {"nested": malformed}),
        UserEventSpec("proxy", proxy_payload),
    ]

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        return specs[ctx.value]

    events: list[UserEvent] = []
    result = await Invocation(
        workflow(map=Map(1), user_events=UserEvents(call_output=mapper)),
        input=list(range(len(specs))),
        **handlers(RecordEvents(events.append)),
    ).run()
    assert result.outputs == {"exit": list(range(len(specs)))} and not result.errors
    assert [(e.sequence, e.type) for e in events] == [(1, " object "), (2, "proxy")]
    assert type(events[0].type) is str
    assert events[0].data["nested"] is malformed
    assert events[1].data is proxy_payload
    assert sum("User Event spec failed" in message for message in caplog.messages) == 2


@pytest.mark.parametrize("source", ["mapper", "core"])
async def test_user_mapping_preserves_control_and_core_exceptions(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoagent.core import _user_event_recording

    signal = asyncio.CancelledError("mapper cancelled")
    defect = RuntimeError("recorder defect")

    if source == "core":
        monkeypatch.setattr(
            _user_event_recording, "time_ns", lambda: (_ for _ in ()).throw(defect)
        )

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        if source == "mapper":
            raise signal
        return UserEventSpec("value", ctx.value)

    inv = Invocation(
        workflow(user_events=UserEvents(node_output=mapper)),
        input=1,
        **handlers(RecordEvents()),
    )
    expected = signal if source == "mapper" else defect
    with pytest.raises(type(expected)) as raised:
        await inv.run()
    assert raised.value is expected and not inv.result.errors
    assert inv.result.state.status == ("cancelled" if source == "mapper" else "failed")


async def test_mapper_can_encode_dto_and_node_message_precedes_condition() -> None:
    pydantic = pytest.importorskip("pydantic")

    class DTO(pydantic.BaseModel):
        items: list[int]

    def produce() -> DTO:
        return DTO(items=[3])

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        calls.append("binding")
        return ContextPatch(set={"saved": ctx.output.items[0]})

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        calls.append("mapper")
        assert ctx.phase == "node_output"
        assert type(ctx.value) is DTO and type(ctx.value.items) is list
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
                user_events=UserEvents(node_output=mapper, error=error_message),
            ),
            Node("exit", Operator("exit", exit_node)),
        ),
        (Edge("route", "make", "exit", condition),),
    )
    result = await Invocation(graph, **handlers(RecordEvents(sink.append))).run()
    assert result.state.status == "failed" and result.errors[0].phase == "condition"
    assert calls == ["binding", "mapper", "condition"]
    assert [(e.type, e.data) for e in sink] == [("dto", {"items": [3]})]


class Sum:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


async def test_transient_stream_deltas_are_delivered_before_persistent_result() -> None:
    events: list[UserEvent] = []

    def chunks() -> Iterator[int]:
        yield 2
        assert len(events) == 1
        yield 3
        assert len(events) == 2

    mappers = UserEvents(
        chunk=lambda ctx: UserEventSpec("message.delta", ctx.value, persist=False),
        call_output=lambda ctx: UserEventSpec("message.completed", ctx.value),
    )
    result = await Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events=mappers),
        user_event_handler=events.append,
    ).run()
    assert result.outputs == {"exit": 5}
    assert [(e.sequence, e.type, e.data, e.persist) for e in events] == [
        (1, "message.delta", 2, False),
        (2, "message.delta", 3, False),
        (3, "message.completed", 5, True),
    ]
    history = [event for event in events if event.persist]
    assert [event.sequence for event in history] == [3]


async def test_persistence_is_per_event_and_invalid_flags_do_not_advance_sequence(
    caplog,
) -> None:
    class Invalid:
        def __bool__(self) -> bool:
            raise AssertionError("Persistence flags must not be coerced.")

    flags = [True, 1, False, 0, None, "false", Invalid(), True]

    def chunks() -> Iterator[int]:
        yield from range(len(flags))

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("update", ctx.value, flags[ctx.value])

    events: list[UserEvent] = []
    result = await Invocation(
        workflow(
            chunks,
            stream=Stream(Sum()),
            user_events=UserEvents(
                chunk=mapper,
                node_output=lambda ctx: UserEventSpec(
                    "update", ctx.value, persist=False
                ),
            ),
        ),
        user_event_handler=events.append,
    ).run()
    assert result.outputs == {"exit": sum(range(len(flags)))} and not result.errors
    assert [(e.sequence, e.data, e.persist) for e in events] == [
        (1, 0, True),
        (2, 2, False),
        (3, 7, True),
        (4, sum(range(len(flags))), False),
    ]
    assert (
        sum(
            "User Event spec failed" in msg and "persist" in msg
            for msg in caplog.messages
        )
        == 5
    )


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
    contexts: list[UserEventContext] = []
    mapper = capture_contexts(contexts)
    result = await Invocation(
        workflow(
            async_chunks if asynchronous else sync_chunks,
            map=Map(2, aggregate),
            stream=Stream(Sum()),
            user_events=UserEvents(
                chunk=mapper, call_output=mapper, node_output=mapper
            ),
        ),
        input=values,
        **handlers(RecordEvents(sink.append)),
    ).run()
    assert result.outputs == {"exit": sum(2 * value + 1 for value in values)}
    assert contexts[-1].phase == "node_output" and contexts[-1].unit_index is None
    assert len(sink) == 3 * len(values) + 1
    assert [(e.type, e.data) for e in sink] == [
        (ctx.phase, ctx.value) for ctx in contexts
    ]
    for index, value in enumerate(values):
        unit = [ctx for ctx in contexts if ctx.unit_index == index]
        assert [(ctx.phase, ctx.value) for ctx in unit] == [
            ("chunk", value),
            ("chunk", value + 1),
            ("call_output", 2 * value + 1),
        ]
        assert all((ctx.attempt, ctx.segment_index) == (1, 1) for ctx in unit)
    if asynchronous and values:
        assert [ctx.unit_index for ctx in contexts[:2]] == [0, 1]


@pytest.mark.parametrize("failure", ["stream_reducer", "aggregation", "output_binding"])
async def test_partial_progress_survives_final_failure(failure) -> None:
    calls = []

    def chunks(value: int) -> Iterator[int]:
        calls.append(value)
        yield value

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
            user_events=UserEvents(
                chunk=scalar,
                call_output=scalar,
                node_output=scalar,
                error=error_message,
            ),
        ),
        input=[7],
        **handlers(RecordEvents(sink.append)),
    ).run()
    assert result.state.status == "failed" and result.errors[0].phase == failure
    assert calls == [7]
    expected = [("chunk", 7)]
    if failure in ("aggregation", "output_binding"):
        expected.append(("call_output", 7))
    assert [(e.type, e.data) for e in sink] == [*expected, ("error", failure)]
    assert sink[-1].persist is False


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
    contexts: list[UserEventContext] = []
    mapper = capture_contexts(contexts)
    result = await Invocation(
        workflow(
            chunks,
            stream=Stream(Sum()),
            retry=RetryPolicy(2),
            timeout=TimeoutPolicy(0.02) if timeout else None,
            user_events=UserEvents(
                chunk=mapper, call_output=mapper, error=error_message
            ),
        ),
        input=7,
        **handlers(RecordEvents(sink.append)),
    ).run()
    assert result.outputs == {"exit": 9}
    assert [(ctx.phase, ctx.value, ctx.attempt) for ctx in contexts] == [
        ("chunk", 8, 1),
        ("chunk", 9, 2),
        ("call_output", 9, 2),
    ]
    assert [(event.type, event.data) for event in sink] == [
        (ctx.phase, ctx.value) for ctx in contexts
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
        return UserEventSpec(
            type="prompt",
            data={
                "request": ctx.request,
                "output": ctx.value,
                "suspension_id": ctx.suspension_id,
                "segment_index": ctx.segment_index,
            },
        )

    def append(event: UserEvent) -> None:
        received.append(event)
        if event.type == "prompt":
            [sid] = invocation.result.state.suspensions
            assert sid == event.data["suspension_id"]
            invocation.respond({sid: 2 if event.data["segment_index"] == 1 else 4})

    class Sink(RecordEvents):
        def record_user(self, event: UserEvent) -> None:
            append(event)

    contexts: list[UserEventContext] = []
    mapper = capture_contexts(contexts)
    node = Node(
        "exit",
        Operator("ask", ask, continuations={"continue": continue_call}),
        user_events=UserEvents(
            suspended=capture_contexts(contexts, suspended),
            responded=mapper,
            call_output=mapper,
            node_output=mapper,
        ),
    )
    received: list[UserEvent] = []
    invocation = Invocation(
        Workflow("interactive", (node,), ()),
        input=1,
        **handlers(Sink(runtime_enabled=runtime_on)),
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 7} and not result.state.suspensions
    first, answer, second, answer2, call, node = contexts
    assert [ctx.phase for ctx in contexts] == [
        "suspended",
        "responded",
        "suspended",
        "responded",
        "call_output",
        "node_output",
    ]
    assert [e.type for e in received] == [
        "prompt",
        "responded",
        "prompt",
        "responded",
        "call_output",
        "node_output",
    ]
    assert [e.sequence for e in received] == list(range(1, 7))
    assert received[0].data == {
        "request": {"prompt": "first"},
        "output": 1,
        "suspension_id": first.suspension_id,
        "segment_index": 1,
    }
    assert received[2].data == {
        "request": {"prompt": "again"},
        "output": 3,
        "suspension_id": second.suspension_id,
        "segment_index": 2,
    }
    assert first.suspension_id == answer.suspension_id != second.suspension_id
    assert second.suspension_id == answer2.suspension_id
    assert (
        received[1].data == answer.value == 2 and received[3].data == answer2.value == 4
    )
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

    class RespondingRuntimeSink(RecordEvents):
        def record_runtime(self, event: RuntimeEvent) -> None:
            super().record_runtime(event)
            if event.event_type == "OperatorCallSuspended":
                [sid] = invocation.result.state.suspensions
                invocation.respond({sid: 6})

    def prompt(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("prompt", ctx.request)

    sink: list[UserEvent] = []
    contexts: list[UserEventContext] = []
    mapper = capture_contexts(contexts)
    runtime = RespondingRuntimeSink(sink.append, runtime_enabled=True)
    invocation = Invocation(
        Workflow(
            "runtime-responder",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"finish": finish}),
                    user_events=UserEvents(
                        suspended=capture_contexts(contexts, prompt),
                        responded=mapper,
                        call_output=mapper,
                    ),
                ),
            ),
            (),
        ),
        input=2,
        **handlers(runtime),
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 8} and not result.state.suspensions
    assert [(e.sequence, e.type, e.data) for e in sink] == [
        (1, "responded", 6),
        (2, "prompt", {"prompt": "reply"}),
        (3, "call_output", 8),
    ]
    by_phase = {ctx.phase: ctx for ctx in contexts}
    suspended = by_phase["suspended"]
    responded = by_phase["responded"]
    assert suspended.suspension_id == responded.suspension_id
    assert suspended.request == {"prompt": "reply"} and responded.value == 6
    assert responded.handler == "entry" and responded.segment_index == 1
    assert by_phase["call_output"].segment_index == 2
    types = [event.event_type for event in runtime.runtime_events]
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
    contexts: list[UserEventContext] = []
    invocation = Invocation(
        Workflow(
            "interactive",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"finish": finish}),
                    map=Map(2),
                    user_events=UserEvents(
                        responded=capture_contexts(contexts, mapper),
                        call_output=capture_contexts(contexts),
                    ),
                ),
            ),
            (),
        ),
        input=[1, 2],
        **handlers(RecordEvents(sink.append)),
    )
    first = await invocation.run()
    one, other = first.state.suspensions
    with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
        invocation.respond({one: 10, "unknown": 20})
    assert set(invocation.result.state.suspensions) == {one, other} and not sink
    batch = {other: 20, one: 10}
    if use_resume:
        result = await invocation.resume(batch)
    else:
        invocation.respond(batch)
        assert invocation.result.state.status == "suspended"
        assert [e.type for e in sink] == ["responded", "responded"]
        result = await invocation.run()
    assert result.outputs == {"exit": [11, 22]}
    assert [(ctx.suspension_id, ctx.unit_index, ctx.value) for ctx in contexts[:2]] == [
        (other, 1, 20),
        (one, 0, 10),
    ]
    assert all(
        ctx.phase == "call_output" and ctx.segment_index == 2 for ctx in contexts[2:]
    )
    assert [(e.type, e.data) for e in sink] == [
        (ctx.phase, ctx.value) for ctx in contexts
    ]


@pytest.mark.parametrize("operation", ["respond", "resume"])
@pytest.mark.parametrize(
    ("source", "runtime_on", "user_on"),
    [
        ("runtime", True, False),
        ("runtime", True, True),
        ("mapper", False, True),
        ("user", False, True),
        ("user", True, True),
        ("nested", True, True),
    ],
)
async def test_interrupted_response_delivery_wakes_active_driver(
    operation: str, source: str, runtime_on: bool, user_on: bool
) -> None:
    inputs = [1, 2, 3] if source == "nested" else [1, 2]
    held = asyncio.Event()
    release = asyncio.Event()
    continuations_ran = asyncio.Event()
    values = []
    observations = []
    signal = asyncio.CancelledError("response delivery interrupted")

    def split() -> list[int]:
        return inputs

    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        values.append((value, response))
        if len(values) == len(inputs):
            continuations_ran.set()
        return value + response

    async def hold() -> None:
        held.set()
        await release.wait()

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        if source == "mapper":
            observations.append(tuple(invocation.result.state.suspensions))
            raise signal
        return scalar(ctx)

    class Interrupt(RecordEvents):
        def record_runtime(self, event: RuntimeEvent) -> None:
            if event.event_type != "SuspensionResponded":
                return
            remaining = tuple(invocation.result.state.suspensions)
            if source == "nested" and remaining:
                invocation.respond({remaining[0]: 30})
            if source in ("runtime", "nested"):
                observations.append(remaining)
                raise signal

        def record_user(self, event: UserEvent) -> None:
            if source == "user":
                observations.append(tuple(invocation.result.state.suspensions))
                raise signal

    graph = Workflow(
        "running-responses",
        (
            Node("start", Operator("split", split)),
            Node(
                "ask",
                Operator("ask", ask, continuations={"finish": finish}),
                map=Map(len(inputs)),
                user_events=UserEvents(responded=mapper),
            ),
            Node("hold", Operator("hold", hold)),
        ),
        (Edge("ask", "start", "ask"), Edge("hold", "start", "hold")),
    )
    invocation = Invocation(
        graph,
        **handlers(Interrupt(runtime_enabled=runtime_on, user_enabled=user_on)),
    )
    drive = asyncio.create_task(invocation.run())
    try:
        async with asyncio.timeout(2):
            await held.wait()
            while len(invocation.result.state.suspensions) != len(inputs):
                await asyncio.sleep(0)
        # Let the Driver drain the completed entry slots while its sibling is held.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        one, two, *_ = invocation.result.state.suspensions
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond({one: 10, "unknown": 20})
        assert len(invocation.result.state.suspensions) == len(inputs)
        assert not observations and not values
        with pytest.raises(asyncio.CancelledError) as raised:
            if operation == "respond":
                invocation.respond({one: 10, two: 20})
            else:
                await invocation.resume({one: 10, two: 20})
        assert raised.value is signal
        assert observations == [()] and not invocation.result.state.suspensions
        await asyncio.wait_for(continuations_ran.wait(), timeout=0.5)
    finally:
        release.set()
        result = await drive
    assert result.outputs == {"ask": [11 * value for value in inputs], "hold": None}


async def test_map_failure_invalidates_suspension_before_error_mapper() -> None:
    def start(value: int) -> Suspension:
        if value == 1:
            return RuntimeAPI.current().suspend(request=None, output=value)
        raise ValueError("unit failed")

    def finish(value: int, response: int) -> int:
        return value + response

    def suspended(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec(type=ctx.phase, data={"suspension_id": ctx.suspension_id})

    def failure(ctx: UserEventContext) -> UserEventSpec:
        assert not invocation.result.state.suspensions
        assert invocation.result.errors[0].unit_index == 1
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond({sink[0].data["suspension_id"]: 9})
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
                    user_events=UserEvents(
                        suspended=suspended, responded=scalar, error=failure
                    ),
                ),
            ),
            (),
        ),
        input=[1, 2],
        **handlers(RecordEvents(sink.append)),
    )
    result = await invocation.run()
    assert result.state.status == "failed"
    assert [e.type for e in sink] == ["suspended", "error"]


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

    class Sink(RecordEvents):
        def record_user(self, event: UserEvent) -> None:
            events.append(event)
            if event.type == "error":
                failure_delivered.set()

    failure_delivered = asyncio.Event()
    events: list[UserEvent] = []
    contexts: list[UserEventContext] = []
    mappers = UserEvents(
        error=capture_contexts(contexts, error_message),
        call_output=scalar,
        node_output=capture_contexts(contexts),
    )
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
    result = await Invocation(graph, input=0, **handlers(Sink())).run()
    assert result.state.status == "failed" and unwound.is_set()
    assert [e.type for e in events].count("error") == 1
    assert [(ctx.phase, ctx.node_id) for ctx in contexts if ctx.phase == "error"] == [
        ("error", "bad")
    ]
    expected_outputs = {
        "fail_fast": [],
        "continue_running_node": ["good"],
        "continue_running_branch": ["good", "downstream"],
    }[policy]
    assert [
        ctx.node_id for ctx in contexts if ctx.phase == "node_output"
    ] == expected_outputs
    assert [e.type for e in events].count("node_output") == len(expected_outputs)


async def test_loop_occurrences_and_skipped_routes() -> None:
    def inc(value: int) -> int:
        return value + 1

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output == 3

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec(
            type=ctx.phase, data={"scope": ctx.scope, "output": ctx.value}
        )

    events: list[UserEvent] = []
    mappers = UserEvents(error=error_message, node_output=message)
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
    result = await Invocation(
        graph, input=0, **handlers(RecordEvents(events.append))
    ).run()
    assert result.outputs == {"exit": 3}
    assert [(e.type, e.data["output"]) for e in events] == [
        ("node_output", value) for value in [1, 2, 3, 3]
    ]
    assert [
        [(frame.loop_region_id, frame.iteration) for frame in e.data["scope"]]
        for e in events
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
            user_events=UserEvents(
                call_output=scalar, node_output=scalar, error=error_message
            ),
        ),
        **handlers(RecordEvents(events.append)),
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

    class Sink(RecordEvents):
        def record_user(self, event: UserEvent) -> None:
            raise error

    def bad_clock() -> int:
        raise error

    if source == "recorder":
        monkeypatch.setattr(_user_event_recording, "time_ns", bad_clock)
    invocation = Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events=UserEvents(chunk=mapper)),
        **handlers(Sink()),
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

    from dataclasses import dataclass

    @dataclass
    class Payload:
        items: list[int]

    def produce() -> Payload:
        value = Payload(items=[1, 2, 3])
        raw.append(weakref.ref(value))
        return value

    def consume(value: Payload) -> int:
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
                "make",
                Operator("make", produce),
                user_events=UserEvents(call_output=mapper),
            ),
            Node("consume", Operator("consume", consume)),
            Node("exit", Operator("hold", hold)),
        ),
        (Edge("consume", "make", "consume"), Edge("hold", "consume", "exit")),
    )
    invocation = Invocation(graph, **handlers(RecordEvents(events.append)))
    drive = asyncio.create_task(invocation.run())
    await consuming.wait()
    try:
        assert raw[0]() is None and snapshots[0]() is None
    finally:
        release.set()
        result = await drive
    assert result.outputs == {"exit": 3} and [e.data for e in events] == [3]


async def test_slow_chunk_delivery_consumes_existing_timeout_budget() -> None:
    def chunks(value: int) -> Iterator[int]:
        yield value

    class Slow(RecordEvents):
        def record_user(self, event: UserEvent) -> None:
            time.sleep(0.03)

    result = await Invocation(
        workflow(
            chunks,
            stream=Stream(Sum()),
            timeout=TimeoutPolicy(0.02),
            user_events=UserEvents(chunk=scalar),
        ),
        input=1,
        **handlers(Slow()),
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
        workflow(chunks, stream=Stream(Sum()), user_events=UserEvents(chunk=forbidden)),
        input=1,
    ).run()
    unmapped = await Invocation(
        workflow(
            chunks, stream=Stream(Sum()), user_events=UserEvents(suspended=forbidden)
        ),
        input=1,
        **handlers(RecordEvents()),
    ).run()
    empty = await Invocation(
        workflow(chunks, stream=Stream(Sum()), user_events=UserEvents()),
        input=1,
        **handlers(RecordEvents()),
    ).run()
    assert disabled.outputs == unmapped.outputs == empty.outputs == {"exit": 1}


async def test_response_to_streaming_continuation_keeps_retry_identity() -> None:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    async def stream(value: int, response: int) -> AsyncIterator[int]:
        yield value + response
        if not response:
            raise ValueError("retry from entry")

    events: list[UserEvent] = []
    contexts: list[UserEventContext] = []
    mapper = capture_contexts(contexts)
    invocation = Invocation(
        Workflow(
            "streaming-continuation",
            (
                Node(
                    "exit",
                    Operator("ask", ask, continuations={"stream": stream}),
                    stream=Stream(Sum()),
                    retry=RetryPolicy(2),
                    user_events=UserEvents(
                        suspended=mapper,
                        responded=mapper,
                        chunk=mapper,
                        call_output=mapper,
                        error=error_message,
                    ),
                ),
            ),
            (),
        ),
        input=4,
        **handlers(RecordEvents(events.append)),
    )
    first = await invocation.run()
    [one] = first.state.suspensions
    second = await invocation.resume({one: 0})
    [two] = second.state.suspensions
    result = await invocation.resume({two: 3})
    assert result.outputs == {"exit": 7}
    assert [
        (ctx.phase, ctx.attempt, ctx.segment_index, ctx.handler) for ctx in contexts
    ] == [
        ("suspended", 1, 1, "entry"),
        ("responded", 1, 1, "entry"),
        ("chunk", 1, 2, "continuation"),
        ("suspended", 2, 1, "entry"),
        ("responded", 2, 1, "entry"),
        ("chunk", 2, 2, "continuation"),
        ("call_output", 2, 2, "continuation"),
    ]
    assert [(e.type, e.data) for e in events] == [
        (ctx.phase, ctx.value) for ctx in contexts
    ]
