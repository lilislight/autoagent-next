"""Regressions for reentrant control and operator cancellation."""

import asyncio

import pytest

from autoagent.core import (
    CheckpointError,
    ContextPatch,
    Edge,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    RetryPolicy,
    RuntimeAPI,
    UserEvents,
    Workflow,
)

from .event_helpers import handlers


class RuntimeSink:
    collect_runtime = True
    runtime_level = "standard"
    collect_user = False

    def __init__(self, responded=None):
        self.events = []
        self.responded = responded

    def record_runtime(self, event):
        self.events.append(event)
        if event.event_type == "SuspensionResponded" and self.responded is not None:
            self.responded()

    def record_user(self, event):
        self.events.append(event)


def _workflow(handler, continuation=None, **options):
    continuations = {} if continuation is None else {"finish": continuation}
    return Workflow(
        "runtime-control",
        (
            Node(
                "work",
                Operator("operator", handler, continuations=continuations),
                **options,
            ),
        ),
        (),
    )


def _park(value):
    return RuntimeAPI.current().suspend(request=value, output=value)


@pytest.mark.parametrize("start_paused", [False, True])
@pytest.mark.parametrize("control", ["pause", "run", "cancel"])
@pytest.mark.parametrize("source", ["sink", "mapper"])
async def test_resume_owns_drive_before_response_notification(
    control, start_paused, source
):
    tasks = []
    statuses = []
    executed = []

    def finish(value, response):
        executed.append(response)
        return value + response

    def on_response(_=None):
        statuses.append(invocation.result.state.status)
        tasks.append(asyncio.create_task(getattr(invocation, control)()))

    sink = RuntimeSink(on_response if source == "sink" else None)
    sink.collect_user = source == "mapper"
    options = (
        {"user_events": UserEvents(responded=on_response)} if source == "mapper" else {}
    )
    invocation = Invocation(
        _workflow(_park, finish, **options), input=7, **handlers(sink)
    )
    async with asyncio.timeout(2):
        boundary = await invocation.run()
        if start_paused:
            assert (await invocation.pause()).state.status == "paused"
        [sid] = boundary.state.suspensions
        offset = len(sink.events)
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            boundary = await invocation.resume({sid: 1})
            [task] = tasks
            nested = (await asyncio.gather(task, return_exceptions=True))[0]
        finally:
            loop.set_task_factory(previous)

        assert statuses == ["running"]
        events = [event.event_type for event in sink.events[offset:]]
        assert (
            events.count("SuspensionResponded")
            == events.count("InvocationResumed")
            == 1
        )
        assert not boundary.state.suspensions
        if control == "run":
            assert isinstance(nested, InvocationControlError)
            assert boundary.outputs == {"work": 8}
            assert executed == [1]
        elif control == "pause":
            assert nested is boundary
            assert boundary.state.status == "paused"
            assert not executed
            assert (await invocation.run()).outputs == {"work": 8}
            assert executed == [1]
        else:
            assert nested is boundary
            assert boundary.state.status == "cancelled"
            assert not executed


@pytest.mark.parametrize("start_paused", [False, True])
async def test_invalid_resume_does_not_reserve_drive_or_consume_responses(start_paused):
    sink = RuntimeSink()

    def finish(value, response):
        return value + response

    invocation = Invocation(_workflow(_park, finish), input=7, **handlers(sink))
    original = await invocation.run()
    if start_paused:
        original = await invocation.pause()
    [sid] = original.state.suspensions
    cursor = len(sink.events)
    with pytest.raises(InvocationControlError):
        await invocation.resume({sid: 10, "unknown": None})
    assert len(sink.events) == cursor
    assert invocation.result.state.status == original.state.status
    assert list(invocation.result.state.suspensions) == [sid]
    invocation.respond({sid: 2})
    assert (await invocation.run()).outputs == {"work": 9}


@pytest.mark.parametrize("paused", [False, True])
def test_response_outside_running_or_owning_loop_is_a_control_error(paused):
    async def prepare():
        invocation = Invocation(
            _workflow(_park, lambda output, response: response), input=0
        )
        result = await invocation.run()
        if paused:
            result = await invocation.pause()
        return invocation, next(iter(result.state.suspensions))

    invocation, sid = asyncio.run(prepare())
    with pytest.raises(InvocationControlError):
        invocation.respond({sid: 1})

    async def wrong_loop():
        with pytest.raises(InvocationControlError):
            invocation.respond({sid: 1})

    asyncio.run(wrong_loop())
    assert invocation.result.state.status == ("paused" if paused else "suspended")
    assert list(invocation.result.state.suspensions) == [sid]


@pytest.mark.parametrize("clear_count", [False, True])
@pytest.mark.parametrize("retry", [False, True])
async def test_caught_operator_self_cancellation_preserves_business_failure(
    clear_count, retry
):
    attempts = []

    async def operator(value):
        if attempts:
            return value
        current = asyncio.current_task()
        current.cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            if clear_count:
                current.uncancel()
            attempts.append(current.cancelling())
            raise ValueError("business after self-cancel") from None

    sink = RuntimeSink()
    options = {"retry": RetryPolicy(2, retry_on=(ValueError,))} if retry else {}
    invocation = Invocation(_workflow(operator, **options), input=3, **handlers(sink))
    result = await asyncio.wait_for(invocation.run(), 2)
    assert attempts == [0 if clear_count else 1]
    kinds = [event.event_type for event in sink.events]
    assert kinds.count("OperatorCallFailed") == 1
    assert "OperatorCallCancelled" not in kinds and "SchedulerFailed" not in kinds
    if retry:
        assert not result.errors and result.outputs == {"work": 3}
        assert kinds.count("OperatorCallStarted") == 2
    else:
        [error] = result.errors
        assert (error.type, error.phase, error.message) == (
            "ValueError",
            "operator",
            "business after self-cancel",
        )


@pytest.mark.parametrize(
    "trigger", ["node_started", "input_mapping", "binding", "condition"]
)
async def test_eager_cancel_stops_admission_and_uncommitted_publication(trigger):
    ran = []
    controls = []
    events = []

    def cancel_now():
        controls.append(asyncio.create_task(invocation.cancel()))

    def on_runtime(event):
        events.append(event)
        if (
            trigger == "node_started"
            and event.event_type == "NodeStarted"
            and event.payload["node_id"] == "a"
        ):
            cancel_now()

    def map_a(ctx):
        ran.append("map_a")
        if trigger == "input_mapping":
            cancel_now()
        return [1]

    def bind_a(ctx):
        ran.append("bind_a")
        if trigger == "binding":
            cancel_now()
        return ContextPatch(set={"a_committed": True})

    def cond_after_a(ctx):
        ran.append("cond_after_a")
        if trigger == "condition":
            cancel_now()
        return True

    def bind_b(ctx):
        ran.append("bind_b")
        return ContextPatch(set={"b_committed": True})

    def empty_list():
        return []

    workflow = Workflow(
        "eager-cancel-admission",
        (
            Node("start", Operator("start", empty_list)),
            Node(
                "a",
                Operator("a", lambda x: x),
                input_mapping=map_a,
                output_binding=bind_a,
            ),
            Node("after_a", Operator("after_a", lambda x: ran.append("after_a") or x)),
            Node(
                "b",
                Operator("b", lambda x: x),
                map=Map(1, aggregate=lambda ctx: "b_exit"),
                output_binding=bind_b,
            ),
        ),
        (
            Edge("to_a", "start", "a"),
            Edge("to_b", "start", "b"),
            Edge("to_after_a", "a", "after_a", cond_after_a),
        ),
    )
    invocation = Invocation(
        workflow, runtime_event_handler=on_runtime, runtime_event_level="standard"
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        result = await asyncio.wait_for(invocation.run(), 2)
        [cancelled] = await asyncio.gather(*controls)
    finally:
        loop.set_task_factory(previous)

    assert cancelled is result
    assert result.state.status == "cancelled"
    assert not result.errors
    assert "after_a" not in ran and "after_a" not in result.outputs
    if trigger in ("node_started", "input_mapping"):
        assert "bind_b" not in ran and "b" not in result.outputs
        assert result.context == {}
    elif trigger == "binding":
        # Empty-Map sibling 'b' already completed before 'a' settled; keep 'b', drop 'a' patch.
        assert result.outputs == {"b": "b_exit"}
        assert result.context == {"b_committed": True}
    else:
        assert result.outputs == {"b": "b_exit"}
        assert result.context == {"b_committed": True, "a_committed": True}
    started_nodes = {
        e.payload["node_id"] for e in events if e.event_type == "NodeStarted"
    }
    settled_nodes = {
        e.payload["node_id"]
        for e in events
        if e.event_type in ("NodeCompleted", "NodeCancelled", "NodeFailed")
    }
    assert started_nodes == settled_nodes


@pytest.mark.parametrize("trigger", ["node_started", "input_mapping", "input_mapped"])
async def test_eager_pause_during_node_startup_parks_before_segment_and_roundtrips_checkpoint(
    trigger,
):
    calls = []
    pauses = []
    events = []

    def pause_now():
        pauses.append(asyncio.create_task(invocation.pause()))

    def on_runtime(event):
        events.append(event)
        if (
            trigger == "node_started"
            and event.event_type == "NodeStarted"
            and event.payload["node_id"] == "a"
        ) or (
            trigger == "input_mapped"
            and event.event_type == "InputMapped"
            and event.payload["node_id"] == "a"
        ):
            pause_now()

    def map_a(ctx):
        calls.append(("map_a", ctx.incoming["to_a"]))
        if trigger == "input_mapping":
            pause_now()
        return ctx.incoming["to_a"] + 1

    def op_a(value):
        calls.append(("op_a", value))
        return value * 2

    def op_b(value):
        calls.append(("op_b", value))
        return value + 10

    workflow = Workflow(
        "eager-pause-startup",
        (
            Node("start", Operator("start", lambda x: x)),
            Node("a", Operator("a", op_a), input_mapping=map_a),
            Node("b", Operator("b", op_b)),
        ),
        (Edge("to_a", "start", "a"), Edge("to_b", "start", "b")),
    )
    invocation = Invocation(
        workflow,
        input=5,
        runtime_event_handler=on_runtime,
        runtime_event_level="standard",
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        paused = await asyncio.wait_for(invocation.run(), 2)
        [pause_result] = await asyncio.gather(*pauses)
    finally:
        loop.set_task_factory(previous)

    assert pause_result is paused
    assert paused.state.status == "paused"
    assert calls == [("map_a", 5)]
    saved = invocation.checkpoint()
    assert saved["executions"][("a", ())]["next_index"] == 0
    assert saved["ready"] == (("b", ()),)
    damaged = {
        **saved,
        "executions": {
            ("a", ()): {
                k: v for k, v in saved["executions"][("a", ())].items() if k != "input"
            }
        },
    }
    invocation.unload()
    with pytest.raises(CheckpointError, match="missing Node input"):
        Invocation.from_checkpoint(workflow, damaged)

    resumed_events = []
    restored = Invocation.from_checkpoint(
        workflow,
        saved,
        runtime_event_handler=resumed_events.append,
        runtime_event_level="standard",
    )
    final = await asyncio.wait_for(restored.run(), 2)
    assert final.state.status == "completed"
    assert final.outputs == {"a": 12, "b": 15}
    assert calls == [("map_a", 5), ("op_b", 5), ("op_a", 6)] or calls == [
        ("map_a", 5),
        ("op_a", 6),
        ("op_b", 5),
    ]
    [call_a] = [
        e
        for e in resumed_events
        if e.event_type == "OperatorCallStarted" and e.payload["node_id"] == "a"
    ]
    assert call_a.timing is not None and call_a.timing.queue_ns is not None
    assert call_a.timing.queue_ns >= 0
