"""Public invocation controls, observations, and cleanup races."""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ContextPatch,
    Edge,
    Invocation,
    InvocationControlError,
    InvocationResult,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Suspension,
    Workflow,
    WorkflowCompiler,
)
from autoagent.core.runtime import runtime as core_runtime


def identity(value: int) -> int:
    return value


def single(handler: Callable[..., Any], **options: Any) -> Workflow:
    return Workflow("single", (Node("exit", Operator("work", handler), **options),), ())


async def reject_controls(invocation: Invocation, *operations: str) -> None:
    status = invocation.result.state.status
    for name in operations:
        args = ({},) if name in ("resume", "respond") else ()
        with pytest.raises(InvocationControlError, match=f"Cannot {name}"):
            if name == "respond":
                invocation.respond(*args)
            else:
                await getattr(invocation, name)(*args)
        assert invocation.result.state.status == status


async def accept(
    operation: Coroutine[Any, Any, InvocationResult],
    invocation: Invocation,
    status: str,
) -> asyncio.Task[InvocationResult]:
    caller = asyncio.create_task(operation)
    await asyncio.sleep(0)
    assert invocation.result.state.status == status
    assert not caller.done()
    return caller


async def test_created_observation_and_cancel_are_independent_of_execution() -> None:
    def never_run() -> None:
        pytest.fail("Creating or cancelling an invocation cannot dispatch an operator.")

    invocation = Invocation(
        single(never_run), invocation_id="stable", context={"initial": None}
    )
    observation = invocation.result
    assert observation.invocation_id == invocation.id == "stable"
    assert observation.state.status == "created"
    assert observation.outputs == observation.state.suspensions == {}
    assert observation.errors == ()
    await reject_controls(invocation, "pause", "resume", "respond")

    cancelled = await invocation.cancel()
    assert cancelled is invocation.result
    assert cancelled.context == observation.context == {"initial": None}
    assert cancelled.state.status == observation.state.status == "cancelled"
    assert cancelled.outputs == {} and cancelled.errors == ()
    await reject_controls(invocation, "run", "pause", "cancel", "resume", "respond")


async def test_cancelling_a_drive_before_admission_leaves_it_created() -> None:
    invocation = Invocation(single(identity), input=7)
    drive = asyncio.create_task(invocation.run())
    drive.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drive
    assert invocation.result.state.status == "created"
    assert (await invocation.run()).outputs == {"exit": 7}


async def test_invocation_transfers_input_ownership_without_copy() -> None:
    def passthrough(value: list[int]) -> list[int]:
        return value

    supplied = [1]
    invocation = Invocation(single(passthrough), input=supplied)
    result = await invocation.run()
    assert result.outputs["exit"] is supplied
    assert result.outputs == {"exit": [1]}


@pytest.mark.parametrize("wait_at_boundary", [False, True], ids=["complete", "pause"])
async def test_pause_returns_the_actual_committed_boundary(
    wait_at_boundary: bool,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def hold(value: int) -> int:
        started.set()
        await release.wait()
        return value

    def after(value: int) -> int:
        seen.append(value)
        return value + 1

    nodes = (Node("exit", Operator("hold", hold)),)
    edges = ()
    if wait_at_boundary:
        nodes += (Node("after", Operator("tail", after)),)
        edges = (Edge("next", "exit", "after"),)
    invocation = Invocation(Workflow("pause", nodes, edges), input=4)
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await started.wait()
        await reject_controls(invocation, "run")
        pause = await accept(invocation.pause(), invocation, "pausing")
        await reject_controls(invocation, "run", "pause", "resume")
        release.set()
        result, paused = await asyncio.gather(drive, pause)
    assert paused is result
    assert seen == []
    if wait_at_boundary:
        assert result.state.status == "paused" and result.outputs == {}
        await reject_controls(invocation, "pause")
        assert (await invocation.run()).outputs == {"after": 5}
        assert result.state.status == "paused" and result.outputs == {}
        assert seen == [4]
    else:
        assert result.state.status == "completed" and result.outputs == {"exit": 4}


def test_first_drive_owns_future_controls_and_independent_invocations() -> None:
    def suspend(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        return value + response

    workflow = Workflow(
        "owner",
        (Node("exit", Operator("work", suspend, continuations={"done": finish})),),
        (),
    )
    ir = WorkflowCompiler().compile(workflow)
    invocation = Invocation(ir, input=7)

    async def other_loop(suspension_id: str) -> None:
        for operation in (
            invocation.pause(),
            invocation.cancel(),
            invocation.resume({suspension_id: 2}),
        ):
            with pytest.raises(InvocationControlError, match="owning event loop"):
                await operation
        with pytest.raises(InvocationControlError, match="owning event loop"):
            invocation.respond({suspension_id: 2})
        with pytest.raises(InvocationControlError, match="owning event loop"):
            await anext(invocation.watch())
        independent = Invocation(ir, input=1)
        pending = await independent.run()
        assert (
            await independent.resume({next(iter(pending.state.suspensions)): 9})
        ).outputs == {"exit": 10}

    async def owner() -> None:
        result = await invocation.run()
        key = next(iter(result.state.suspensions))
        await asyncio.to_thread(asyncio.run, other_loop(key))
        assert (await invocation.pause()).state.status == "paused"
        await asyncio.to_thread(run_elsewhere)
        assert (await invocation.resume({key: 2})).outputs == {"exit": 9}

    def run_elsewhere() -> None:
        async def attempt() -> None:
            with pytest.raises(InvocationControlError, match="owning event loop"):
                await invocation.run()

        asyncio.run(attempt())

    asyncio.run(owner())


@pytest.mark.parametrize("native", [False, True], ids=["explicit", "native"])
async def test_cancel_overrides_accepted_pause_and_awaits_cleanup(native: bool) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))

    async def work(value: int) -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            return value

    inv = Invocation(single(work), input=7, context={"keep": 1})
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        pause = await accept(inv.pause(), inv, "pausing")
        if native:
            drive.cancel()
            cancel = None
        else:
            cancel = await accept(inv.cancel(), inv, "cancelling")
        await cleaning.wait()
        assert not drive.done() and not pause.done()
        await reject_controls(inv, "run", "pause", "cancel", "resume", "respond")
        release.set()
        boundary = await pause
        if native:
            with pytest.raises(asyncio.CancelledError):
                await drive
        else:
            assert await drive is await cancel is boundary
    assert boundary is inv.result
    assert boundary.state.status == "cancelled"
    assert boundary.context == {"keep": 1}
    assert boundary.errors == () and boundary.outputs == {}


async def test_cancelled_control_waiter_does_not_withdraw_accepted_control() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(value: int) -> int:
        entered.set()
        await release.wait()
        return value

    inv = Invocation(
        Workflow(
            "detached-waiter",
            (
                Node("start", Operator("hold", hold)),
                Node("end", Operator("id", identity)),
            ),
            (Edge("next", "start", "end"),),
        ),
        input=5,
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        pause = await accept(inv.pause(), inv, "pausing")
        pause.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pause
        assert inv.result.state.status == "pausing"
        release.set()
        assert (await drive).state.status == "paused"
    assert (await inv.run()).outputs == {"end": 5}


@pytest.mark.parametrize("native", [False, True], ids=["explicit", "native"])
async def test_defect_reaches_controls_and_preserves_committed_outputs(
    native: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    published, entered, cleaning, release = (asyncio.Event() for _ in range(4))

    def publish(ctx: OutputBindingContext) -> ContextPatch:
        published.set()
        return ContextPatch(set={"committed": ctx.output})

    run_segment = core_runtime.execute_segment

    async def defective(node, *args):
        if node.id != "broken":
            return await run_segment(node, *args)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise IndexError("internal segment defect") from None

    monkeypatch.setattr(core_runtime, "execute_segment", defective)
    op = Operator("id", identity)
    invocation = Invocation(
        Workflow(
            "defect",
            (
                Node("start", op),
                Node("exit", op, output_binding=publish),
                Node("broken", op),
            ),
            (Edge("exit", "start", "exit"), Edge("broken", "start", "broken")),
        ),
        input=12,
    )
    watch = invocation.watch()
    assert (await anext(watch)).state.status == "created"
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await entered.wait()
        await published.wait()
        pause = await accept(invocation.pause(), invocation, "pausing")
        waiters = [drive, pause]
        if native:
            drive.cancel()
        else:
            waiters.append(await accept(invocation.cancel(), invocation, "cancelling"))
        await cleaning.wait()
        if native:
            drive.cancel()
            await asyncio.sleep(0)
        release.set()
        settled = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(
        type(error) is IndexError and str(error) == "internal segment defect"
        for error in settled
    )
    result = invocation.result
    assert result.state.status == "failed" and result.outputs == {"exit": 12}
    assert result.context == {"committed": 12}
    assert result.errors == ()
    assert await anext(watch) is result
    with pytest.raises(StopAsyncIteration):
        await anext(watch)


@pytest.mark.parametrize("aggregate", [False, True], ids=["plain", "aggregate"])
@pytest.mark.parametrize("stop", ["explicit", "native", "unit-failure"])
async def test_abandoned_map_unit_cannot_submit_a_late_return(
    stop: str, aggregate: bool
) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))
    returned = []

    async def operate(value: int) -> int:
        if value == 0:
            await entered.wait()
            if stop == "unit-failure":
                raise ValueError("original failure")
            return value
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            returned.append(value)
            return value

    def reduce(ctx: AggregationContext) -> int:
        pytest.fail("An abandoned Map cannot aggregate.")

    inv = Invocation(
        single(operate, map=Map(2, reduce if aggregate else None)), input=[0, 1]
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        cancel = None
        if stop == "explicit":
            cancel = await accept(inv.cancel(), inv, "cancelling")
        elif stop == "native":
            drive.cancel()
        await cleaning.wait()
        assert not drive.done()
        release.set()
        if stop == "native":
            with pytest.raises(asyncio.CancelledError):
                await drive
        else:
            boundary = await drive
            if cancel is not None:
                assert await cancel is boundary
    result = inv.result
    assert returned == [1] and result.outputs == {}
    if stop == "unit-failure":
        assert result.state.status == "failed"
        [error] = result.errors
        assert (error.message, error.unit_index) == ("original failure", 0)
    else:
        assert result.state.status == "cancelled" and result.errors == ()


@pytest.mark.parametrize("stop", ["explicit", "native", "fail-fast"])
@pytest.mark.parametrize("map_mode", [False, True], ids=["single", "map"])
@pytest.mark.parametrize("backoff", [0.0, 10.0], ids=["immediate", "delayed"])
async def test_cancelled_work_never_retries_a_cleanup_error(
    stop: str, map_mode: bool, backoff: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))
    attempts = []
    timer_calls = []
    clock = asyncio.get_running_loop()
    call_at = clock.call_at

    def record(when, callback, *args, **kwargs):
        if when - clock.time() > 5:
            timer_calls.append(when)
        return call_at(when, callback, *args, **kwargs)

    monkeypatch.setattr(clock, "call_at", record)

    async def operate(value: int) -> int:
        attempts.append(value)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise ValueError("cleanup") from None

    async def fail() -> int:
        await entered.wait()
        raise LookupError("first final error")

    retry = RetryPolicy(2, retry_on=(ValueError,), backoff_seconds=backoff)
    options = {"retry": retry}
    if map_mode:
        options["map"] = Map(1)
    value = [1] if map_mode else 1
    if stop == "fail-fast":

        def source() -> Any:
            return value

        inv = Invocation(
            Workflow(
                "cancel-by-policy",
                (
                    Node("start", Operator("source", source)),
                    Node("work", Operator("work", operate), **options),
                    Node("bad", Operator("fail", fail)),
                ),
                (Edge("work", "start", "work"), Edge("bad", "start", "bad")),
            )
        )
    else:
        inv = Invocation(single(operate, **options), input=value)

    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        cancel = None
        if stop == "explicit":
            cancel = await accept(inv.cancel(), inv, "cancelling")
        elif stop == "native":
            drive.cancel()
        await cleaning.wait()
        release.set()
        if stop == "native":
            with pytest.raises(asyncio.CancelledError):
                await drive
        else:
            result = await drive
            if cancel is not None:
                assert await cancel is result
    assert attempts == [1] and timer_calls == []
    result = inv.result
    if stop == "fail-fast":
        assert result.state.status == "failed"
        assert [error.message for error in result.errors] == ["first final error"]
    else:
        assert result.state.status == "cancelled" and result.errors == ()


@pytest.mark.parametrize(
    ("do_suspend", "pause", "lose_dependency"),
    [
        (False, False, True),
        (True, False, True),
        (True, True, True),
        (True, True, False),
    ],
    ids=["no-wait", "suspended-stall", "paused-stall", "valid-pause"],
)
async def test_stall_retains_earlier_error_even_with_an_independent_suspension(
    do_suspend: bool,
    pause: bool,
    lose_dependency: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    complete = core_runtime.dag.complete
    entered, release = asyncio.Event(), asyncio.Event()

    def drop_resolution(workflow, state, key, selected):
        delta = complete(workflow, state, key, selected)
        if key[0] == "missing":
            return replace(delta, ready=(), consumed_resolution_ids=(), resolutions=())
        if key[0] == "present":
            return replace(delta, ready=(), consumed_resolution_ids=())
        return delta

    if lose_dependency:
        monkeypatch.setattr(core_runtime.dag, "complete", drop_resolution)

    def fail(value: int) -> int:
        raise ValueError("earlier failure")

    async def wait(value: int) -> int | Suspension:
        if pause:
            entered.set()
            await release.wait()
        if do_suspend:
            return RuntimeAPI.current().suspend(request="independent", output=value)
        return value

    def finish(value: int, reply: int) -> int:
        return value + reply

    def join() -> None:
        return None

    echo = Operator("id", identity)
    workflow = Workflow(
        "stalled-join",
        (
            Node("start", echo),
            Node("missing", echo),
            Node("present", echo),
            Node("join", Operator("join", join)),
            Node("bad", Operator("bad", fail)),
            Node("wait", Operator("wait", wait, continuations={"finish": finish})),
        ),
        (
            Edge("missing", "start", "missing"),
            Edge("present", "start", "present"),
            Edge("absent", "missing", "join"),
            Edge("there", "present", "join"),
            Edge("bad", "start", "bad"),
            Edge("wait", "start", "wait"),
        ),
        failure_policy="continue_running_branch",
    )
    if not lose_dependency:
        workflow = replace(
            workflow, edges=(*workflow.edges, Edge("wait-join", "wait", "join"))
        )
    invocation = Invocation(workflow, input=1)
    if pause:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            drive = tasks.create_task(invocation.run())
            await entered.wait()
            control = await accept(invocation.pause(), invocation, "pausing")
            release.set()
        result = drive.result()
        assert await control is result
    else:
        result = await invocation.run()
    if lose_dependency:
        assert result.state.status == "failed" and result.state.suspensions == {}
        assert [error.type for error in result.errors] == [
            "ValueError",
            "WorkflowStalled",
        ]
    else:
        assert result.state.status == "paused"
        assert [error.type for error in result.errors] == ["ValueError"]
        [key] = result.state.suspensions
        assert (await invocation.resume({key: 3})).outputs == {"join": None}


async def test_map_slot_defect_during_sibling_failure_reaches_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))

    async def fail(value: int) -> int:
        await entered.wait()
        raise ValueError("business unit failure")

    execute = core_runtime.execute_segment

    async def defective(node, value, *args):
        if value == 0:
            return await execute(node, value, *args)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise IndexError("internal map defect") from None

    monkeypatch.setattr(core_runtime, "execute_segment", defective)
    invocation = Invocation(single(fail, map=Map(2)), input=[0, 1])
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await cleaning.wait()
        pause = await accept(invocation.pause(), invocation, "pausing")
        release.set()
        outcomes = await asyncio.gather(drive, pause, return_exceptions=True)
    assert all(
        type(error) is IndexError and str(error) == "internal map defect"
        for error in outcomes
    )
    assert invocation.result.state.status == "failed"
    assert invocation.result.errors == () and invocation.result.outputs == {}


async def test_eager_map_failure_stops_admitting_units() -> None:
    inputs = []

    def fail(value: int) -> int:
        inputs.append(value)
        raise ValueError("first unit failed")

    event_loop = asyncio.get_running_loop()
    factory = event_loop.get_task_factory()
    event_loop.set_task_factory(asyncio.eager_task_factory)
    try:
        result = await Invocation(single(fail, map=Map(2)), input=[1, 2, 3]).run()
    finally:
        event_loop.set_task_factory(factory)
    assert inputs == [1] and result.state.status == "failed"
    assert [error.message for error in result.errors] == ["first unit failed"]


async def test_cancel_overrides_pause_during_fail_fast_cleanup() -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))
    events = []

    async def peer(value: int) -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("closing")
            cleaning.set()
            await release.wait()
            events.append("closed")
        return value

    async def fail(value: int) -> int:
        await entered.wait()
        raise ValueError("original failure")

    invocation = Invocation(
        Workflow(
            "fail-fast-cleanup",
            (
                Node("start", Operator("echo", identity)),
                Node("bad", Operator("bad", fail)),
                Node("peer", Operator("peer", peer)),
            ),
            (Edge("bad", "start", "bad"), Edge("peer", "start", "peer")),
        ),
        input=1,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        try:
            await cleaning.wait()
            assert invocation.result.state.status == "running"
            pause = await accept(invocation.pause(), invocation, "pausing")
            cancel = await accept(invocation.cancel(), invocation, "cancelling")
        finally:
            release.set()
    result = drive.result()
    assert result is await cancel is await pause
    assert result.state.status == "cancelled"
    assert [error.message for error in result.errors] == ["original failure"]
    assert events == ["closing", "closed"]


async def test_unexpected_map_segment_cancellation_settles_the_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpectedly_cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(core_runtime, "execute_segment", unexpectedly_cancelled)
    invocation = Invocation(single(identity, map=Map(1)), input=[1])
    async with asyncio.timeout(2):
        with pytest.raises(RuntimeError, match="Execution segment was cancelled"):
            await invocation.run()
    assert invocation.result.state.status == "failed"
    assert invocation.result.errors == () and invocation.result.outputs == {}


@pytest.mark.parametrize("aggregate", [False, True], ids=["plain", "aggregate"])
async def test_eager_map_claims_each_input_once(aggregate: bool) -> None:
    calls = []
    values = list(range(150))

    async def work(value: int) -> int:
        calls.append(value)
        if value % 5 == 0:
            await asyncio.sleep(0)
        return value * 2

    def gather(ctx: AggregationContext) -> list[int]:
        assert ctx.inputs == tuple(values)
        return list(ctx.outputs)

    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        result = await Invocation(
            single(work, map=Map(4, gather if aggregate else None)), input=values
        ).run()
    finally:
        loop.set_task_factory(factory)
    assert result.state.status == "completed" and not result.errors
    assert result.outputs == {"exit": [value * 2 for value in values]}
    assert sorted(calls) == values
