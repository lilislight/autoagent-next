"""External response acceptance and live invocation observation."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing

import pytest

from autoagent.core import (
    ConditionContext,
    Edge,
    FailurePolicy,
    Invocation,
    InvocationControlError,
    InvocationResult,
    Map,
    Node,
    Operator,
    RetryPolicy,
    RuntimeAPI,
    Suspension,
    Workflow,
)
from autoagent.core.runtime.result import ObservationChanges


def identity(value: int) -> int:
    return value


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request=value, output=value)


def finish(value: int, reply: int) -> int:
    return value + reply


async def observe(
    watch: AsyncIterator[InvocationResult],
    predicate: Callable[[InvocationResult], bool],
) -> InvocationResult:
    async for result in watch:
        if predicate(result):
            return result
    pytest.fail("Watch ended before the expected observation.")


@pytest.mark.parametrize("operation", ["run", "cancel"])
def test_foreign_pre_drive_watch_does_not_receive_control_notifications(
    operation: str,
) -> None:
    invocation = Invocation(
        Workflow("watch-loop", (Node("exit", Operator("identity", identity)),), ()),
        input=7,
    )
    final_status = "completed" if operation == "run" else "cancelled"

    async def watch_terminal() -> InvocationResult:
        async with aclosing(invocation.watch()) as watch:
            assert (await anext(watch)).state.status == "created"
            return await observe(
                watch, lambda result: result.state.status == final_status
            )

    async def subscribe() -> asyncio.Task[InvocationResult]:
        watcher = asyncio.create_task(watch_terminal())
        await asyncio.sleep(0)
        assert not watcher.done()
        return watcher

    async def control() -> None:
        async with asyncio.timeout(2):
            local = await subscribe()
            result = await (
                invocation.run() if operation == "run" else invocation.cancel()
            )
            assert result.state.status == final_status
            assert result.outputs == ({"exit": 7} if operation == "run" else {})
            assert await local is result

    async def stop_foreign(watcher: asyncio.Task[InvocationResult]) -> None:
        await asyncio.sleep(0)
        assert not watcher.done()
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher

    with asyncio.Runner(debug=True) as foreign, asyncio.Runner(debug=True) as driver:
        waiting = foreign.run(subscribe())
        driver.run(control())
        foreign.run(stop_foreign(waiting))


async def test_defect_publishing_running_settles_and_notifies_watch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never_run() -> None:
        pytest.fail("The drive failed before admitting the operator.")

    invocation = Invocation(
        Workflow("watch-defect", (Node("exit", Operator("never", never_run)),), ())
    )
    publish = ObservationChanges.publish

    def defective_publish(changes: ObservationChanges) -> None:
        if invocation.result.state.status == "running":
            raise RuntimeError("notification defect")
        publish(changes)

    monkeypatch.setattr(ObservationChanges, "publish", defective_publish)
    async with asyncio.timeout(2), aclosing(invocation.watch()) as watch:
        assert (await anext(watch)).state.status == "created"
        with pytest.raises(RuntimeError, match="notification defect"):
            await invocation.run()
        result = invocation.result
        assert result.state.status == "failed" and result.errors == ()
        assert await anext(watch) is result
        with pytest.raises(StopAsyncIteration):
            await anext(watch)


async def test_stopped_responses_are_atomic_partial_and_owned() -> None:
    continued = []

    def complete(value: int, reply: list[int] | None) -> int:
        continued.append(value)
        return value + sum(reply or ())

    operator = Operator("ask", ask, continuations={"finish": complete})
    invocation = Invocation(
        Workflow("map", (Node("map", operator, map=Map(2)),), ()), input=[1, 2, 3]
    )
    initial = await invocation.run()
    ids = {info.request: key for key, info in initial.state.suspensions.items()}
    first, second, third = (ids[index] for index in (1, 2, 3))

    class Duplicate(dict[str, list[int]]):
        def items(self) -> Iterator[tuple[str, list[int]]]:
            yield first, [99]
            yield first, [100]

    class Competing(dict[str, list[int]]):
        def items(self) -> Iterator[tuple[str, list[int]]]:
            yield first, [99]
            invocation.respond({first: None})
            yield second, [100]

    async with asyncio.timeout(2), aclosing(invocation.watch()) as watch:
        old_live = await anext(watch)
        for invalid in (
            {},
            [(first, [10])],
            {first: [10], "absent": [20]},
            {first: [10], second: "bad type"},
            Duplicate({first: [10]}),
        ):
            with pytest.raises(InvocationControlError):
                invocation.respond(invalid)
            assert old_live.state.suspensions == initial.state.suspensions

        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond(Competing({first: [99], second: [100]}))
        assert set((await anext(watch)).state.suspensions) == {second, third}
        assert continued == []
        partial = await invocation.run()
        assert partial.state.status == "suspended" and continued == [1]
        assert set(partial.state.suspensions) == {second, third}
        assert len(initial.state.suspensions) == 3
        paused = await invocation.pause()
        assert (await anext(watch)).state.status == "paused"

        external = [30]
        assert invocation.respond({third: external, second: [20]}) is None
        external.append(999)
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            await invocation.resume({third: None})
        updated = await anext(watch)
        assert updated.state.status == "paused" and updated.state.suspensions == {}
        assert len(paused.state.suspensions) == 2 and continued == [1]
        final = await invocation.run()
        assert final.outputs == {"map": [1, 22, 33]}
        assert old_live.state.status == "completed"
        assert await anext(watch) is final
        with pytest.raises(StopAsyncIteration):
            await anext(watch)


@pytest.mark.parametrize("eager", [False, True], ids=["regular", "eager"])
async def test_watch_can_respond_to_map_unit_while_its_peer_runs(eager: bool) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    consumed = []

    async def work(value: int) -> int | Suspension:
        if value == 1:
            return ask(value)
        entered.set()
        await release.wait()
        return value

    def complete(value: int, response: int) -> int:
        consumed.append(value)
        release.set()
        return finish(value, response)

    operator = Operator("work", work, continuations={"finish": complete})
    invocation = Invocation(
        Workflow("parallel", (Node("map", operator, map=Map(2)),), ()), input=[1, 2]
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    if eager:
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with (
            asyncio.timeout(2),
            aclosing(invocation.watch()) as watch,
            asyncio.TaskGroup() as tasks,
        ):
            assert (await anext(watch)).state.status == "created"
            drive = tasks.create_task(invocation.run())
            await entered.wait()
            live = await observe(watch, lambda view: bool(view.state.suspensions))
            assert live.state.status == "running" and not drive.done()
            [key] = live.state.suspensions
            assert invocation.respond({key: 10}) is None
            assert consumed == [] and live.state.suspensions == {}
            final = await drive
            assert final.outputs == {"map": [11, 2]}
            assert await anext(watch) is final
    finally:
        loop.set_task_factory(previous)
    assert consumed == [1]


@pytest.mark.parametrize(
    ("stop", "edge_policy"),
    [
        ("run", None),
        ("cancel", None),
        ("fail-fast", None),
        ("fail-fast", "fail_fast"),
        ("run", "continue_running_node"),
        ("run", "continue_running_branch"),
        ("cancel", "continue_running_branch"),
    ],
)
async def test_respond_while_pausing_stages_work_without_admitting_it(
    stop: str,
    edge_policy: FailurePolicy | None,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    consumed = []

    async def hold(value: int) -> int:
        entered.set()
        await release.wait()
        if stop == "fail-fast" and edge_policy is None:
            raise ValueError("peer failed while pausing")
        return value

    def fail_route(ctx: ConditionContext) -> bool:
        raise ValueError("peer failed while pausing")

    def complete(value: int, response: int) -> int:
        consumed.append(value)
        return finish(value, response)

    op = Operator("identity", identity)
    nodes = (
        Node("start", op),
        Node("hold", Operator("hold", hold)),
        Node("reply", Operator("ask", ask, continuations={"finish": complete})),
    )
    edges = (Edge("hold", "start", "hold"), Edge("reply", "start", "reply"))
    if edge_policy is not None:
        nodes = (*nodes, Node("blocked", op))
        edges = (*edges, Edge("after-hold", "hold", "blocked", fail_route))
    workflow = Workflow(
        "pausing", nodes, edges, failure_policy=edge_policy or "fail_fast"
    )
    invocation = Invocation(workflow, input=9)
    async with (
        asyncio.timeout(2),
        aclosing(invocation.watch()) as watch,
        asyncio.TaskGroup() as tasks,
    ):
        assert (await anext(watch)).state.status == "created"
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        live = await observe(watch, lambda view: bool(view.state.suspensions))
        [key] = live.state.suspensions
        pause = tasks.create_task(invocation.pause())
        await observe(watch, lambda view: view.state.status == "pausing")
        with pytest.raises(InvocationControlError, match="Cannot resume"):
            await invocation.resume({key: 1})
        invocation.respond({key: 1})
        removal = await anext(watch)
        assert removal.state.status == "pausing" and not removal.state.suspensions
        assert not pause.done() and consumed == []
        release.set()
        boundary = await pause
        assert await drive is boundary
        if edge_policy is not None:
            [error] = boundary.errors
            assert (error.phase, error.edge_id) == ("condition", "after-hold")
        outputs = {} if edge_policy is not None else {"hold": 9}
        if stop == "fail-fast":
            assert await anext(watch) is boundary and boundary.state.status == "failed"
            assert [error.message for error in boundary.errors] == [
                "peer failed while pausing"
            ]
            assert not boundary.state.suspensions and consumed == []
            return
        assert boundary.state.status == "paused"
        assert boundary.outputs == outputs
        assert (await anext(watch)).state.status == "paused"
        if stop == "cancel":
            final = await invocation.cancel()
            assert final.state.status == "cancelled"
            assert final.outputs == outputs and consumed == []
        else:
            final = await invocation.run()
            assert final.state.status == ("failed" if edge_policy else "completed")
            assert final.outputs == {**outputs, "reply": 10} and consumed == [9]
        assert await anext(watch) is final
        assert final.errors == boundary.errors
        assert boundary.state.status == "paused" and boundary.outputs == outputs


async def test_watch_sees_cancellation_invalidate_requests_before_cleanup_ends() -> (
    None
):
    started, cleaning, release = (asyncio.Event() for _ in range(3))

    async def hold(value: int) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    invocation = Invocation(
        Workflow(
            "cancel",
            (
                Node("start", Operator("identity", identity)),
                Node("hold", Operator("hold", hold)),
                Node("reply", Operator("ask", ask, continuations={"finish": finish})),
            ),
            (Edge("hold", "start", "hold"), Edge("reply", "start", "reply")),
        ),
        input=1,
    )
    async with (
        asyncio.timeout(2),
        aclosing(invocation.watch()) as watch,
        asyncio.TaskGroup() as tasks,
    ):
        drive = tasks.create_task(invocation.run())
        await started.wait()
        live = await observe(watch, lambda view: bool(view.state.suspensions))
        [key] = live.state.suspensions
        cancel = tasks.create_task(invocation.cancel())
        await cleaning.wait()
        update = await anext(watch)
        assert update.state.status == "cancelling" and update.state.suspensions == {}
        assert not cancel.done()
        with pytest.raises(InvocationControlError, match="Cannot respond"):
            invocation.respond({key: 3})
        release.set()
        final = await cancel
        assert final is await drive and final.state.status == "cancelled"
        assert final.errors == () and await anext(watch) is final


async def test_watch_sees_map_failure_invalidate_requests_during_worker_cleanup() -> (
    None
):
    fail, cleaning, release = (asyncio.Event() for _ in range(3))

    async def work(value: int) -> int | Suspension:
        if value == 0:
            return ask(value)
        if value == 1:
            await fail.wait()
            raise ValueError("map unit failed")
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    operator = Operator("work", work, continuations={"finish": finish})
    invocation = Invocation(
        Workflow("map", (Node("map", operator, map=Map(2)),), ()),
        input=[0, 1, 2],
    )
    async with (
        asyncio.timeout(2),
        aclosing(invocation.watch()) as watch,
        asyncio.TaskGroup() as tasks,
    ):
        drive = tasks.create_task(invocation.run())
        live = await observe(watch, lambda view: bool(view.state.suspensions))
        [key] = live.state.suspensions
        fail.set()
        await cleaning.wait()
        update = await anext(watch)
        assert update.state.status == "running" and update.state.suspensions == {}
        assert not drive.done() and update.errors == ()
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            invocation.respond({key: 3})
        release.set()
        final = await drive
        assert await anext(watch) is final and final.state.status == "failed"
        assert [error.message for error in final.errors] == ["map unit failed"]


@pytest.mark.parametrize("edge_failure", [False, True])
async def test_watch_notifies_of_confirmed_error_and_exit_while_running(
    edge_failure: bool,
) -> None:
    entered, fail, publish, finish_hold = (asyncio.Event() for _ in range(4))

    async def broken(value: int) -> int:
        await fail.wait()
        if edge_failure:
            return value
        raise ValueError("confirmed")

    def fail_route(ctx: ConditionContext) -> bool:
        raise ValueError("confirmed")

    async def output(value: int) -> int:
        await publish.wait()
        return value + 1

    async def hold(value: int) -> int:
        entered.set()
        await finish_hold.wait()
        return value

    invocation = Invocation(
        Workflow(
            "partial",
            (
                Node("start", Operator("identity", identity)),
                Node("broken", Operator("broken", broken)),
                Node("output", Operator("output", output)),
                Node("hold", Operator("hold", hold)),
                Node("blocked", Operator("identity", identity)),
            ),
            (
                Edge("broken", "start", "broken"),
                Edge("output", "start", "output"),
                Edge("hold", "start", "hold"),
                Edge(
                    "after-broken",
                    "broken",
                    "blocked",
                    fail_route if edge_failure else None,
                ),
            ),
            failure_policy="continue_running_branch",
        ),
        input=2,
    )
    async with (
        asyncio.timeout(2),
        aclosing(invocation.watch()) as watch,
        asyncio.TaskGroup() as tasks,
    ):
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        assert (await anext(watch)).state.status == "running"
        fail.set()
        failed = await anext(watch)
        assert failed.state.status == "running" and failed.outputs == {}
        assert [error.message for error in failed.errors] == ["confirmed"]
        assert failed.errors[0].edge_id == ("after-broken" if edge_failure else None)
        publish.set()
        partial = await anext(watch)
        assert partial.state.status == "running" and partial.outputs == {"output": 3}
        assert not drive.done()
        finish_hold.set()
        final = await drive
        assert await anext(watch) is final
        assert final.state.status == "failed" and final.outputs == {
            "output": 3,
            "hold": 2,
        }


async def test_watch_waiters_are_independent_and_ignore_uncommitted_progress() -> None:
    first_started, retry, second_started, complete = (asyncio.Event() for _ in range(4))
    attempts = 0

    async def work(value: int) -> int | Suspension:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            ask(value)
            first_started.set()
            await retry.wait()
            raise ValueError("transient")
        second_started.set()
        await complete.wait()
        return value

    operator = Operator("work", work, continuations={"finish": finish})
    invocation = Invocation(
        Workflow("retry", (Node("exit", operator, retry=RetryPolicy(2)),), ()),
        input=3,
    )
    async with (
        asyncio.timeout(2),
        aclosing(invocation.watch()) as slow,
        aclosing(invocation.watch()) as fast,
        aclosing(invocation.watch()) as closed,
        aclosing(invocation.watch()) as cancelled,
        asyncio.TaskGroup() as tasks,
    ):
        last = await anext(slow)
        assert last.state.status == "created"
        drive = tasks.create_task(invocation.run())
        await first_started.wait()
        for watch in (fast, closed, cancelled):
            assert (await anext(watch)).state.status == "running"
        await closed.aclose()
        fast_wait = tasks.create_task(anext(fast))
        cancelled_wait = tasks.create_task(anext(cancelled))
        await asyncio.sleep(0)
        cancelled_wait.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_wait
        with pytest.raises(InvocationControlError):
            invocation.respond({"unknown": 0})
        retry.set()
        await second_started.wait()
        assert not fast_wait.done()
        assert last.errors == () and last.state.suspensions == {}
        complete.set()
        final = await drive
        assert final.outputs == {"exit": 3} and final.errors == ()
        assert await fast_wait is final and await anext(slow) is final
        assert last.state.status == "completed"
        for watch in (fast, slow, closed, cancelled):
            with pytest.raises(StopAsyncIteration):
                await anext(watch)
        assert [view async for view in invocation.watch()] == [final]
