"""Regressions for reentrant control and operator cancellation."""

import asyncio

import pytest

from autoagent.core import (
    Invocation,
    InvocationControlError,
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
