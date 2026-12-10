"""Operator policy, contract and cleanup behavior through the public entry point."""

import asyncio
import gc
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, cast

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    ContractError,
    Edge,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    Stream,
    StreamContext,
    TimeoutPolicy,
    UnitTimeoutError,
    Workflow,
    WorkflowCompiler,
)


def single(node: Node) -> Workflow:
    return Workflow("single", (node,), ())


@pytest.mark.parametrize(
    "failure_phase", ["operator", "operator_contract", "output_binding"]
)
async def test_final_node_failure_blocks_routing_and_preserves_retry_rules(
    failure_phase: str,
) -> None:
    calls = []
    bound = []

    async def unexpected_coro() -> int:
        return 1

    def work(value: int) -> int:
        calls.append(value)
        if failure_phase == "operator":
            raise ValueError("operator failed")
        return (
            cast(int, unexpected_coro())
            if failure_phase == "operator_contract"
            else value
        )

    def bind(ctx: OutputBindingContext) -> None:
        bound.append(ctx.output)
        raise ValueError("binding failed")

    node = Node(
        "work", Operator("work", work), output_binding=bind, retry=RetryPolicy(3)
    )

    def unexpected(ctx: ConditionContext) -> bool:
        pytest.fail("A Node failure cannot evaluate outgoing Conditions.")

    workflow = Workflow(
        "failed-node",
        (node, Node("end", Operator("end", work))),
        (Edge("after", "work", "end", unexpected),),
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    [error] = result.errors
    assert error.phase == failure_phase and error.edge_id is None
    assert calls == ([1, 1, 1] if failure_phase == "operator" else [1])
    if failure_phase == "operator_contract":
        assert result.errors[0].type == "ContractError"
        assert bound == []
    elif failure_phase == "output_binding":
        assert result.errors[0].type == "ValueError"
        assert bound == [1]
    else:
        assert error.type == "ValueError" and bound == []


async def test_retry_reuses_fixed_semantic_readonly_pydantic_input() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Payload(pydantic.BaseModel):
        parts: list[dict[str, int]]

    observations = []
    identities = []

    def update(value: Payload) -> Payload:
        observations.append(value.parts[0]["n"])
        identities.append(id(value))
        updated = Payload(parts=[{"n": value.parts[0]["n"] + 10}])
        if len(observations) == 1:
            raise ValueError("retry")
        return updated

    node = Node(
        "work", Operator("update", update), retry=RetryPolicy(2, retry_on=(ValueError,))
    )
    original = Payload(parts=[{"n": 2}])
    result = await Invocation(single(node), input=original).run()
    assert result.state.status == "completed"
    assert result.outputs["work"].parts == [{"n": 12}]
    assert observations == [2, 2]
    assert identities == [id(original), id(original)]
    assert original.parts == [{"n": 2}]


async def test_map_bounds_active_units_and_restores_input_order() -> None:
    active = peak = 0
    unblock = asyncio.Event()

    async def work(value: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        if active == 3:
            unblock.set()
        try:
            await unblock.wait()
            if value % 2 == 0:
                await asyncio.sleep(0)
            return value * 2
        finally:
            active -= 1

    node = Node("map", Operator("work", work), map=Map(3))
    async with asyncio.timeout(2):
        result = await Invocation(single(node), input=list(range(250))).run()
    assert result.outputs["map"] == [value * 2 for value in range(250)]
    assert active == 0
    assert peak == 3


async def test_map_retry_backoff_leaves_capacity_for_another_unit() -> None:
    seen = []
    retry_ready = asyncio.Event()

    async def work(value: int) -> int:
        seen.append(value)
        if seen == [0]:
            raise ValueError("retry")
        if value == 1:
            retry_ready.set()
        return value

    node = Node("map", Operator("work", work), map=Map(1), retry=RetryPolicy(2, 0.02))
    async with asyncio.timeout(2):
        result = await Invocation(single(node), input=[0, 1]).run()
    assert retry_ready.is_set()
    assert result.outputs["map"] == [0, 1]
    assert seen == [0, 1, 0]


async def test_map_failure_cancels_active_units_before_return() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()
    seen = []

    async def work(value: int) -> int:
        seen.append(value)
        if value == 0:
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()
        await started.wait()
        raise ValueError("terminal")

    node = Node("map", Operator("work", work), map=Map(2))
    async with asyncio.timeout(2):
        result = await Invocation(single(node), input=[0, 1, 2]).run()
    assert result.state.status == "failed"
    assert result.errors[0].unit_index == 1
    assert seen == [0, 1]
    assert closed.is_set()


async def test_failure_policy_triggers_only_when_retry_is_exhausted() -> None:
    started = asyncio.Event()
    cleaned = asyncio.Event()
    attempts = []

    async def peer(value: int) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return value

    async def fail(value: int) -> int:
        await started.wait()
        assert not cleaned.is_set()
        attempts.append(value)
        raise ValueError(f"attempt {len(attempts)}")

    def identity(value: int) -> int:
        return value

    workflow = Workflow(
        "exhausted-retry",
        (
            Node("start", Operator("identity", identity)),
            Node("bad", Operator("fail", fail), retry=RetryPolicy(3)),
            Node("peer", Operator("peer", peer)),
        ),
        (Edge("bad", "start", "bad"), Edge("peer", "start", "peer")),
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=5).run()
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].message) == ("bad", "attempt 3")
    assert attempts == [5, 5, 5]
    assert cleaned.is_set()


async def test_external_cancellation_during_failure_drain_cancels_the_remaining_task() -> (
    None
):
    started = asyncio.Event()
    failed = asyncio.Event()
    cleaned = asyncio.Event()

    async def peer(value: int) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        return value

    async def fail(value: int) -> int:
        await started.wait()
        failed.set()
        raise ValueError("drain")

    def identity(value: int) -> int:
        return value

    workflow = Workflow(
        "cancel-drain",
        (
            Node("start", Operator("identity", identity)),
            Node("bad", Operator("fail", fail)),
            Node("peer", Operator("peer", peer)),
        ),
        (Edge("bad", "start", "bad"), Edge("peer", "start", "peer")),
        failure_policy="continue_running_node",
    )
    task = asyncio.create_task(Invocation(workflow, input=1).run())
    async with asyncio.timeout(2):
        await failed.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cleaned.is_set()


async def test_terminal_node_failure_cancels_in_flight_sibling() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    def start(value: int) -> int:
        return value

    async def slow(value: int) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        return value

    async def fail(value: int) -> int:
        await started.wait()
        raise ValueError("terminal")

    workflow = Workflow(
        "fail-fast",
        (
            Node("start", Operator("start", start)),
            Node("slow", Operator("slow", slow)),
            Node("fail", Operator("fail", fail)),
        ),
        (Edge("slow", "start", "slow"), Edge("fail", "start", "fail")),
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert result.errors[0].node_id == "fail"
    assert closed.is_set()


async def test_empty_map_runs_aggregation_on_empty_results() -> None:
    def work(value: int) -> int:
        raise AssertionError("Empty Map may not call operators.")

    def aggregate(ctx: AggregationContext) -> list[int]:
        return [len(ctx.inputs), len(ctx.outputs)]

    plain = Node("plain", Operator("work", work), map=Map(2))
    reduced = Node("aggregate", Operator("work", work), map=Map(2, aggregate))
    assert (await Invocation(single(plain), input=[]).run()).outputs["plain"] == []
    assert (await Invocation(single(reduced), input=[]).run()).outputs["aggregate"] == [
        0,
        0,
    ]


async def test_map_entry_rejects_non_list_input() -> None:
    def work(value: int) -> int:
        raise AssertionError("Map must validate its input before calling operators.")

    with pytest.raises(ContractError, match="Map input must be a list"):
        await Invocation(
            single(Node("map", Operator("work", work), map=Map(1))), input={"value": 1}
        ).run()


async def test_map_reports_non_list_from_any_source_as_invalid_input() -> None:
    def source(value: int) -> Any:
        return {"value": value}

    def work(value: int) -> int:
        raise AssertionError("Map must validate its input before calling operators.")

    workflow = Workflow(
        "map-input",
        (
            Node("source", Operator("source", source)),
            Node("map", Operator("work", work), map=Map(1)),
        ),
        (Edge("transfer", "source", "map"),),
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert (
        result.errors[0].node_id,
        result.errors[0].phase,
        result.errors[0].type,
    ) == (
        "map",
        "input_contract",
        "ContractError",
    )
    assert result.errors[0].message == "Map input must be a list."


async def test_map_aggregation_failure_does_not_retry_units() -> None:
    calls = []
    aggregations = []

    def work(value: int) -> int:
        calls.append(value)
        return value * 2

    def aggregate(ctx: AggregationContext) -> int:
        aggregations.append(ctx.outputs)
        raise ValueError("aggregation failed")

    node = Node(
        "map", Operator("work", work), map=Map(1, aggregate), retry=RetryPolicy(3)
    )

    def unexpected(ctx: ConditionContext) -> bool:
        pytest.fail("A failed Map cannot evaluate outgoing Conditions.")

    result = await Invocation(
        Workflow(
            "failed-map",
            (node, Node("end", Operator("end", work))),
            (Edge("after", "map", "end", unexpected),),
        ),
        input=[1, 2],
    ).run()
    assert result.state.status == "failed"
    assert (result.errors[0].phase, result.errors[0].type) == (
        "aggregation",
        "ValueError",
    )
    assert calls == [1, 2]
    assert aggregations == [(2, 4)]
    assert result.errors[0].edge_id is None


@pytest.mark.parametrize("values", [[], [1, 2]])
async def test_map_settles_its_final_aggregate_before_condition(
    values: list[int],
) -> None:
    steps = []

    def work(value: int) -> int:
        steps.append(("unit", value))
        return value * 2

    def aggregate(ctx: AggregationContext) -> int:
        steps.append(("aggregate", ctx.outputs))
        return sum(ctx.outputs)

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        steps.append(("binding", ctx.output))
        return ContextPatch(set={"sum": ctx.output})

    def condition(ctx: ConditionContext) -> bool:
        occurrence = state.occurrences["map", ()]
        assert occurrence.status == "completed"
        assert ctx.output == ctx.context["sum"] == sum(values) * 2
        raise ValueError("map routing failed")

    workflow = Workflow(
        "map-settlement",
        (
            Node(
                "map",
                Operator("work", work),
                map=Map(1, aggregate),
                output_binding=bind,
            ),
            Node("end", Operator("end", work)),
        ),
        (Edge("after", "map", "end", condition),),
    )
    invocation = Invocation(workflow, input=values)
    state = invocation._state
    result = await invocation.run()
    assert result.state.status == "failed" and result.outputs == {}
    [error] = result.errors
    assert error.phase == "condition" and error.edge_id == "after"
    assert steps == [
        *(("unit", value) for value in values),
        ("aggregate", tuple(value * 2 for value in values)),
        ("binding", sum(values) * 2),
    ]


def deferred_hook(factory: Callable[[], Any]) -> Callable[[Any], Any]:
    return lambda ctx: factory()


@pytest.mark.parametrize(
    "phase", ["input_mapping", "output_binding", "condition", "aggregation"]
)
@pytest.mark.parametrize("kind", ["coroutine", "generator"])
async def test_sync_hook_rejects_deferred_return_without_runtime_warning(
    phase: str, kind: str, recwarn: pytest.WarningsRecorder
) -> None:
    async def coroutine() -> None:
        pass

    def generator() -> Iterator[None]:
        yield None

    def work(value: int) -> int:
        return value

    hook = deferred_hook(coroutine if kind == "coroutine" else generator)
    operator = Operator("work", work)
    input_value: int | list[int] = 1
    if phase == "condition":
        workflow = Workflow(
            "condition",
            (Node("source", operator), Node("target", operator)),
            (Edge("choose", "source", "target", hook),),
        )
    elif phase == "aggregation":
        hook.__annotations__["return"] = Any
        workflow = single(Node("map", operator, map=Map(1, hook)))
        input_value = [1]
    else:
        workflow = single(Node("work", operator, **{phase: hook}))

    result = await Invocation(workflow, input=input_value).run()
    gc.collect()
    assert result.state.status == "failed"
    assert (result.errors[0].phase, result.errors[0].type) == (phase, "ContractError")
    assert result.errors[0].edge_id == ("choose" if phase == "condition" else None)
    assert result.errors[0].message == "Workflow hooks must return synchronously."
    assert not any(issubclass(warning.category, RuntimeWarning) for warning in recwarn)


class Sum:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


async def test_map_stream_failure_cleans_units_while_independent_branch_continues() -> (
    None
):
    waiting = asyncio.Event()
    closed = asyncio.Event()
    opened_units = []
    cleaned_units = []
    executed = []

    async def stream(value: int) -> AsyncIterator[int]:
        opened_units.append(value)
        try:
            if value == 0:
                waiting.set()
                yield value
                await asyncio.Event().wait()
            else:
                await waiting.wait()
                raise ValueError("stream unit failed")
        finally:
            await asyncio.sleep(0)
            cleaned_units.append(value)
            if len(cleaned_units) == 2:
                closed.set()

    def start(value: int) -> list[int]:
        return [0, 1]

    async def peer(values: list[int]) -> int:
        await closed.wait()
        return len(values)

    def bad_tail(values: list[int]) -> int:
        executed.append("bad-tail")
        return len(values)

    def peer_tail(value: int) -> int:
        executed.append("peer-tail")
        return value

    workflow = Workflow(
        "map-stream-failure",
        (
            Node("start", Operator("start", start)),
            Node(
                "mapped", Operator("stream", stream), map=Map(2), stream=Stream(Sum())
            ),
            Node("peer", Operator("peer", peer)),
            Node("bad-tail", Operator("bad-tail", bad_tail)),
            Node("peer-tail", Operator("peer-tail", peer_tail)),
        ),
        (
            Edge("mapped", "start", "mapped"),
            Edge("peer", "start", "peer"),
            Edge("bad-tail", "mapped", "bad-tail"),
            Edge("peer-tail", "peer", "peer-tail"),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0).run()
    assert result.state.status == "failed"
    assert (
        result.errors[0].node_id,
        result.errors[0].unit_index,
        result.errors[0].message,
    ) == (
        "mapped",
        1,
        "stream unit failed",
    )
    assert sorted(opened_units) == sorted(cleaned_units) == [0, 1]
    assert executed == ["peer-tail"]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_stream_retry_restarts_reducer_and_closes_generators(
    asynchronous: bool,
) -> None:
    attempts = 0
    finalized = 0

    def sync_stream(value: int) -> Iterator[int]:
        nonlocal attempts, finalized
        attempts += 1
        try:
            yield value
            if attempts == 1:
                raise ValueError("retry after chunk")
            yield 2
        finally:
            finalized += 1

    async def async_stream(value: int) -> AsyncIterator[int]:
        for item in sync_stream(value):
            await asyncio.sleep(0)
            yield item

    handler = async_stream if asynchronous else sync_stream
    node = Node(
        "stream",
        Operator("handler", handler),
        stream=Stream(Sum()),
        retry=RetryPolicy(2),
    )
    result = await Invocation(single(node), input=4).run()
    assert result.outputs["stream"] == 6
    assert finalized == attempts == 2


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_timeout_discards_late_results_and_finishes_operator(
    asynchronous: bool,
) -> None:
    completed = []

    def sync_work(value: int) -> int:
        time.sleep(0.01)
        completed.append(value)
        return value

    async def async_work(value: int) -> int:
        try:
            await asyncio.Event().wait()
        finally:
            completed.append(value)
        return value

    node = Node(
        "work",
        Operator("work", async_work if asynchronous else sync_work),
        timeout=TimeoutPolicy(0.005),
    )
    result = await Invocation(single(node), input=2).run()
    assert result.state.status == "failed"
    assert (result.errors[0].phase, result.errors[0].type) == (
        "timeout",
        "UnitTimeoutError",
    )
    assert completed == [2]


async def test_operator_timeout_error_before_deadline_preserves_its_type() -> None:
    async def work(value: int) -> int:
        await asyncio.sleep(0)
        raise TimeoutError("operator reported its own timeout")

    node = Node("work", Operator("work", work), timeout=TimeoutPolicy(1))
    result = await Invocation(single(node), input=2).run()
    assert result.state.status == "failed"
    assert (result.errors[0].phase, result.errors[0].type) == (
        "operator",
        "TimeoutError",
    )
    assert result.errors[0].message == "operator reported its own timeout"


async def test_external_cancellation_closes_in_flight_map_streams() -> None:
    started = asyncio.Event()
    opened = []
    closed = []

    async def stream(value: int) -> AsyncIterator[int]:
        opened.append(value)
        if len(opened) == 2:
            started.set()
        try:
            yield value
            await asyncio.Event().wait()
        finally:
            closed.append(value)

    node = Node("map", Operator("work", stream), map=Map(2), stream=Stream(Sum()))
    task = asyncio.create_task(Invocation(single(node), input=[0, 1, 2]).run())
    async with asyncio.timeout(2):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sorted(closed) == sorted(opened) == [0, 1]


async def test_stream_final_contract_connects_to_downstream() -> None:
    def producer(value: int) -> Iterator[int]:
        yield value

    def consumer(value: int) -> str:
        return str(value)

    workflow = Workflow(
        "stream-chain",
        (
            Node("stream", Operator("produce", producer), stream=Stream(Sum())),
            Node("sink", Operator("consume", consumer)),
        ),
        (Edge("connect", "stream", "sink"),),
    )
    assert (await Invocation(workflow, input=8).run()).outputs["sink"] == "8"


async def test_unresolved_operator_types_compile_and_preserve_raw_metadata() -> None:
    def work(value: "UnknownPayload") -> int:  # noqa: F821 - exercise forward-ref metadata
        return len(value)

    ir = WorkflowCompiler().compile(single(Node("work", Operator("work", work))))
    assert ir.node("work").contract.input == "UnknownPayload"
    assert ir.node("work").contract.output is int
    result = await Invocation(ir, input="hello").run()
    assert result.outputs == {"work": 5}


@pytest.mark.parametrize("change_error", [False, True])
async def test_swallowed_timeout_is_retried_as_timeout(change_error: bool) -> None:
    attempts = 0

    async def process(value: int) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if change_error:
                    raise ValueError("hidden deadline") from None
                return -1
        return value

    result = await Invocation(
        single(
            Node(
                "work",
                Operator("process", process),
                timeout=TimeoutPolicy(0.01),
                retry=RetryPolicy(2, retry_on=(UnitTimeoutError,)),
            )
        ),
        input=7,
    ).run()
    assert (result.outputs["work"], attempts) == (7, 2)


async def test_parallel_maps_share_readonly_inputs_without_slot_interference() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Payload(pydantic.BaseModel):
        parts: list[dict[str, int]]

    created: list[Payload] = []

    def provide(value: int) -> list[Payload]:
        items = [
            Payload(parts=[{"value": value}]),
            Payload(parts=[{"value": value + 1}]),
        ]
        created.extend(items)
        return items

    seen: list[int] = []

    async def read(value: Payload) -> int:
        seen.append(id(value))
        await asyncio.sleep(0)
        return value.parts[0]["value"] + 10

    workflow = Workflow(
        "parallel_maps",
        (
            Node("source", Operator("provide", provide)),
            Node("left", Operator("read", read), map=Map(2)),
            Node("right", Operator("read", read), map=Map(2)),
        ),
        (Edge("to_left", "source", "left"), Edge("to_right", "source", "right")),
    )
    result = await Invocation(workflow, input=5).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == {"left": [15, 16], "right": [15, 16]}
    assert set(seen) == {id(created[0]), id(created[1])}
