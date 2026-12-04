"""Operator policy, contract and cleanup behavior through the public entry point."""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator

import pytest
from pydantic import BaseModel

from autoagent.core import (
    AggregationContext,
    Edge,
    Map,
    Node,
    Operator,
    RetryPolicy,
    Runtime,
    Stream,
    StreamContext,
    TimeoutPolicy,
    UnitTimeoutError,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


class Payload(BaseModel):
    parts: list[dict[str, int]]


def single(node: Node) -> Workflow:
    return Workflow("single", (node,), ())


async def test_retry_attempts_are_isolated_for_pydantic_inputs() -> None:
    observations = []

    def update(value: Payload) -> Payload:
        observations.append(value.parts[0]["n"])
        value.parts[0]["n"] += 10
        if len(observations) == 1:
            raise ValueError("retry")
        return value

    node = Node(
        "work", Operator("update", update), retry=RetryPolicy(2, retry_on=(ValueError,))
    )
    original = Payload(parts=[{"n": 2}])
    result = await Runtime().run(single(node), input=original)
    assert result.status == "completed"
    assert result.output.parts == [{"n": 12}]
    assert observations == [2, 2]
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
        result = await Runtime().run(single(node), input=list(range(250)))
    assert result.output == [value * 2 for value in range(250)]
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
        result = await Runtime().run(single(node), input=[0, 1])
    assert retry_ready.is_set()
    assert result.output == [0, 1]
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
        result = await Runtime().run(single(node), input=[0, 1, 2])
    assert result.status == "failed"
    assert result.error.unit_index == 1
    assert seen == [0, 1]
    assert closed.is_set()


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
        result = await Runtime().run(workflow, input=1)
    assert result.status == "failed"
    assert result.error.node_id == "fail"
    assert closed.is_set()


async def test_empty_map_runs_aggregation_on_empty_results() -> None:
    def work(value: int) -> int:
        raise AssertionError("Empty Map may not call operators.")

    def aggregate(ctx: AggregationContext) -> list[int]:
        return [len(ctx.inputs), len(ctx.outputs)]

    runtime = Runtime()
    plain = Node("plain", Operator("work", work), map=Map(2))
    reduced = Node("aggregate", Operator("work", work), map=Map(2, aggregate))
    assert (await runtime.run(single(plain), input=[])).output == []
    assert (await runtime.run(single(reduced), input=[])).output == [0, 0]


class Sum:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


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
    result = await Runtime().run(single(node), input=4)
    assert result.output == 6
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
    result = await Runtime().run(single(node), input=2)
    assert result.status == "failed"
    assert result.error.type == "UnitTimeoutError"
    assert completed == [2]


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
    task = asyncio.create_task(Runtime().run(single(node), input=[0, 1, 2]))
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
    assert (await Runtime().run(workflow, input=8)).output == "8"


def test_unresolved_operator_types_fail_during_compilation() -> None:
    def work(value: "UnknownPayload") -> int:  # noqa: F821 - exercise forward-ref resolution
        return 0

    with pytest.raises(WorkflowCompileError, match="Cannot resolve callable signature"):
        WorkflowCompiler().compile(single(Node("work", Operator("work", work))))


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

    result = await Runtime().run(
        single(
            Node(
                "work",
                Operator("process", process),
                timeout=TimeoutPolicy(0.01),
                retry=RetryPolicy(2, retry_on=(UnitTimeoutError,)),
            )
        ),
        input=7,
    )
    assert (result.output, attempts) == (7, 2)


async def test_parallel_maps_with_matching_contracts_have_independent_units() -> None:
    def provide(value: int) -> list[Payload]:
        return [
            Payload(parts=[{"value": value}]),
            Payload(parts=[{"value": value + 1}]),
        ]

    async def update(value: Payload) -> int:
        await asyncio.sleep(0)
        value.parts[0]["value"] += 10
        return value.parts[0]["value"]

    workflow = Workflow(
        "parallel_maps",
        (
            Node("source", Operator("provide", provide)),
            Node("left", Operator("update", update), map=Map(2)),
            Node("right", Operator("update", update), map=Map(2)),
        ),
        (Edge("to_left", "source", "left"), Edge("to_right", "source", "right")),
    )
    result = await Runtime().run(workflow, input=5)
    assert result.status == "completed", result.error
    assert result.output == {"left": [15, 16], "right": [15, 16]}
