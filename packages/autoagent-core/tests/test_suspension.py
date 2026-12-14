"""Operator suspension, batch responses and segment-level policy behavior."""

import asyncio
import weakref
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    ContractError,
    Edge,
    FailurePolicy,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    OperatorContract,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    UnitTimeoutError,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def echo(value: int) -> int:
    return value


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request={"value": value}, output=value)


def add(value: int, reply: int) -> int:
    return value + reply


def single(
    entry: Callable[..., Any], finish: Callable[..., Any] = add, **options: Any
) -> Workflow:
    return Workflow(
        "single",
        (
            Node(
                "exit",
                Operator("work", entry, continuations={"finish": finish}),
                **options,
            ),
        ),
        (),
    )


async def wait_until(predicate: Callable[[], bool]) -> None:
    while not predicate():
        await asyncio.sleep(0)


@dataclass
class Payload:
    values: list[int]


async def test_repeated_suspension_releases_stack_and_consumes_typed_values() -> None:
    local_references = []
    effects = []
    retained_api = []
    supplied = Payload(values=[6])
    req_start = {"kind": "start"}

    async def entry(value: Payload) -> Suspension:
        frame_local = Payload(values=[99])
        local_references.append(weakref.ref(frame_local))
        api = RuntimeAPI.current()
        retained_api.append(api)

        async def helper() -> Suspension:
            await asyncio.sleep(0)
            assert RuntimeAPI.current() is api
            return api.suspend(request=req_start, output=value)

        try:
            return await helper()
        finally:
            effects.append("entry-cleanup")

    def step(output: Payload, response: Payload | None) -> Payload | Suspension:
        assert RuntimeAPI.current() is not retained_api[0]
        with pytest.raises(ContractError, match="different operator segment"):
            retained_api[0].suspend(request=None, output=output)
        if response is None:
            return RuntimeAPI.current().suspend(
                request={"kind": "again"}, output=output
            )
        return Payload(values=output.values + response.values)

    def binding(ctx: OutputBindingContext) -> None:
        effects.append("binding")

    invocation = Invocation(single(entry, step, output_binding=binding), input=supplied)
    with pytest.raises(ContractError, match="active operator segment"):
        RuntimeAPI.current()
    first = await invocation.run()
    assert first.state.status == "suspended"
    assert first.outputs == {} and first.errors == ()
    assert effects == ["entry-cleanup"] and local_references[0]() is None
    key, info = next(iter(first.state.suspensions.items()))
    assert info.id == key and info.request is req_start
    with pytest.raises(TypeError):
        first.state.suspensions[key] = info

    second = await invocation.resume({key: None})
    assert second.state.status == "suspended" and second.outputs == {}
    [next_key] = second.state.suspensions
    assert next_key != key and key not in invocation.result.state.suspensions
    assert first.state.suspensions[key].request is req_start
    with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
        await invocation.resume({key: None})

    third = await invocation.resume({next_key: Payload(values=[3])})
    assert third is invocation.result and third.state.status == "completed"
    assert third.outputs == {"exit": Payload(values=[6, 3])}
    with pytest.raises(TypeError):
        third.outputs["exit"] = Payload(values=[])
    assert effects == ["entry-cleanup", "binding"]


async def test_api_rejects_tasks_that_inherit_the_active_context() -> None:
    permissions = []

    async def entry(value: int) -> Suspension:
        api = RuntimeAPI.current()

        async def child() -> None:
            with pytest.raises(ContractError, match="different operator segment"):
                RuntimeAPI.current()
            with pytest.raises(ContractError, match="different operator segment"):
                api.suspend(request=None, output=value)
            permissions.append("rejected")

        await asyncio.create_task(child())
        return api.suspend(request=value, output=value)

    invocation = Invocation(single(entry), input=1)
    result = await invocation.run()
    assert permissions == ["rejected"]
    assert result.state.status == "suspended"


async def test_constructed_control_value_does_not_register_until_returned() -> None:
    def entry(value: int) -> int | Suspension:
        RuntimeAPI.current().suspend(request={"hello": "ignore"}, output=value)
        return value

    workflow = Workflow(
        "unused-suspension", (Node("exit", Operator("entry", entry)),), ()
    )
    result = await Invocation(workflow, input=4).run()
    assert result.state.status == "completed"
    assert result.outputs == {"exit": 4} and result.state.suspensions == {}


@pytest.mark.parametrize(
    "invalid", ["unknown", "no-target", "no-continuation", "stale"]
)
async def test_invalid_returned_suspension_is_a_final_contract_error(
    invalid: str,
) -> None:
    api_result = []
    attempts = []

    def entry(value: int) -> int | Suspension:
        attempts.append(value)
        api = RuntimeAPI.current()
        if invalid == "stale" and api_result:
            return api_result[0]
        candidate = api.suspend(
            request=value,
            output=value,
            continuation="unknown" if invalid == "unknown" else None,
        )
        api_result.append(candidate)
        return value if invalid == "stale" else candidate

    continuations = {"finish": add}
    if invalid == "no-target":
        continuations["other"] = add
    elif invalid == "no-continuation":
        continuations.clear()
    workflow = Workflow(
        "invalid-control",
        (
            Node(
                "exit",
                Operator("work", entry, continuations=continuations),
                retry=RetryPolicy(3),
            ),
        ),
        (),
    )
    if invalid == "stale":
        assert (await Invocation(workflow, input=2).run()).outputs == {"exit": 2}
        attempts.clear()
    invocation = Invocation(workflow, input=1)
    result = await invocation.run()
    assert result.state.status == "failed" and result.state.suspensions == {}
    assert [error.phase for error in result.errors] == ["suspension_contract"]
    assert attempts == [1]


def test_compiler_requires_two_positional_continuation_parameters_and_combines_metadata() -> (
    None
):
    def wrong_count(value: int) -> int:
        return value

    def unannotated(value, response):
        return response

    def different_return(value: int, response: int) -> str:
        return str(value + response)

    with pytest.raises(WorkflowCompileError, match="Continuation 'finish'"):
        WorkflowCompiler().compile(single(ask, wrong_count))

    ir_unannotated = WorkflowCompiler().compile(single(ask, unannotated))
    assert ir_unannotated.node("exit").continuations["finish"].inputs == (Any, Any)

    op = Operator("work", ask, continuations={"a": add, "b": different_return})
    workflow = Workflow("inference", (Node("exit", op),), ())
    ir = WorkflowCompiler().compile(workflow)
    assert ir.node("exit").output_type == (int | str)


async def test_explicit_final_contract_accepts_narrower_named_results() -> None:
    def text(value: int, response: int) -> str:
        return str(value + response)

    def entry(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            request="text", output=value, continuation="text"
        )

    op = Operator(
        "multi",
        entry,
        OperatorContract(int, int | str),
        {"number": add, "text": text},
    )
    inv = Invocation(Workflow("explicit", (Node("exit", op),), ()), input=2)
    initial = await inv.run()
    [key] = initial.state.suspensions
    assert (await inv.resume({key: 7})).outputs == {"exit": "9"}


async def test_map_batch_is_atomic_releases_slots_and_keeps_inputs_in_order() -> None:
    starts, finishes, aggregated, mapping_calls = [], [], [], []
    active = peak = 0

    async def entry(value: int) -> Suspension:
        nonlocal active, peak
        starts.append(value)
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return RuntimeAPI.current().suspend(request=value, output=value)
        finally:
            active -= 1

    async def finish(value: int, response: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            finishes.append(value)
            return value + response
        finally:
            active -= 1

    def mapping(ctx: InputMappingContext) -> list[int]:
        mapping_calls.append(ctx.invocation_input)
        return [1, 2, 3, 4, 5]

    def aggregate(ctx: AggregationContext) -> list[int]:
        aggregated.append(tuple(ctx.inputs))
        return list(ctx.outputs)

    invocation = Invocation(
        single(entry, finish, map=Map(2, aggregate), input_mapping=mapping), input=99
    )
    first = await invocation.run()
    assert first.state.status == "suspended" and len(first.state.suspensions) == 5
    assert sorted(starts) == [1, 2, 3, 4, 5] and active == 0 and peak == 2
    ids = {info.request: key for key, info in first.state.suspensions.items()}
    awaitables = [
        invocation.resume({}),
        invocation.resume({ids[1]: 10, "absent": 20}),
    ]
    for invalid in awaitables:
        with pytest.raises(InvocationControlError):
            await invalid
        assert invocation.result.state.status == "suspended"
        assert invocation.result.state.suspensions == first.state.suspensions
    assert finishes == []
    second = await invocation.resume({ids[3]: 30, ids[1]: 10})
    assert second.state.status == "suspended"
    assert set(second.state.suspensions) == {ids[2], ids[4], ids[5]}
    assert sorted(finishes) == [1, 3] and aggregated == []
    assert second.outputs == {} and len(first.state.suspensions) == 5
    last = await invocation.resume({ids[5]: 50, ids[2]: 20, ids[4]: 40})
    assert last.state.status == "completed"
    assert last.outputs == {"exit": [11, 22, 33, 44, 55]}
    assert aggregated == [(1, 2, 3, 4, 5)] and mapping_calls == [99]
    assert sorted(finishes) == [1, 2, 3, 4, 5] and active == 0 and peak == 2


@pytest.mark.parametrize("stop", ["finish", "pause", "cancel"])
async def test_running_resume_shares_boundary_and_accepted_batch_survives_waiter(
    stop: str,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    continued = []

    async def hold(value: int) -> int:
        started.set()
        await release.wait()
        return value * 10

    def finish(value: int, response: int) -> int:
        continued.append(value)
        return value + response

    operator = Operator("resumable", ask, continuations={"finish": finish})
    invocation = Invocation(
        Workflow(
            "running-resume",
            (
                Node("start", Operator("echo", echo)),
                Node("b", operator),
                Node("a", operator),
                Node("hold", Operator("hold", hold)),
            ),
            (
                Edge("a", "start", "a"),
                Edge("b", "start", "b"),
                Edge("hold", "start", "hold"),
            ),
        ),
        input=2,
    )
    live = invocation.result
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await started.wait()
        await wait_until(lambda: len(live.state.suspensions) == 2)
        assert live.state.status == "running"
        [first, second] = live.state.suspensions
        lost = asyncio.create_task(invocation.resume({first: 10}))
        await wait_until(lambda: first not in live.state.suspensions)
        lost.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lost
        with pytest.raises(InvocationControlError, match="Unknown suspension ID"):
            await invocation.resume({first: 10})
        observe = asyncio.create_task(invocation.resume({second: 20}))
        await wait_until(lambda: not live.state.suspensions and len(live.outputs) == 2)
        assert live.outputs == {"a": 12, "b": 22}
        assert tuple(live.outputs) == ("b", "a")
        assert not observe.done() and not drive.done()
        control = None
        if stop == "pause":
            control = asyncio.create_task(invocation.pause())
            await wait_until(lambda: live.state.status == "pausing")
        elif stop == "cancel":
            control = asyncio.create_task(invocation.cancel())
        release.set()
        boundary = await observe
        assert await drive is boundary
        if control is not None:
            assert await control is boundary
    expected = {"a": 12, "b": 22}
    if stop != "cancel":
        expected["hold"] = 20
    assert boundary.outputs == expected
    assert boundary.state.status == ("cancelled" if stop == "cancel" else "completed")
    assert continued == [2, 2]


async def test_pause_of_suspended_then_run_and_resume_preserves_requests() -> None:
    inv = Invocation(single(ask), input=8)
    suspended = await inv.run()
    [key] = suspended.state.suspensions
    still_suspended = await inv.run()
    assert still_suspended is not suspended
    assert still_suspended.state.status == "suspended"
    assert still_suspended.state.suspensions == suspended.state.suspensions
    paused = await inv.pause()
    assert paused.state.status == "paused" and key in paused.state.suspensions
    assert (await inv.run()).state.status == "suspended"
    await inv.pause()
    assert (await inv.resume({key: 1})).outputs == {"exit": 9}


@pytest.mark.parametrize("first_result", ["suspend", "retry", "return"])
async def test_pause_stops_map_admission_at_its_current_segment(
    first_result: str,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def entry(value: int) -> int | Suspension:
        calls.append(value)
        if calls == [1]:
            started.set()
            await release.wait()
            if first_result == "retry":
                raise ValueError("try it again")
            if first_result == "suspend":
                return RuntimeAPI.current().suspend(request="reply", output=value)
        return value

    invocation = Invocation(
        single(entry, map=Map(1), retry=RetryPolicy(2, backoff_seconds=0.03)),
        input=[1, 2],
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await started.wait()
        pause = asyncio.create_task(invocation.pause())
        await wait_until(lambda: invocation.result.state.status == "pausing")
        release.set()
        boundary = await pause
        assert await drive is boundary and boundary.state.status == "paused"
        assert calls == [1] and boundary.outputs == {} and boundary.errors == ()
        if first_result == "suspend":
            [key] = boundary.state.suspensions
            assert (await invocation.resume({key: 5})).outputs == {"exit": [6, 2]}
            assert calls == [1, 2]
        else:
            if first_result == "retry":
                await asyncio.sleep(0.05)
                assert calls == [1]
            assert (await invocation.run()).outputs == {"exit": [1, 2]}
            assert calls == ([1, 1, 2] if first_result == "retry" else [1, 2])


@pytest.mark.parametrize("native", [False, True], ids=["explicit", "native"])
async def test_cancelling_resume_owner_invalidates_other_suspensions(
    native: bool,
) -> None:
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def finish(value: int, response: int) -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    inv = Invocation(single(ask, finish, map=Map(2)), input=[1, 2])
    initial = await inv.run()
    first, second = initial.state.suspensions
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.resume({first: 5}))
        await entered.wait()
        assert tuple(inv.result.state.suspensions) == (second,)
        if native:
            drive.cancel()
            with pytest.raises(asyncio.CancelledError):
                await drive
        else:
            assert await inv.cancel() is await drive
    assert cleaned.is_set()
    assert inv.result.state.status == "cancelled"
    assert inv.result.state.suspensions == {} and inv.result.outputs == {}
    assert set(initial.state.suspensions) == {first, second}


@pytest.mark.parametrize("response_only", [False, True], ids=["resume", "respond"])
async def test_retry_after_continuation_failure_restarts_entry_with_original_input(
    response_only: bool,
) -> None:
    calls = []

    def entry(value: list[int]) -> Suspension:
        calls.append(value[:])
        return RuntimeAPI.current().suspend(
            request=len(calls), output=[*value, len(calls)]
        )

    def finish(value: list[int], response: int) -> int:
        if value[-1] == 1:
            raise ValueError("retry the whole attempt")
        return sum(value) + response

    inv = Invocation(single(entry, finish, retry=RetryPolicy(2)), input=[10])
    first = await inv.run()
    batch = {next(iter(first.state.suspensions)): 99}
    if response_only:
        inv.respond(batch)
        assert calls == [[10]]
        second = await inv.run()
    else:
        second = await inv.resume(batch)
    assert second.state.status == "suspended" and second.errors == ()
    assert [info.request for info in second.state.suspensions.values()] == [2]
    result = await inv.resume({next(iter(second.state.suspensions)): 3})
    assert calls == [[10], [10]] and result.outputs == {"exit": 15}


@pytest.mark.parametrize(
    "over_budget", [False, True], ids=["wait-excluded", "cumulative-timeout"]
)
@pytest.mark.parametrize("response_only", [False, True], ids=["resume", "respond"])
async def test_timeout_counts_active_segments_and_excludes_external_wait(
    over_budget: bool,
    response_only: bool,
) -> None:
    async def entry(value: int) -> Suspension:
        await asyncio.sleep(0.075 if over_budget else 0.001)
        return RuntimeAPI.current().suspend(request=None, output=value)

    async def finish(value: int, response: int) -> int:
        await asyncio.sleep(0.075 if over_budget else 0.001)
        return value + response

    inv = Invocation(single(entry, finish, timeout=TimeoutPolicy(0.12)), input=7)
    first = await inv.run()
    assert first.state.status == "suspended"
    batch = {next(iter(first.state.suspensions)): 4}
    if response_only:
        inv.respond(batch)
        assert inv.result.state.suspensions == {}
    await asyncio.sleep(0.14)
    result = await inv.run() if response_only else await inv.resume(batch)
    if over_budget:
        assert result.state.status == "failed"
        assert [(err.phase, err.type) for err in result.errors] == [
            ("timeout", UnitTimeoutError.__name__)
        ]
    else:
        assert result.outputs == {"exit": 11}


@pytest.mark.parametrize("response_only", [False, True], ids=["resume", "respond"])
@pytest.mark.parametrize("edge_failure", [False, True])
async def test_streaming_continuation_reuses_original_input_and_context(
    response_only: bool,
    edge_failure: bool,
) -> None:
    contexts = []

    async def chunks(value: int, response: int) -> AsyncIterator[int]:
        for item in (value, response):
            await asyncio.sleep(0)
            yield item

    class Reduce:
        def initial(self, ctx: StreamContext) -> int:
            contexts.append((ctx.input, ctx.context["prefix"]))
            return ctx.context["prefix"]

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    def entry(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="stream", output=value * 2)

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"reduced": ctx.output})

    def fail_route(ctx: ConditionContext) -> bool:
        assert state.occurrences["exit", ()].status == "completed"
        assert ctx.context["reduced"] == ctx.output == 17
        raise ValueError("stream routing failed")

    workflow = single(entry, chunks, stream=Stream(Reduce()), output_binding=bind)
    if edge_failure:
        workflow = Workflow(
            workflow.id,
            (*workflow.nodes, Node("tail", Operator("tail", echo))),
            (Edge("after-stream", "exit", "tail", fail_route),),
        )
    inv = Invocation(workflow, input=3, context={"prefix": 7})
    state = inv._state
    first = await inv.run()
    assert contexts == []
    batch = {next(iter(first.state.suspensions)): 4}
    if response_only:
        inv.respond(batch)
        assert contexts == []
        result = await inv.run()
    else:
        result = await inv.resume(batch)
    assert contexts == [(3, 7)]
    if edge_failure:
        assert result.state.status == "failed" and result.outputs == {}
        [error] = result.errors
        assert (error.node_id, error.phase, error.edge_id) == (
            "exit",
            "condition",
            "after-stream",
        )
    else:
        assert result.outputs == {"exit": 17}


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
@pytest.mark.parametrize("edge_failure", [False, True])
async def test_failure_policy_keeps_only_legal_suspended_work(
    policy: FailurePolicy,
    edge_failure: bool,
) -> None:
    checked, released = asyncio.Event(), asyncio.Event()
    routed, bound = [], []

    async def fail(value: int) -> int:
        checked.set()
        await released.wait()
        if edge_failure:
            return value
        raise ValueError("failed branch")

    def fail_route(ctx: ConditionContext) -> bool:
        raise ValueError("failed branch")

    def bind(ctx: OutputBindingContext) -> None:
        bound.append(ctx.output)

    def successor(value: int) -> int:
        routed.append(value)
        return value

    op = Operator("echo", echo)
    waiting = Operator("ask", ask, continuations={"finish": add})
    inv = Invocation(
        Workflow(
            "policy",
            (
                Node("start", op),
                Node("bad", Operator("fail", fail)),
                Node("wait", waiting, output_binding=bind),
                Node("exit", Operator("tail", successor)),
                Node("blocked", op),
            ),
            (
                Edge("bad", "start", "bad"),
                Edge("wait", "start", "wait"),
                Edge("tail", "wait", "exit"),
                Edge("blocked", "bad", "blocked", fail_route if edge_failure else None),
            ),
            failure_policy=policy,
        ),
        input=2,
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await checked.wait()
        await wait_until(lambda: len(inv.result.state.suspensions) == 1)
        [key] = inv.result.state.suspensions
        released.set()
        result = await drive
    assert [error.message for error in result.errors] == ["failed branch"]
    assert result.errors[0].edge_id == ("blocked" if edge_failure else None)
    if policy == "fail_fast":
        assert result.state.status == "failed" and result.state.suspensions == {}
        assert bound == routed == []
    else:
        assert result.state.status == "suspended" and result.outputs == {}
        paused = await inv.pause()
        assert paused.errors == result.errors and key in paused.state.suspensions
        final = await inv.resume({key: 8})
        assert final.state.status == "failed" and final.errors == result.errors
        assert bound == [10]
        assert routed == ([10] if policy == "continue_running_branch" else [])


async def test_retry_deadline_elapses_while_a_drive_is_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import perf_counter_ns

    from autoagent.core.runtime import runtime

    now = perf_counter_ns()
    monkeypatch.setattr(runtime, "perf_counter_ns", lambda: now)
    entered, release = asyncio.Event(), asyncio.Event()
    times = []

    async def attempt(value: int) -> int:
        times.append(now)
        if len(times) == 1:
            entered.set()
            await release.wait()
            raise LookupError("retry")
        return value

    inv = Invocation(
        single(attempt, retry=RetryPolicy(2, backoff_seconds=60.0)), input=1
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        pause = asyncio.create_task(inv.pause())
        await wait_until(lambda: inv.result.state.status == "pausing")
        release.set()
        assert (await pause).state.status == "paused"
        assert await drive is pause.result()

    now += 61_000_000_000
    async with asyncio.timeout(2):
        result = await inv.run()
    assert result.outputs == {"exit": 1}
    assert len(times) == 2 and times[1] - times[0] == 61_000_000_000


async def test_pause_preserves_an_accepted_response_before_its_segment_starts() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    continuations = []

    async def hold(value: int) -> int:
        entered.set()
        await release.wait()
        return value

    def finish(value: int, reply: int) -> int:
        continuations.append(value)
        return value + reply

    request = Operator("ask", ask, continuations={"finish": finish})
    inv = Invocation(
        Workflow(
            "response-ready-pause",
            (
                Node("start", Operator("echo", echo)),
                Node("hold", Operator("hold", hold)),
                Node("ask", request, map=Map(1), input_mapping=map_input),
            ),
            (Edge("hold", "start", "hold"), Edge("ask", "start", "ask")),
        ),
        input=7,
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(inv.run())
        await entered.wait()
        await wait_until(lambda: len(inv.result.state.suspensions) == 1)
        [key] = inv.result.state.suspensions
        reply = asyncio.create_task(inv.resume({key: 3}))
        pause = asyncio.create_task(inv.pause())
        await wait_until(lambda: inv.result.state.status == "pausing")
        assert continuations == [] and inv.result.state.suspensions == {}
        release.set()
        paused = await pause
        assert await reply is await drive is paused
    assert paused.state.status == "paused" and paused.outputs == {"hold": 7}
    assert (await inv.run()).outputs == {"hold": 7, "ask": [10]}
    assert paused.outputs == {"hold": 7} and continuations == [7]


def map_input(ctx: InputMappingContext) -> list[int]:
    return [ctx.incoming["ask"]]


@pytest.mark.parametrize(
    "suspend", [False, True], ids=["final-output", "suspension-output"]
)
async def test_final_acceptance_and_settlement_do_not_spend_attempt_budget(
    suspend: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import perf_counter_ns

    from autoagent.core.executor import unit

    start = perf_counter_ns()
    accept_suspension = unit._accept_suspension
    offset = 0
    accepted = []

    def slow_accept(node, api, result, remaining):
        nonlocal offset
        accepted.append(result._output)
        offset += 20
        return accept_suspension(node, api, result, remaining)

    def slow_binding(ctx: OutputBindingContext) -> None:
        nonlocal offset
        accepted.append(ctx.output)
        offset += 20

    def entry(value: int) -> int | Suspension:
        nonlocal offset
        offset += 2
        if suspend:
            return RuntimeAPI.current().suspend(request="first", output=71)
        return 71

    def resume(value: int, response: int) -> int | Suspension:
        nonlocal offset
        if value == 71:
            offset += 3
            return RuntimeAPI.current().suspend(request="second", output=72)
        offset += 4
        return 73

    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * 1_000_000_000)
    monkeypatch.setattr(unit, "_accept_suspension", slow_accept)
    invocation = Invocation(
        single(entry, resume, timeout=TimeoutPolicy(10), output_binding=slow_binding),
        input=1,
    )
    result = await invocation.run()
    if suspend:
        assert result.state.status == "suspended"
        assert (await invocation.pause()).state.status == "paused"
        offset += 100
        result = await invocation.run()
        for request in ("first", "second"):
            assert result.state.status == "suspended"
            [(key, info)] = result.state.suspensions.items()
            assert info.request == request
            result = await invocation.resume({key: 91})
        assert accepted == [71, 72, 73]
        assert result.outputs == {"exit": 73}
    else:
        assert accepted == [71]
        assert result.outputs == {"exit": 71}
    assert result.state.status == "completed" and result.errors == ()


@pytest.mark.parametrize("retry_on", [ValueError, UnitTimeoutError])
async def test_late_continuation_failure_uses_remaining_attempt_budget(
    retry_on: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import perf_counter_ns

    from autoagent.core.executor import unit

    start = perf_counter_ns()
    offset = 0
    entries, responses = [], []

    def entry(value: int) -> Suspension:
        nonlocal offset
        entries.append(value)
        offset += 6
        return RuntimeAPI.current().suspend(request=value, output=value)

    def resume(value: int, response: int) -> int:
        nonlocal offset
        responses.append(response)
        if len(responses) == 1:
            offset += 5
            raise ValueError("after the remaining budget")
        return value + response

    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * 1_000_000_000)
    invocation = Invocation(
        single(
            entry,
            resume,
            timeout=TimeoutPolicy(10),
            retry=RetryPolicy(2, retry_on=(retry_on,)),
        ),
        input=1,
    )
    first = await invocation.run()
    [first_id] = first.state.suspensions
    result = await invocation.resume({first_id: 2})
    if retry_on is UnitTimeoutError:
        assert result.state.status == "suspended" and result.errors == ()
        [second_id] = result.state.suspensions
        assert second_id != first_id and entries == [1, 1]
        assert (await invocation.resume({second_id: 3})).outputs == {"exit": 4}
    else:
        assert result.state.status == "failed" and entries == [1]
        assert [(err.phase, err.type) for err in result.errors] == [
            ("timeout", "UnitTimeoutError")
        ]


async def test_active_segment_can_exhaust_its_budget_during_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import perf_counter_ns

    from autoagent.core.executor import unit

    entered, release = asyncio.Event(), asyncio.Event()
    start = perf_counter_ns()
    offset = 0

    async def entry(value: int) -> int:
        nonlocal offset
        entered.set()
        await release.wait()
        offset += 20
        return value

    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * 1_000_000_000)
    invocation = Invocation(single(entry, timeout=TimeoutPolicy(10)), input=1)
    async with asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        pause = tasks.create_task(invocation.pause())
        await wait_until(lambda: invocation.result.state.status == "pausing")
        release.set()
    assert (result := drive.result()) is pause.result()
    assert result.state.status == "failed" and result.outputs == {}
    assert [err.phase for err in result.errors] == ["timeout"]


@pytest.mark.parametrize(
    "use_continuation", [False, True], ids=["entry-stream", "continuation-stream"]
)
async def test_stream_runtime_api_error_is_not_retried_even_after_deadline(
    use_continuation: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import perf_counter_ns

    from autoagent.core.executor import unit

    start = perf_counter_ns()
    offset = 0
    calls = []

    async def chunks(value: int) -> AsyncIterator[int]:
        nonlocal offset
        calls.append("stream")
        yield value
        offset += 20
        RuntimeAPI.current().suspend(request=None, output=value)

    async def continued(value: int, response: int) -> AsyncIterator[int]:
        async for chunk in chunks(value):
            yield chunk

    def entry(value: int) -> Suspension:
        calls.append("entry")
        return ask(value)

    class Last:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * 1_000_000_000)
    operator = (
        Operator("continued", entry, continuations={"stream": continued})
        if use_continuation
        else Operator("stream", chunks)
    )
    workflow = Workflow(
        "stream-api",
        (
            Node(
                "exit",
                operator,
                retry=RetryPolicy(3),
                timeout=TimeoutPolicy(10),
                stream=Stream(Last()),
            ),
        ),
        (),
    )
    invocation = Invocation(workflow, input=1)
    result = await invocation.run()
    if use_continuation:
        assert result.state.status == "suspended"
        [key] = result.state.suspensions
        result = await invocation.resume({key: 2})
    assert result.state.status == "failed" and result.state.suspensions == {}
    assert [error.phase for error in result.errors] == ["suspension_contract"]
    assert calls == (["entry", "stream"] if use_continuation else ["stream"])


@pytest.mark.parametrize("source", ["stale", "child", "business"])
async def test_retry_distinguishes_runtime_api_error_from_user_contract_error(
    source: str,
) -> None:
    saved, attempts = [], []

    def remember(value: int) -> int:
        saved.append(RuntimeAPI.current())
        return value

    await Invocation(single(remember), input=1).run()

    async def work(value: int) -> int:
        attempts.append(value)
        if source == "stale":
            saved[0].suspend(request=None, output=value)
        elif source == "child":

            async def child() -> None:
                RuntimeAPI.current()

            await asyncio.create_task(child())
        elif len(attempts) == 1:
            raise ContractError("ordinary business error")
        return value

    result = await Invocation(single(work, retry=RetryPolicy(3)), input=1).run()
    if source == "business":
        assert attempts == [1, 1] and result.outputs == {"exit": 1}
    else:
        assert attempts == [1] and result.state.status == "failed"
        assert [error.phase for error in result.errors] == ["suspension_contract"]


async def test_pause_cancels_the_timer_and_preserves_remaining_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from autoagent.core.runtime import runtime

    event_loop = asyncio.get_running_loop()
    call_later = event_loop.call_later
    now = time.perf_counter_ns()
    attempts, timers = [], []

    def track_retry(delay, callback, *args, **kwargs):
        handle = call_later(delay, callback, *args, **kwargs)
        if delay > 10:
            timers.append((delay, handle, callback))
        return handle

    def entry(value: int) -> int:
        attempts.append(value)
        if len(attempts) == 1:
            raise ValueError("backoff")
        return value

    monkeypatch.setattr(time, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(runtime, "perf_counter_ns", lambda: now)
    monkeypatch.setattr(event_loop, "call_later", track_retry)
    invocation = Invocation(
        single(entry, retry=RetryPolicy(2, backoff_seconds=60)), input=3
    )
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await wait_until(lambda: len(timers) == 1)
        assert (await invocation.pause()).state.status == "paused"
        assert (await drive).state.status == "paused"
    delay, handle, _ = timers[0]
    assert delay == 60 and handle.cancelled() and attempts == [3]

    now += 30_000_000_000
    async with asyncio.timeout(2):
        drive = asyncio.create_task(invocation.run())
        await wait_until(lambda: len(timers) == 2)
        delay, _, wake = timers[1]
        assert delay == 30 and attempts == [3]
    now += 31_000_000_000
    event_loop.call_soon(wake)
    assert (await asyncio.wait_for(drive, timeout=2)).outputs == {"exit": 3}
    assert attempts == [3, 3]


async def test_explicit_contract_allows_continuation_to_suspend_repeatedly() -> None:
    def suspend(value: int, response: int) -> Suspension:
        return ask(value + response)

    operator = Operator(
        "wait",
        ask,
        OperatorContract(int, int),
        {"again": suspend},
    )
    invocation = Invocation(Workflow("wait", (Node("exit", operator),), ()), input=1)
    result = await invocation.run()
    for value in (1, 2, 3):
        assert result.state.status == "suspended"
        [(key, info)] = result.state.suspensions.items()
        assert info.request == {"value": value}
        result = await invocation.resume({key: 1})
    assert (await invocation.cancel()).state.status == "cancelled"


async def test_reused_map_slot_gives_each_unit_a_fresh_runtime_capability() -> None:
    capabilities, owners = [], []

    def work(value: int) -> int:
        owners.append(asyncio.current_task())
        capability = RuntimeAPI.current()
        assert RuntimeAPI.current() is capability
        if capabilities:
            with pytest.raises(ContractError, match="different operator segment"):
                capabilities[0].suspend(request=None, output=value)
        capabilities.append(capability)
        return value

    result = await Invocation(single(work, map=Map(1)), input=[1, 2]).run()
    assert result.outputs == {"exit": [1, 2]} and result.errors == ()
    assert owners[0] is owners[1] and capabilities[0] is not capabilities[1]


@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
async def test_map_orders_fresh_retried_and_resumed_units(timed: bool) -> None:
    calls = []

    async def entry(value: int) -> int | Suspension:
        calls.append(value)
        if value == 1:
            return ask(value)
        if value == 2 and calls.count(2) == 1:
            raise ValueError("try again")
        await asyncio.sleep(0)
        return value

    inv = Invocation(
        single(
            entry,
            map=Map(2),
            retry=RetryPolicy(2, backoff_seconds=0.005),
            timeout=TimeoutPolicy(2) if timed else None,
        ),
        input=[0, 1, 2, 3],
    )
    initial = await inv.run()
    assert initial.state.status == "suspended" and not initial.errors
    assert sorted(calls) == [0, 1, 2, 2, 3]
    [key] = initial.state.suspensions
    result = await inv.resume({key: 10})
    assert result.state.status == "completed" and not result.errors
    assert result.outputs == {"exit": [0, 11, 2, 3]}
    assert sorted(calls) == [0, 1, 2, 2, 3]
