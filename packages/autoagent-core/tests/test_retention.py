"""Retention checks observe live payloads and loop state."""

import asyncio
import weakref
from collections.abc import Iterator
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    Edge,
    InputMappingContext,
    Map,
    Node,
    Operator,
    Runtime,
    Stream,
    StreamContext,
    Workflow,
)


async def test_output_is_retained_through_join_and_released_after_mapping() -> None:
    mapped = asyncio.Event()
    unblock = asyncio.Event()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    references = []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> dict[str, str]:
        return {"payload": "x" * 2_000_000}

    def remember(ctx: InputMappingContext) -> int:
        references.append(weakref.ref(ctx.incoming["produce-watch"]))
        return 0

    async def watch(value: int) -> int:
        first_started.set()
        await release_first.wait()
        assert references[0]() is not None
        return 1

    def reduce_payload(ctx: InputMappingContext) -> int:
        assert ctx.incoming["produce-join"] is references[0]()
        return len(ctx.incoming["produce-join"]["payload"])

    async def slow(value: int) -> int:
        mapped.set()
        await unblock.wait()
        return value

    noop = Operator("identity", identity)
    workflow = Workflow(
        "retention",
        (
            Node("enter", noop),
            Node("produce", Operator("produce", produce)),
            Node("watch", Operator("watch", watch), input_mapping=remember),
            Node("join", Operator("slow", slow), input_mapping=reduce_payload),
        ),
        (
            Edge("enter-produce", "enter", "produce"),
            Edge("produce-watch", "produce", "watch"),
            Edge("produce-join", "produce", "join"),
            Edge("watch-join", "watch", "join"),
        ),
    )
    task = asyncio.create_task(Runtime().run(workflow, input=0))
    try:
        async with asyncio.timeout(2):
            await first_started.wait()
            release_first.set()
            await mapped.wait()
            assert references[0]() is None
            unblock.set()
            assert (await task).output == 2_000_000
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


class Last:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


@pytest.mark.parametrize("aggregate_inputs", [False, True])
async def test_map_releases_each_input_at_its_last_consumer(
    aggregate_inputs: bool,
) -> None:
    refs = []

    def map_input(ctx: InputMappingContext) -> list[dict[str, str]]:
        return [{"large": "x" * 1_000_000}, {"last": "small"}]

    def generate(data: dict[str, str]) -> Iterator[int]:
        if "last" in data:
            assert (refs[0]() is not None) is aggregate_inputs
        yield len(data)

    class Remember(Last):
        def initial(self, ctx: StreamContext) -> int:
            if "large" in ctx.input:
                refs.append(weakref.ref(ctx.input))
            return 0

    def aggregate(ctx: AggregationContext) -> list[int]:
        assert ctx.inputs[0] is refs[0]()
        return list(ctx.outputs)

    result = await Runtime().run(
        single(
            Operator("stream", generate),
            input_mapping=map_input,
            stream=Stream(Remember()),
            map=Map(1, aggregate if aggregate_inputs else None),
        ),
        input=0,
    )
    assert result.status == "completed", result.error
    assert result.output == [1, 1]
    assert refs[0]() is None
