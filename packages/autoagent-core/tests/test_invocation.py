"""Public invocation lifecycle, control races and boundary results."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    Edge,
    FailurePolicy,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    InvocationStatus,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    Stream,
    StreamContext,
    Workflow,
    WorkflowCompiler,
    WorkflowStalled,
)
from autoagent.core.executor import node as map_executor
from autoagent.core.runtime import runtime as runtime_module


def identity(value: int) -> int:
    return value


def single(handler: Callable[[Any], Any]) -> Workflow:
    return Workflow("single", (Node("exit", Operator("work", handler)),), ())


async def request[T](
    invocation: Invocation, operation: Coroutine[Any, Any, T], status: InvocationStatus
) -> asyncio.Task[T]:
    waiter = asyncio.create_task(operation)
    await asyncio.sleep(0)
    assert invocation.status == status
    assert not waiter.done()
    return waiter


async def rejects(invocation: Invocation, *operations: str) -> None:
    status = invocation.status
    for operation in operations:
        with pytest.raises(InvocationControlError, match=operation):
            await getattr(invocation, operation)()
        assert invocation.status == status


async def test_created_invocation_owns_its_input_and_can_cancel_without_driving() -> (
    None
):
    invoked = []

    def work(value: list[int]) -> list[int]:
        invoked.append(value)
        return value

    original = [4]
    created = Invocation(single(work), input=original, invocation_id="test-run")
    other = Invocation(single(work), input=original)
    original.append(7)
    assert invoked == []
    assert created.id == "test-run"
    assert other.id != created.id
    await rejects(created, "pause")
    result = await created.cancel()
    assert (result.invocation_id, result.status, result.outputs, result.errors) == (
        "test-run",
        "cancelled",
        {},
        (),
    )
    await rejects(created, "run", "pause", "cancel")
    assert invoked == []
    assert (await other.run()).outputs == {"exit": [4]}
    await rejects(other, "run", "pause", "cancel")


async def test_pause_resume_retains_context_and_ready_inputs_across_segments() -> None:
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    seen = []

    async def step(value: int) -> int:
        seen.append(value)
        started[value].set()
        await release[value].wait()
        return value + 1

    def remember(ctx: OutputBindingContext) -> None:
        ctx.context.setdefault("steps", []).append(ctx.output)

    def finish(ctx: InputMappingContext) -> list[int]:
        assert ctx.incoming["done"] == 2
        return [*ctx.context["steps"]]

    def echo(values: list[int]) -> list[int]:
        return values

    op = Operator("step", step)
    workflow = Workflow(
        "segments",
        (
            Node("first", op, output_binding=remember),
            Node("second", op, output_binding=remember),
            Node("exit", Operator("echo", echo), input_mapping=finish),
        ),
        (Edge("next", "first", "second"), Edge("done", "second", "exit")),
    )
    invocation = Invocation(workflow, input=0)
    paused = []
    async with asyncio.timeout(2):
        for i in range(2):
            async with asyncio.TaskGroup() as tasks:
                drive = tasks.create_task(invocation.run())
                await started[i].wait()
                await rejects(invocation, "run")
                pause = await request(invocation, invocation.pause(), "pausing")
                await rejects(invocation, "run", "pause")
                release[i].set()
            boundary = drive.result()
            paused.append(boundary)
            assert pause.result() == boundary.status == invocation.status == "paused"
            assert (boundary.invocation_id, boundary.outputs, boundary.errors) == (
                invocation.id,
                {},
                (),
            )
            await rejects(invocation, "pause")
            assert seen == list(range(i + 1))
        result = await invocation.run()
    assert result.invocation_id == invocation.id
    assert result.outputs == {"exit": [1, 2]}
    assert result.errors == ()
    assert invocation.status == result.status == "completed"
    assert [boundary.status for boundary in paused] == ["paused", "paused"]


@pytest.mark.parametrize("outcome", ["completed", "failed", "no_output"])
async def test_pause_returns_a_terminal_outcome_when_no_work_remains(
    outcome: str,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def work(value: int) -> int:
        started.set()
        await release.wait()
        if outcome == "failed":
            raise ValueError("node failure")
        return value

    def reject(ctx: ConditionContext) -> bool:
        return False

    workflow = single(work)
    if outcome == "no_output":
        workflow = Workflow(
            "no-route",
            (*workflow.nodes, Node("unreached", Operator("echo", identity))),
            (Edge("rejected", "exit", "unreached", reject),),
        )
    invocation = Invocation(workflow, input=3)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        release.set()
    result = drive.result()
    assert pause.result() == result.status == invocation.status
    if outcome == "completed":
        assert result.status == "completed"
        assert result.outputs == {"exit": 3}
        assert result.errors == ()
    else:
        assert result.status == "failed"
        assert [error.type for error in result.errors] == [
            "ValueError" if outcome == "failed" else "WorkflowNoOutput"
        ]
    await rejects(invocation, "run", "pause", "cancel")


@pytest.mark.parametrize("kind", ["operator", "retry", "map", "stream"])
async def test_pause_settles_the_entire_node_occurrence(kind: str) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def stage(value: int) -> int:
        calls.append(value)
        if len(calls) == 1:
            started.set()
            await release.wait()
            if kind == "retry":
                raise ValueError("retry the whole attempt")
        return value

    async def stream(value: int) -> AsyncIterator[int]:
        yield await stage(value)
        yield value + 1

    class Sum:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    def aggregate(ctx: AggregationContext) -> int:
        return sum(ctx.outputs)

    node = Node(
        "stage",
        Operator("stage", stream if kind == "stream" else stage),
        map=Map(1, aggregate=aggregate) if kind == "map" else None,
        retry=RetryPolicy(2) if kind == "retry" else None,
        stream=Stream(Sum()) if kind == "stream" else None,
    )
    workflow = Workflow(
        "node-pause",
        (node, Node("exit", Operator("echo", identity))),
        (Edge("next", "stage", "exit"),),
    )
    invocation = Invocation(workflow, input=[2, 3] if kind == "map" else 2)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        release.set()
    assert drive.result().status == pause.result() == "paused"
    assert (
        calls == {"operator": [2], "retry": [2, 2], "map": [2, 3], "stream": [2]}[kind]
    )
    result = await invocation.run()
    assert result.outputs == {"exit": 5 if kind in ("map", "stream") else 2}
    assert result.errors == ()


@pytest.mark.parametrize("cancel_drive", [False, True])
async def test_cancel_overrides_pause_and_waits_for_stream_cleanup(
    cancel_drive: bool,
) -> None:
    started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))

    async def stream(value: int) -> AsyncIterator[int]:
        yield value
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    class Last:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    invocation = Invocation(
        Workflow(
            "stream",
            (Node("exit", Operator("stream", stream), stream=Stream(Last())),),
            (),
        ),
        input=2,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        cancel = await request(invocation, invocation.cancel(), "cancelling")
        await cleaning.wait()
        await rejects(invocation, "run", "pause", "cancel")
        assert not pause.done() and not cancel.done()
        if cancel_drive:
            drive.cancel()
            await asyncio.sleep(0)
            drive.cancel()
        release.set()
    assert cleaned.is_set()
    assert pause.result() == invocation.status == "cancelled"
    result = cancel.result()
    assert (result.status, result.outputs, result.errors) == ("cancelled", {}, ())
    if cancel_drive:
        with pytest.raises(asyncio.CancelledError):
            drive.result()
    else:
        assert drive.result() is result
    await rejects(invocation, "run", "pause", "cancel")


@pytest.mark.parametrize("operation", ["pause", "cancel"])
async def test_cancelling_control_waiter_does_not_withdraw_request(
    operation: str,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def work(value: int) -> int:
        started.set()
        try:
            await release.wait()
        finally:
            await release.wait()
        return value

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "control-waiter",
            (Node("work", Operator("work", work)), Node("exit", op)),
            (Edge("next", "work", "exit"),),
        ),
        input=2,
    )
    target = "pausing" if operation == "pause" else "cancelling"
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        waiter = await request(invocation, getattr(invocation, operation)(), target)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await rejects(invocation, operation)
        release.set()
    assert drive.result().status == ("paused" if operation == "pause" else "cancelled")
    if operation == "pause":
        assert (await invocation.run()).outputs == {"exit": 2}


async def test_a_drive_cancelled_before_entry_leaves_the_invocation_created() -> None:
    invocation = Invocation(single(identity), input=8)
    drive = asyncio.create_task(invocation.run())
    drive.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drive
    assert invocation.status == "created"
    assert (await invocation.run()).outputs == {"exit": 8}


async def test_paused_invocation_keeps_its_event_loop_owner() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def work(value: int) -> int:
        started.set()
        await release.wait()
        return value

    invocation = Invocation(
        Workflow(
            "ownership",
            (
                Node("work", Operator("work", work)),
                Node("exit", Operator("echo", identity)),
            ),
            (Edge("next", "work", "exit"),),
        ),
        input=8,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        release.set()
    assert drive.result().status == pause.result() == "paused"

    async def outside() -> None:
        for control in (invocation.run, invocation.cancel):
            with pytest.raises(InvocationControlError, match="owning event loop"):
                await control()

    await asyncio.to_thread(asyncio.run, outside())
    assert invocation.status == "paused"
    assert (await invocation.run()).outputs == {"exit": 8}


async def test_independent_invocations_can_use_the_same_ir_on_multiple_loops() -> None:
    ir = WorkflowCompiler().compile(single(identity))

    def worker(value: int) -> dict[str, Any]:
        return asyncio.run(Invocation(ir, input=value).run()).outputs

    results = await asyncio.gather(*(asyncio.to_thread(worker, i) for i in range(6)))
    assert results == [{"exit": i} for i in range(6)]


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_pause_during_failure_respects_the_policy(policy: FailurePolicy) -> None:
    started, fail_now, failed, cleanup, release = (asyncio.Event() for _ in range(5))

    async def peer(value: int) -> int:
        started.set()
        try:
            await release.wait()
            return value
        finally:
            cleanup.set()
            await release.wait()

    async def fail(value: int) -> int:
        await fail_now.wait()
        return value

    def binding(ctx: OutputBindingContext) -> None:
        failed.set()
        raise ValueError("planned failure")

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "pause-and-failure",
            (
                Node("start", op),
                Node("bad", Operator("fail", fail), output_binding=binding),
                Node("peer", Operator("peer", peer)),
                Node("exit", op),
            ),
            (
                Edge("bad", "start", "bad"),
                Edge("peer", "start", "peer"),
                Edge("exit", "peer", "exit"),
            ),
            failure_policy=policy,
        ),
        input=6,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        fail_now.set()
        await failed.wait()
        if policy == "fail_fast":
            await cleanup.wait()
        release.set()
    assert drive.result().status == pause.result()
    if policy == "continue_running_branch":
        assert invocation.status == "paused"
        assert drive.result().errors == ()
        result = await invocation.run()
        assert result.outputs == {"exit": 6}
    else:
        result = drive.result()
        assert result.outputs == {}
    assert result.status == "failed"
    assert [(error.node_id, error.phase) for error in result.errors] == [
        ("bad", "output_binding")
    ]


async def test_cancel_remains_admissible_while_fail_fast_is_cleaning_up() -> None:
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
        raise ValueError("original")

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "fail-fast-cleanup",
            (
                Node("start", op),
                Node("bad", Operator("bad", fail)),
                Node("peer", Operator("peer", peer)),
            ),
            (Edge("bad", "start", "bad"), Edge("peer", "start", "peer")),
        ),
        input=1,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await cleaning.wait()
        assert invocation.status == "running"
        pause = await request(invocation, invocation.pause(), "pausing")
        cancel = await request(invocation, invocation.cancel(), "cancelling")
        release.set()
    result = drive.result()
    assert result is cancel.result()
    assert result.status == pause.result() == "cancelled"
    assert [error.message for error in result.errors] == ["original"]
    assert events == ["closing", "closed"]


@pytest.mark.parametrize("cancel_paused", [False, True])
async def test_pause_preserves_committed_exits_and_errors_for_terminal_result(
    cancel_paused: bool,
) -> None:
    ready, failed, running, release = (asyncio.Event() for _ in range(4))

    def committed(ctx: OutputBindingContext) -> None:
        ready.set()

    async def fail_first(value: int) -> int:
        await ready.wait()
        return value

    def first_error(ctx: OutputBindingContext) -> None:
        failed.set()
        raise ValueError("first")

    async def step(value: int) -> int:
        running.set()
        await release.wait()
        return value

    def fail_second(value: int) -> int:
        raise TypeError("second")

    def nothing(value: int) -> None:
        return None

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "partial-results",
            (
                Node("start", op),
                Node("early", op, output_binding=committed),
                Node(
                    "bad1",
                    Operator("fail-first", fail_first),
                    output_binding=first_error,
                ),
                Node("step", Operator("step", step)),
                Node("bad2", Operator("fail-second", fail_second)),
                Node("late", Operator("nothing", nothing)),
            ),
            (
                Edge("early", "start", "early"),
                Edge("bad1", "start", "bad1"),
                Edge("step", "start", "step"),
                Edge("bad2", "step", "bad2"),
                Edge("late", "step", "late"),
            ),
            failure_policy="continue_running_branch",
        ),
        input=7,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await running.wait()
        await failed.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        release.set()
    first = drive.result()
    assert pause.result() == first.status == invocation.status == "paused"
    assert first.outputs == {} and first.errors == ()
    result = await (invocation.cancel() if cancel_paused else invocation.run())
    assert result.invocation_id == first.invocation_id == invocation.id
    assert result.status == ("cancelled" if cancel_paused else "failed")
    assert result.outputs == (
        {"early": 7} if cancel_paused else {"early": 7, "late": None}
    )
    assert [error.message for error in result.errors] == (
        ["first"] if cancel_paused else ["first", "second"]
    )
    assert first.status == "paused"


@pytest.mark.parametrize("cancel", [False, True])
async def test_core_defect_propagates_to_drive_and_accepted_controls(
    cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release, cleaned = (asyncio.Event() for _ in range(3))

    if cancel:

        async def defective_node(*args: Any) -> Any:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaned.set()
                raise RuntimeError("core defect") from None

        monkeypatch.setattr(runtime_module, "execute_node", defective_node)
        invocation = Invocation(single(identity), input=1)
    else:

        async def operator(value: int) -> int:
            entered.set()
            await release.wait()
            cleaned.set()
            return value

        def defective_scheduler(*args: Any) -> Any:
            raise RuntimeError("core defect")

        monkeypatch.setattr(runtime_module.dag, "complete", defective_scheduler)
        invocation = Invocation(single(operator), input=1)

    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await entered.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        waiters = [drive, pause]
        if cancel:
            waiters.append(await request(invocation, invocation.cancel(), "cancelling"))
        else:
            release.set()
        outcomes = await asyncio.gather(*waiters, return_exceptions=True)
    assert cleaned.is_set()
    assert invocation.status == "failed"
    assert [(type(outcome), str(outcome)) for outcome in outcomes] == [
        (RuntimeError, "core defect")
    ] * len(waiters)
    await rejects(invocation, "run", "pause", "cancel")


@pytest.mark.parametrize(
    "scenario", ["attempt", "retry", "other_failed", "explicit_cancel", "native_cancel"]
)
async def test_map_worker_defect_reaches_drive_and_accepted_controls(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, trigger, cleaning, release, cleaned = (asyncio.Event() for _ in range(5))
    original_attempt = map_executor.execute_attempt
    defect_type = RuntimeError if scenario == "retry" else IndexError

    def operator(value: int) -> int:
        raise ValueError("ordinary unit failure")

    async def attempt(node: Any, value: int, context: Any) -> int:
        if value == 0:
            await trigger.wait()
            if scenario == "attempt":
                raise defect_type("Map worker defect")
            return await original_attempt(node, value, context)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            cleaned.set()
            if scenario not in ("attempt", "retry"):
                raise defect_type("Map worker defect") from None
            raise
        return value

    def retry_delay(*args: Any) -> None:
        raise RuntimeError("Map worker defect")

    monkeypatch.setattr(map_executor, "execute_attempt", attempt)
    if scenario == "retry":
        monkeypatch.setattr(map_executor, "retry_delay", retry_delay)
    workflow = Workflow(
        "map-worker-defect",
        (Node("exit", Operator("map", operator), map=Map(2)),),
        (),
        failure_policy="continue_running_branch",
    )
    invocation = Invocation(workflow, input=[0, 1])
    drive = asyncio.create_task(invocation.run())
    calls: list[asyncio.Task[Any]] = [drive]
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            calls.append(await request(invocation, invocation.pause(), "pausing"))
            if scenario == "explicit_cancel":
                calls.append(
                    await request(invocation, invocation.cancel(), "cancelling")
                )
            elif scenario == "native_cancel":
                drive.cancel()
            else:
                trigger.set()
            await cleaning.wait()
            assert all(not call.done() for call in calls)
            if scenario == "native_cancel":
                drive.cancel()
                await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
    finally:
        release.set()
        for call in calls:
            if not call.done():
                call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)

    assert cleaned.is_set()
    assert invocation.status == "failed"
    assert [(type(result), str(result)) for result in results] == [
        (defect_type, "Map worker defect")
    ] * len(calls)
    await rejects(invocation, "run", "pause", "cancel")


async def test_unexpected_map_worker_cancellation_does_not_strand_the_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def cancelled_attempt(*args: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(map_executor, "execute_attempt", cancelled_attempt)
    invocation = Invocation(
        Workflow(
            "worker-cancelled",
            (Node("exit", Operator("echo", identity), map=Map(1)),),
            (),
        ),
        input=[1],
    )
    async with asyncio.timeout(2):
        with pytest.raises(RuntimeError, match="Map worker .* before"):
            await invocation.run()
    assert invocation.status == "failed"


async def test_cancelled_map_does_not_schedule_a_retry_for_cleanup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    backoff = 60.0
    timers = []
    schedule = asyncio.get_running_loop().call_later

    def call_later(delay: float, *args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        timer = schedule(delay, *args, **kwargs)
        if delay == backoff:
            timers.append(timer)
        return timer

    async def operator(value: int) -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ValueError("retryable error during abandoned work") from None
        return value

    monkeypatch.setattr(asyncio.get_running_loop(), "call_later", call_later)
    invocation = Invocation(
        Workflow(
            "cancelled-retry",
            (
                Node(
                    "exit",
                    Operator("map", operator),
                    map=Map(1),
                    retry=RetryPolicy(2, backoff),
                ),
            ),
            (),
        ),
        input=[1],
    )
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            drive = tasks.create_task(invocation.run())
            await entered.wait()
            result = await invocation.cancel()
        assert result is drive.result()
        assert (result.status, result.errors) == ("cancelled", ())
        assert not timers
    finally:
        for timer in timers:
            timer.cancel()


@pytest.mark.parametrize("mode", ["explicit", "native", "unit_failure"])
@pytest.mark.parametrize("aggregate", [False, True], ids=["plain", "aggregate"])
async def test_map_discards_unit_output_returned_during_cleanup(
    mode: str, aggregate: bool
) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))
    returned, aggregated = [], []

    async def operator(value: int) -> int:
        if value == 0:
            await entered.wait()
            if mode == "unit_failure":
                raise ValueError("original unit failure")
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
        aggregated.append(True)
        return sum(ctx.outputs)

    invocation = Invocation(
        Workflow(
            "abandoned-map-output",
            (
                Node(
                    "exit",
                    Operator("map", operator),
                    map=Map(2, reduce if aggregate else None),
                ),
            ),
            (),
        ),
        input=[0, 1],
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        cancel = None
        if mode == "explicit":
            cancel = tasks.create_task(invocation.cancel())
        elif mode == "native":
            drive.cancel()
        try:
            await cleaning.wait()
            assert not drive.done()
        finally:
            release.set()

    assert returned == [1]
    assert aggregated == []
    if mode == "native":
        with pytest.raises(asyncio.CancelledError):
            drive.result()
        assert invocation.status == "cancelled"
    else:
        result = drive.result()
        assert result.outputs == {}
        if mode == "explicit":
            assert cancel is not None
            assert result is cancel.result()
            assert (result.status, result.errors) == ("cancelled", ())
        else:
            assert result.status == "failed"
            [error] = result.errors
            assert (error.type, error.message, error.unit_index) == (
                "ValueError",
                "original unit failure",
                0,
            )


@pytest.mark.parametrize("mode", ["explicit", "native", "fail_fast"])
@pytest.mark.parametrize("backoff", [0.0, 0.05], ids=["immediate", "backoff"])
async def test_cancelled_node_does_not_retry_an_error_from_cleanup(
    mode: str, backoff: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, cleaning, release = (asyncio.Event() for _ in range(3))
    attempts, timers = [], []
    loop = asyncio.get_running_loop()
    schedule = loop.call_later

    def call_later(delay: float, *args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        timer = schedule(delay, *args, **kwargs)
        if delay == backoff:
            timers.append(timer)
        return timer

    async def operator(value: int) -> int:
        attempts.append(value)
        if len(attempts) != 1:
            return value
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise ValueError("retryable cleanup error") from None
        return value

    async def fail(value: int) -> int:
        await entered.wait()
        raise ValueError("original node failure")

    work = Node(
        "work",
        Operator("work", operator),
        retry=RetryPolicy(2, backoff_seconds=backoff, retry_on=(ValueError,)),
    )
    workflow = Workflow("cancelled-node", (work,), ())
    if mode == "fail_fast":
        workflow = Workflow(
            "fail-fast-node",
            (
                Node("start", Operator("echo", identity)),
                work,
                Node("bad", Operator("fail", fail)),
            ),
            (Edge("work", "start", "work"), Edge("bad", "start", "bad")),
        )
    monkeypatch.setattr(loop, "call_later", call_later)
    invocation = Invocation(workflow, input=7)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        cancel = None
        if mode == "explicit":
            cancel = tasks.create_task(invocation.cancel())
        elif mode == "native":
            drive.cancel()
        try:
            await cleaning.wait()
            assert not drive.done()
        finally:
            release.set()

    assert attempts == [7]
    assert timers == []
    if mode == "native":
        with pytest.raises(asyncio.CancelledError):
            drive.result()
        assert invocation.status == "cancelled"
    else:
        result = drive.result()
        assert result.outputs == {}
        if mode == "explicit":
            assert cancel is not None
            assert result is cancel.result()
            assert (result.status, result.errors) == ("cancelled", ())
        else:
            assert result.status == "failed"
            assert [(error.node_id, error.message) for error in result.errors] == [
                ("bad", "original node failure")
            ]


async def test_genuine_stall_is_appended_after_recorded_node_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stalled(state: Any) -> None:
        raise WorkflowStalled("unresolved dependency")

    def fail(value: int) -> int:
        raise ValueError("original failure")

    monkeypatch.setattr(runtime_module, "_check_quiescence", stalled)
    op = Operator("echo", identity)
    result = await Invocation(
        Workflow(
            "stall",
            (Node("start", op), Node("ok", op), Node("bad", Operator("bad", fail))),
            (Edge("ok", "start", "ok"), Edge("bad", "start", "bad")),
            failure_policy="continue_running_branch",
        ),
        input=1,
    ).run()
    assert result.status == "failed"
    assert result.outputs == {"ok": 1}
    assert [(error.type, error.node_id, error.scope) for error in result.errors] == [
        ("ValueError", "bad", ()),
        ("WorkflowStalled", None, None),
    ]


async def test_pause_at_a_loop_back_edge_resumes_in_the_next_iteration() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def iterate(value: int) -> int:
        seen.append(value)
        if value == 0:
            entered.set()
            await release.wait()
        return value + 1

    def repeat(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def end(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "pause-loop",
            (
                Node("start", op),
                Node("head", Operator("iterate", iterate)),
                Node("exit", op),
            ),
            (
                Edge("enter", "start", "head"),
                Edge("back", "head", "head", repeat),
                Edge("exit", "head", "exit", end),
            ),
        ),
        input=0,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        pause = await request(invocation, invocation.pause(), "pausing")
        release.set()
    assert drive.result().status == pause.result() == "paused"
    assert seen == [0]
    assert (await invocation.run()).outputs == {"exit": 3}
    assert seen == [0, 1, 2]


async def test_cancel_discards_output_returned_during_operator_cleanup() -> None:
    started, published = asyncio.Event(), asyncio.Event()
    seen = []

    def publish(ctx: OutputBindingContext) -> None:
        published.set()

    async def work(value: int) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("returned after cancellation")
        return value

    def forbidden_binding(ctx: OutputBindingContext) -> None:
        seen.append("committed")

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "cancel-commit",
            (
                Node("start", op),
                Node("early", op, output_binding=publish),
                Node("late", Operator("work", work), output_binding=forbidden_binding),
            ),
            (Edge("early", "start", "early"), Edge("late", "start", "late")),
        ),
        input=4,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await started.wait()
        await published.wait()
        result = await invocation.cancel()
    assert result is drive.result()
    assert (result.status, result.outputs, result.errors) == (
        "cancelled",
        {"early": 4},
        (),
    )
    assert seen == ["returned after cancellation"]
