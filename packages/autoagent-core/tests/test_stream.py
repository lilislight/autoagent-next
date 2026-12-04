"""Iterator execution, stream contracts, and cancellation cleanup."""

import asyncio
import weakref
from collections.abc import AsyncIterator, Iterable
from typing import Any

import pytest
from pydantic import BaseModel

from autoagent.core import (
    AggregationContext,
    Map,
    Node,
    Operator,
    RetryPolicy,
    Runtime,
    Stream,
    StreamContext,
    ValueContract,
    Workflow,
    WorkflowCompiler,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


class Last:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


async def test_stream_iterable_factory_and_final_aggregation_contract() -> None:
    def produce(value: int) -> Iterable[int]:
        return [value, value + 1]

    def aggregate(ctx: AggregationContext) -> str:
        return str(sum(ctx.outputs))

    node = Operator("stream", produce)
    ir = WorkflowCompiler().compile(
        single(node, stream=Stream(Last()), map=Map(2, aggregate))
    )
    assert ir.nodes[0].unit_output_contract.annotation is int
    assert ir.nodes[0].output_contract.annotation is str
    assert (await Runtime().run(ir, input=[1, 2])).output == "5"


async def test_repeated_external_cancellation_waits_for_stream_cleanup() -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    proceed = asyncio.Event()
    closed = asyncio.Event()

    async def values(value: int) -> AsyncIterator[int]:
        try:
            yield value
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await proceed.wait()
            closed.set()

    task = asyncio.create_task(
        Runtime().run(
            single(Operator("stream", values), stream=Stream(Last()), map=Map(1)),
            input=[1],
        )
    )
    async with asyncio.timeout(2):
        await started.wait()
        task.cancel()
        await cleaning.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


class Chunk(BaseModel):
    number: int


async def test_map_of_streams_restores_contract_typed_chunks_and_outputs() -> None:
    chunk_contract = ValueContract(Chunk)
    output_contract = ValueContract(list[list[Chunk]])

    async def send(value: int) -> AsyncIterator[Chunk]:
        yield Chunk(number=value)
        await asyncio.sleep(0)
        yield Chunk(number=value + 1)

    class Collect:
        def initial(self, ctx: StreamContext) -> list[dict[str, int]]:
            return []

        def add(
            self, ctx: StreamContext, state: list[dict[str, int]], chunk: Chunk
        ) -> list[dict[str, int]]:
            state.append(chunk_contract.serialize(chunk))
            return state

        def finish(
            self, ctx: StreamContext, state: list[dict[str, int]]
        ) -> list[Chunk]:
            return [chunk_contract.deserialize(item) for item in state]

    result = await Runtime().run(
        single(Operator("send", send), map=Map(2), stream=Stream(Collect())),
        input=[4, 9],
    )
    assert result.status == "completed", result.error
    saved = output_contract.serialize(result.output)
    assert saved == [[{"number": 4}, {"number": 5}], [{"number": 9}, {"number": 10}]]
    assert output_contract.deserialize(saved) == result.output
    assert type(result.output[1][0]) is Chunk


async def test_reducer_result_still_rejects_runtime_objects() -> None:
    finished = []

    def produce(value: int) -> Iterable[int]:
        try:
            yield value
        finally:
            finished.append(True)

    class InvalidState(Last):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> Any:
            return asyncio.Event()

        def finish(self, ctx: StreamContext, state: Any) -> Any:
            return state

    result = await Runtime().run(
        single(Operator("produce", produce), stream=Stream(InvalidState())), input=1
    )
    assert result.status == "failed"
    assert result.error.phase == "output_contract"
    assert finished == [True]


class Accumulator(BaseModel):
    items: list[int]


async def test_retry_gets_fresh_dto_state_and_unchanged_mutable_input() -> None:
    attempts = []
    states = []
    chunk_views = []

    async def produce(value: list[int]) -> AsyncIterator[list[int]]:
        attempts.append(list(value))
        value.append(99)
        chunk = [value[0]]
        yield chunk
        chunk[0] += 1
        if len(attempts) == 1:
            raise ValueError("retry")
        yield chunk

    class Collect:
        def initial(self, ctx: StreamContext) -> Accumulator:
            state = Accumulator(items=[])
            states.append(state)
            return state

        def add(
            self, ctx: StreamContext, state: Accumulator, chunk: list[int]
        ) -> Accumulator:
            assert state is states[-1]
            with pytest.raises(TypeError):
                chunk[0] = -1
            chunk_views.append(chunk)
            state.items.append(chunk[0])
            return state

        def finish(self, ctx: StreamContext, state: Accumulator) -> list[int]:
            assert state is states[-1]
            return state.items

    original = [3]
    result = await Runtime().run(
        single(
            Operator("produce", produce), stream=Stream(Collect()), retry=RetryPolicy(2)
        ),
        input=original,
    )
    assert result.status == "completed", result.error
    assert attempts == [[3], [3]]
    assert states[0] is not states[1]
    assert [state.items for state in states] == [[3], [3, 4]]
    assert [list(chunk) for chunk in chunk_views] == [[3], [3], [4]]
    assert result.output == [3, 4]
    assert original == [3]


async def test_unretained_chunk_is_released_before_next_async_read() -> None:
    references = []

    async def send(value: int) -> AsyncIterator[Chunk]:
        yield Chunk(number=value)
        await asyncio.sleep(0)
        assert references[0]() is None
        yield Chunk(number=value + 1)

    class Remember(Last):
        def add(self, ctx: StreamContext, state: int, chunk: Chunk) -> int:
            references.append(weakref.ref(chunk))
            return chunk.number

    result = await Runtime().run(
        single(Operator("send", send), stream=Stream(Remember())), input=2
    )
    assert result.output == 3
