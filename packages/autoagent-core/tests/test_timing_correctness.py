"""Deadline behavior when the loop clock and actual elapsed time differ."""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from typing import cast

import pytest

from autoagent.core import (
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    Workflow,
)
from autoagent.core.executor import unit
from autoagent.core.runtime import runtime

SECOND = 1_000_000_000


def single(operator: Operator, **options) -> Workflow:
    return Workflow("timing", (Node("exit", operator, **options),), ())


@pytest.mark.parametrize("suspend", [False, True])
async def test_sync_late_result_with_unchanged_loop_clock(monkeypatch, suspend):
    now = 5 * SECOND
    loop = asyncio.get_running_loop()
    loop_time = loop.time()
    monkeypatch.setattr(loop, "time", lambda: loop_time)
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    committed = []

    def work(value: int) -> int | Suspension:
        nonlocal now
        now += 11 * SECOND
        if suspend:
            return RuntimeAPI.current().suspend(request="late", output=value)
        return value

    def finish(value: int, response: int) -> int:
        return value + response

    def binding(ctx: OutputBindingContext) -> None:
        committed.append(ctx.output)

    result = await Invocation(
        single(
            Operator("work", work, continuations={"finish": finish}),
            timeout=TimeoutPolicy(10),
            output_binding=binding,
        ),
        input=7,
    ).run()
    assert result.state.status == "failed"
    assert [(err.phase, err.type) for err in result.errors] == [
        ("timeout", "UnitTimeoutError")
    ]
    assert result.outputs == {} and result.state.suspensions == {} and committed == []


def wake_first_timer_early(monkeypatch, *, after=None) -> list[asyncio.Handle]:
    loop = asyncio.get_running_loop()
    call_at = loop.call_at
    early = []

    def call(when, callback, *args, **kwargs):
        if not early and when - loop.time() > 5:

            def wake():
                callback(*args)
                if after is not None:
                    after()

            early.append(loop.call_soon(wake, context=kwargs.get("context")))
            return early[0]
        return call_at(when, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_at", call)
    return early


async def test_early_wakeup_does_not_cancel_timely_operator(monkeypatch):
    now = time.perf_counter_ns()
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    release = asyncio.Event()
    early = wake_first_timer_early(monkeypatch, after=release.set)
    calls = []

    async def work(value: int) -> int:
        calls.append("entered")
        try:
            await release.wait()
        except asyncio.CancelledError:
            calls.append("cancelled")
            raise
        calls.append("returned")
        return value

    async with asyncio.timeout(2):
        result = await Invocation(
            single(Operator("work", work), timeout=TimeoutPolicy(10)), input=7
        ).run()
    assert early and calls == ["entered", "returned"]
    assert result.outputs == {"exit": 7} and not result.errors


class Last:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


async def test_confirmed_timeout_with_coarse_loop_clock_stops_stream_finish(
    monkeypatch,
):
    now = time.perf_counter_ns()
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    early = wake_first_timer_early(monkeypatch)
    calls = []

    async def chunks(value: int) -> AsyncIterator[int]:
        nonlocal now
        try:
            now += 11 * SECOND
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            calls.append("cancelled")
        finally:
            calls.append("closed")
        if value < 0:
            yield value

    class Track(Last):
        def finish(self, ctx: StreamContext, state: int) -> int:
            calls.append("finish")
            return state

    async with asyncio.timeout(2):
        result = await Invocation(
            single(
                Operator("chunks", chunks),
                timeout=TimeoutPolicy(10),
                stream=Stream(Track()),
            ),
            input=0,
        ).run()
    assert early and calls == ["cancelled", "closed"]
    assert [(err.phase, err.type) for err in result.errors] == [
        ("timeout", "UnitTimeoutError")
    ]


@pytest.mark.parametrize("expired_in", ["initial", "add"])
async def test_reducer_expiry_stops_next_pull_and_closes_source(
    monkeypatch, expired_in
):
    now = time.perf_counter_ns()
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    calls = []

    def chunks(value: int) -> Iterator[int]:
        try:
            calls.append("first")
            yield value
            calls.append("second")
            yield value
        finally:
            calls.append("closed")

    class Track(Last):
        def initial(self, ctx: StreamContext) -> int:
            nonlocal now
            calls.append("initial")
            if expired_in == "initial":
                now += 11 * SECOND
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            nonlocal now
            calls.append("add")
            now += 11 * SECOND
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            calls.append("finish")
            return state

    result = await Invocation(
        single(
            Operator("chunks", chunks),
            timeout=TimeoutPolicy(10),
            stream=Stream(Track()),
        ),
        input=7,
    ).run()
    # Closing an unstarted generator does not execute its body or finally block.
    assert calls == (
        ["initial"]
        if expired_in == "initial"
        else ["initial", "first", "add", "closed"]
    )
    assert [err.phase for err in result.errors] == ["timeout"]


async def test_retry_does_not_admit_work_when_only_loop_clock_is_due(monkeypatch):
    loop = asyncio.get_running_loop()
    clock, call_at = loop.time, loop.call_at
    now = time.perf_counter_ns()
    start = now
    offset = 0.0
    calls = []
    wakes = 0

    def call(when, callback, *args, **kwargs):
        if 0.04 < when - loop.time() < 0.3 and wakes < 2:

            def wake():
                nonlocal now, offset, wakes
                wakes += 1
                offset += 0.2
                now += 10_000_000 if wakes == 1 else 100_000_000
                callback(*args)

            return loop.call_soon(wake, context=kwargs.get("context"))
        return call_at(when, callback, *args, **kwargs)

    def work(value: int) -> int:
        calls.append(now - start)
        if len(calls) == 1:
            raise ValueError("retry")
        return value

    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    monkeypatch.setattr(loop, "call_at", call)
    monkeypatch.setattr(runtime, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    async with asyncio.timeout(2):
        result = await Invocation(
            single(Operator("work", work), retry=RetryPolicy(2, backoff_seconds=0.1)),
            input=7,
        ).run()
    assert result.outputs == {"exit": 7} and not result.errors
    assert calls == [0, 110_000_000]


async def test_expiry_in_chunk_mapper_skips_reducer_add(monkeypatch):
    from autoagent.core import UserEventContext, UserEvents, UserEventSpec

    loop = asyncio.get_running_loop()
    clock, start = loop.time, time.perf_counter_ns()
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * SECOND)
    calls = []

    def chunks(value: int) -> Iterator[int]:
        try:
            yield value
            calls.append("overread")
        finally:
            calls.append("closed")

    def map_chunk(ctx: UserEventContext) -> UserEventSpec:
        nonlocal offset
        calls.append("mapped")
        offset += 11
        return UserEventSpec("chunk", None)

    class Track(Last):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            calls.append("add")
            return chunk

    result = await Invocation(
        single(
            Operator("chunks", chunks),
            timeout=TimeoutPolicy(10),
            stream=Stream(Track()),
            user_events=UserEvents(chunk=map_chunk),
        ),
        input=7,
        user_event_handler=lambda event: calls.append(event.type),
    ).run()
    assert calls == ["mapped", "chunk", "closed"]
    assert [err.phase for err in result.errors] == ["timeout"]


async def test_checkpoint_capture_uses_one_anchor_for_wall_and_elapsed(monkeypatch):
    from autoagent.core import _event_recording
    from autoagent.core.runtime import checkpoint, state

    now = time.perf_counter_ns()
    wall_origin = 100 * SECOND
    for module in (_event_recording, runtime, checkpoint, state):
        monkeypatch.setattr(module, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(checkpoint, "time_ns", lambda: wall_origin + now)
    capture_node = checkpoint._capture_node

    def capture_after_work(*args):
        nonlocal now
        now += 3 * SECOND
        return capture_node(*args)

    def park(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        return value + response

    graph = single(Operator("work", park, continuations={"finish": finish}))
    invocation = Invocation(graph, input=7, runtime_event_handler=lambda event: None)
    assert (await invocation.run()).state.status == "suspended"
    now += 2 * SECOND
    monkeypatch.setattr(checkpoint, "_capture_node", capture_after_work)
    saved = invocation.checkpoint()
    events = []
    restored = Invocation.from_checkpoint(
        graph, saved, runtime_event_handler=events.append
    )
    [sid] = restored.result.state.suspensions
    assert (await restored.resume({sid: 1})).outputs == {"exit": 8}
    assert events[-1].timing.elapsed_ns == 5 * SECOND


async def test_checkpoint_keeps_expired_retry_order_and_queue_age(monkeypatch):
    from autoagent.core import Map, _event_recording
    from autoagent.core.runtime import checkpoint, state

    now = time.perf_counter_ns()
    wall = 100 * SECOND
    for module in (_event_recording, checkpoint, runtime, state):
        monkeypatch.setattr(module, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(checkpoint, "time_ns", lambda: wall)
    calls = []
    pauses = []

    def work(value: int) -> int:
        nonlocal now
        first_attempt = value not in calls
        calls.append(value)
        if first_attempt:
            now += SECOND
            raise ValueError("retry")
        return value

    def pause_after_failures(event) -> None:
        if event.event_type == "OperatorCallFailed" and len(calls) == 2:
            pauses.append(
                asyncio.eager_task_factory(
                    asyncio.get_running_loop(), invocation.pause()
                )
            )

    graph = single(Operator("work", work), map=Map(1), retry=RetryPolicy(2, 10))
    invocation = Invocation(
        graph, input=[2, 1], runtime_event_handler=pause_after_failures
    )
    async with asyncio.timeout(2):
        assert (await invocation.run()).state.status == "paused"
        assert (await pauses[0]).state.status == "paused"
    saved = invocation.checkpoint()
    assert [item[0] for item in saved["retries"]] == [9 * SECOND, 10 * SECOND]
    invocation.unload()

    wall += 12 * SECOND
    now += 200 * SECOND
    events = []
    restored = Invocation.from_checkpoint(
        graph, saved, runtime_event_handler=events.append
    )
    async with asyncio.timeout(2):
        result = await restored.run()
    assert result.outputs == {"exit": [2, 1]} and not result.errors
    assert calls == [2, 1, 2, 1]
    assert [
        (event.payload["attempt"], event.timing.queue_ns)
        for event in events
        if event.event_type == "OperatorCallStarted"
    ] == [(2, 3 * SECOND), (2, 2 * SECOND)]


async def test_native_cancellation_is_preserved_when_attempt_time_has_elapsed(
    monkeypatch,
):
    now = time.perf_counter_ns()
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    entered, closed = asyncio.Event(), asyncio.Event()

    async def chunks(value: int) -> AsyncIterator[int]:
        try:
            yield value
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    invocation = Invocation(
        single(
            Operator("chunks", chunks), timeout=TimeoutPolicy(10), stream=Stream(Last())
        ),
        input=7,
    )
    async with asyncio.timeout(2):
        driving = asyncio.create_task(invocation.run())
        await entered.wait()
        now += 11 * SECOND
        driving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await driving
    assert closed.is_set()
    assert (
        invocation.result.state.status == "cancelled" and not invocation.result.errors
    )


@pytest.mark.parametrize("expires_in", ["pull", "add", "finish", "close"])
async def test_async_stream_cleanup_respects_when_timeout_is_confirmed(
    monkeypatch, expires_in
):
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    now = time.perf_counter_ns()
    close_started, release_close = asyncio.Event(), asyncio.Event()
    calls = []
    timers = []

    def schedule(delay, callback, *args, **kwargs):
        if delay == 0.01:
            handle = loop.call_soon(callback, *args, **kwargs)
            timers.append(handle)
            return handle
        return call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", schedule)
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)

    class Source:
        def __init__(self, value: int):
            self.value = value
            self.sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal now
            if self.sent:
                calls.append("exhausted")
                raise StopAsyncIteration
            calls.append("pull")
            self.sent = True
            if expires_in == "pull":
                now += 20_000_000
                # Let the due wakeup queue cancellation before the pull returns.
                await asyncio.sleep(0)
            return self.value

        async def aclose(self):
            nonlocal now
            calls.append("close started")
            if expires_in == "close":
                now += 20_000_000
            close_started.set()
            await release_close.wait()
            calls.append("close completed")

    def chunks(value: int) -> AsyncIterator[int]:
        return Source(value)

    class Reducer(Last):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            nonlocal now
            calls.append("add")
            if expires_in == "add":
                now += 20_000_000
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            nonlocal now
            calls.append("finish")
            if expires_in == "finish":
                now += 20_000_000
            return state

    def bind(ctx: OutputBindingContext) -> None:
        calls.append("bound")

    invocation = Invocation(
        single(
            Operator("chunks", chunks),
            stream=Stream(Reducer()),
            timeout=TimeoutPolicy(0.01),
            output_binding=bind,
        ),
        input=7,
    )
    async with asyncio.timeout(2):
        driving = asyncio.create_task(invocation.run())
        await close_started.wait()
        # Let both the due wakeup and its scheduled cancellation run while
        # aclose is waiting. Only then let the cleanup complete.
        await asyncio.sleep(0)
        release_close.set()
        result = await driving

    assert len(timers) == 1
    assert result.state.status == "failed" and result.outputs == {}
    assert [(err.phase, err.type) for err in result.errors] == [
        ("timeout", "UnitTimeoutError")
    ]
    expected = ["pull"]
    if expires_in != "pull":
        expected.append("add")
    if expires_in in ("finish", "close"):
        expected.extend(("exhausted", "finish"))
    expected.append("close started")
    if expires_in != "close":
        expected.append("close completed")
    assert calls == expected


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("init-business", ("timeout", "UnitTimeoutError")),
        ("init-protocol", ("operator_contract", "ContractError")),
        ("undeclared", ("operator_contract", "ContractError")),
        ("external-cancel", None),
    ],
    ids=["init-business", "init-protocol", "undeclared", "external-cancel"],
)
async def test_async_cleanup_before_reducer_respects_expired_timeout(
    monkeypatch, scenario, expected_error
):
    now = time.perf_counter_ns()
    monkeypatch.setattr(unit, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    early = wake_first_timer_early(monkeypatch)
    close_started, release_close = asyncio.Event(), asyncio.Event()
    calls = []

    async def close():
        calls.append("close started")
        close_started.set()
        await release_close.wait()
        calls.append("close completed")

    class Source:
        def __aiter__(self):
            nonlocal now
            calls.append("init")
            now += 20 * SECOND
            if scenario == "init-protocol":
                return object()
            raise ValueError("iterator initialization failed")

        async def __anext__(self):
            pytest.fail("An invalid iterator must not be consumed.")

        async def aclose(self):
            await close()

    def open_stream() -> AsyncIterator[int]:
        return Source()

    async def undeclared() -> int:
        nonlocal now

        async def chunks():
            try:
                yield 7
            finally:
                await close()

        source = chunks()
        await anext(source)
        calls.append("undeclared")
        now += 20 * SECOND
        return cast(int, source)

    class Reducer(Last):
        def initial(self, ctx: StreamContext) -> int:
            pytest.fail("Initialization must fail before the Reducer runs.")

    if scenario == "undeclared":
        graph = single(Operator("chunks", undeclared), timeout=TimeoutPolicy(10))
    else:
        graph = single(
            Operator("chunks", open_stream),
            stream=Stream(Reducer()),
            timeout=TimeoutPolicy(10),
        )
    invocation = Invocation(graph)
    async with asyncio.timeout(2):
        driving = asyncio.create_task(invocation.run())
        await close_started.wait()
        if scenario == "external-cancel":
            driving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await driving
            assert invocation.result.state.status == "cancelled"
            assert not invocation.result.errors
        else:
            await asyncio.sleep(0)
            release_close.set()
            result = await driving
            assert result.state.status == "failed" and result.outputs == {}
            assert [(err.phase, err.type) for err in result.errors] == [expected_error]

    assert early
    expected = ["undeclared" if scenario == "undeclared" else "init", "close started"]
    if scenario != "external-cancel":
        expected.append("close completed")
    assert calls == expected
