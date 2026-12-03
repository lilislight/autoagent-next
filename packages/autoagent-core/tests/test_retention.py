"""Retention checks observe live payloads and loop state."""

import asyncio
import weakref

from autoagent.core import (
    Edge,
    InputMappingContext,
    Node,
    Operator,
    Runtime,
    Workflow,
    WorkflowCompiler,
)
from autoagent.core.runtime.state import InvocationState
from autoagent.core.scheduler import loop

from .test_loops import self_loop


async def test_output_is_retained_through_join_and_released_after_mapping() -> None:
    mapped = asyncio.Event()
    unblock = asyncio.Event()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    references = []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> dict[str, bytes]:
        return {"bytes": b"x" * 2_000_000}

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
        return len(ctx.incoming["produce-join"]["bytes"])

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


def test_closed_loop_iterations_release_scheduling_state() -> None:
    ir = WorkflowCompiler().compile(self_loop(10_000))
    state = InvocationState(ir, "start", 0, {})
    state.apply(loop.initialize(ir, state))
    value = 0
    while state.ready:
        key = state.ready.popleft()
        occurrence = state.occurrences[key]
        occurrence.status = "running"
        state.consume_inputs(occurrence)
        choices = set()
        if occurrence.node_id == "start":
            choices = {"start"}
        elif occurrence.node_id == "step":
            value += 1
            choices = {"repeat" if value < 10_000 else "exit"}
        state.complete(occurrence, value, loop.complete(ir, state, key, choices))
        assert len(state.occurrences) <= 2
        assert len(state.resolutions) <= 1
        assert len(state.boundaries) <= 1
        assert len(state.by_scope) <= 1
        assert len(state.outputs) <= 1
    assert state.exit_outputs == {"end": 10_000}
