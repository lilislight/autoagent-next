"""Loop routing and workflow lifetime scenarios."""

import asyncio

import pytest

from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Node,
    Operator,
    Runtime,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)
from autoagent.core.runtime.state import InvocationState
from autoagent.core.scheduler import loop


def identity(value: int) -> int:
    return value


def increment(value: int) -> int:
    return value + 1


def route(ctx: ConditionContext) -> bool:
    return True


def reject(ctx: ConditionContext) -> bool:
    return False


def self_loop(limit: int) -> Workflow:
    def continue_loop(ctx: ConditionContext) -> bool:
        return ctx.output < limit

    def exit_loop(ctx: ConditionContext) -> bool:
        return ctx.output >= limit

    return Workflow(
        "self-loop",
        (
            Node("start", Operator("identity", identity)),
            Node("step", Operator("increment", increment)),
            Node("end", Operator("identity", identity)),
        ),
        (
            Edge("start", "start", "step"),
            Edge("repeat", "step", "step", continue_loop),
            Edge("exit", "step", "end", exit_loop),
        ),
    )


async def test_self_loop_repeated_invocations_share_ir() -> None:
    ir = WorkflowCompiler().compile(self_loop(81))
    assert ir.loop_regions[0].node_ids == {"step"}
    first, second = await asyncio.gather(
        Runtime().run(ir, input=0), Runtime().run(ir, input=100)
    )
    assert (first.output, second.output) == (81, 101)
    assert first.invocation_id != second.invocation_id


async def test_nested_loops_return_to_outer_round_after_inner_exit() -> None:
    def advance(value: int) -> int:
        return value + 1

    def inner_back(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0

    def inner_exit(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0

    def outer_back(ctx: ConditionContext) -> bool:
        return ctx.output < 9

    def outer_exit(ctx: ConditionContext) -> bool:
        return ctx.output >= 9

    noop = Operator("identity", identity)
    workflow = Workflow(
        "nested",
        (
            Node("start", noop),
            Node("outer", noop),
            Node("inner", noop),
            Node("work", Operator("advance", advance)),
            Node("latch", noop),
            Node("exit", noop),
        ),
        (
            Edge("start", "start", "outer"),
            Edge("open", "outer", "inner"),
            Edge("work", "inner", "work"),
            Edge("inner-back", "work", "inner", inner_back),
            Edge("inner-exit", "work", "latch", inner_exit),
            Edge("outer-back", "latch", "outer", outer_back),
            Edge("outer-exit", "latch", "exit", outer_exit),
        ),
    )
    ir = WorkflowCompiler().compile(workflow)
    child, parent = ir.loop_regions
    assert child.parent_loop_region_id == parent.id
    result = await Runtime().run(ir, input=0)
    assert result.output == 9


async def test_shared_header_switches_sibling_regions_and_revives_exit() -> None:
    def first(ctx: ConditionContext) -> bool:
        return ctx.output == 0

    def second(ctx: ConditionContext) -> bool:
        return ctx.output == 1

    def finish(ctx: ConditionContext) -> bool:
        return ctx.output >= 2

    noop = Operator("identity", identity)
    up = Operator("increment", increment)
    workflow = Workflow(
        "shared-header",
        (
            Node("start", noop),
            Node("header", noop),
            Node("first", up),
            Node("second", up),
            Node("end", noop),
        ),
        (
            Edge("start-header", "start", "header"),
            Edge("first", "header", "first", first),
            Edge("first-back", "first", "header"),
            Edge("second", "header", "second", second),
            Edge("second-back", "second", "header"),
            Edge("finish", "header", "end", finish),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 2


async def test_join_waits_across_switch_away_from_a_sibling_and_back() -> None:
    def to_right(ctx: ConditionContext) -> bool:
        return ctx.output in (0, 2)

    def to_left(ctx: ConditionContext) -> bool:
        return ctx.output == 1

    def right_back(ctx: ConditionContext) -> bool:
        return ctx.output == 1

    def right_exit(ctx: ConditionContext) -> bool:
        return ctx.output == 3

    seen = []

    def combine(ctx: InputMappingContext) -> int:
        seen.append(dict(ctx.incoming))
        return sum(ctx.incoming.values())

    op = Operator("identity", identity)
    inc = Operator("increment", increment)
    workflow = Workflow(
        "switch-back-join",
        (
            Node("start", op),
            Node("head", op),
            Node("right", inc),
            Node("left", inc),
            Node("join", op, input_mapping=combine),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("initial-input", "start", "join"),
            Edge("to-right", "head", "right", to_right),
            Edge("to-left", "head", "left", to_left),
            Edge("right-back", "right", "head", right_back),
            Edge("left-back", "left", "head"),
            Edge("right-exit", "right", "join", right_exit),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 3
    assert seen == [{"initial-input": 0, "right-exit": 3}]


async def test_loop_rejects_selecting_both_continue_and_exit() -> None:
    noop = Operator("identity", identity)
    workflow = Workflow(
        "conflict",
        tuple(Node(name, noop) for name in ("start", "header", "end")),
        (
            Edge("enter", "start", "header"),
            Edge("back", "header", "header", route),
            Edge("exit", "header", "end", route),
        ),
    )
    result = await Runtime().run(workflow, input=1)
    assert result.status == "failed"
    assert result.error.code == "LOOP_BACK_EXIT_CONFLICT"


def test_compile_rejects_irreducible_multi_entry_cycle() -> None:
    def input_map(ctx: InputMappingContext) -> int:
        return next(iter(ctx.incoming.values()))

    operator = Operator("identity", identity)
    workflow = Workflow(
        "irreducible",
        (
            Node("start", operator),
            Node("left", operator, input_mapping=input_map),
            Node("right", operator, input_mapping=input_map),
            Node("exit", operator),
        ),
        (
            Edge("start-left", "start", "left"),
            Edge("start-right", "start", "right"),
            Edge("left-right", "left", "right", route),
            Edge("right-left", "right", "left", route),
            Edge("leave", "right", "exit", reject),
        ),
    )
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code in {"LOOP_IRREDUCIBLE", "LOOP_NON_HEADER_ENTRY"}


async def test_operator_can_wait_for_external_queue_and_terminate_on_message() -> None:
    queue: asyncio.Queue[int] = asyncio.Queue()
    waiting = asyncio.Event()

    async def receive(value: int) -> int:
        waiting.set()
        return await queue.get()

    def more(ctx: ConditionContext) -> bool:
        return ctx.output >= 0

    def stop(ctx: ConditionContext) -> bool:
        return ctx.output < 0

    noop = Operator("identity", identity)
    workflow = Workflow(
        "queue",
        (
            Node("start", noop),
            Node("receive", Operator("receive", receive)),
            Node("end", noop),
        ),
        (
            Edge("start", "start", "receive"),
            Edge("next", "receive", "receive", more),
            Edge("stop", "receive", "end", stop),
        ),
    )
    task = asyncio.create_task(Runtime().run(workflow, input=0))
    async with asyncio.timeout(2):
        await waiting.wait()
        queue.put_nowait(1)
        queue.put_nowait(2)
        queue.put_nowait(-1)
        result = await task
    assert result.output == -1


async def test_nested_regions_can_share_a_header() -> None:
    def inner_back(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 1

    def inner_exit(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 0

    def outer_back(ctx: ConditionContext) -> bool:
        return ctx.output < 8

    def outer_exit(ctx: ConditionContext) -> bool:
        return ctx.output >= 8

    noop = Operator("identity", identity)
    up = Operator("increment", increment)
    workflow = Workflow(
        "same-header-nesting",
        (
            Node("start", noop),
            Node("header", noop),
            Node("inner", up),
            Node("outer", noop),
            Node("end", noop),
        ),
        (
            Edge("enter", "start", "header"),
            Edge("step", "header", "inner"),
            Edge("inner-back", "inner", "header", inner_back),
            Edge("inner-exit", "inner", "outer", inner_exit),
            Edge("outer-back", "outer", "header", outer_back),
            Edge("outer-exit", "outer", "end", outer_exit),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 8


async def test_skipped_inner_loop_leaves_outer_exit_to_outer_scope() -> None:
    def choose_input(ctx: InputMappingContext) -> int:
        return next(iter(ctx.incoming.values()))

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    noop = Operator("identity", identity)
    workflow = Workflow(
        "skip-inner",
        (
            Node("start", noop),
            Node("outer", noop),
            Node("inner", noop),
            Node("work", noop),
            Node("latch", Operator("increment", increment), input_mapping=choose_input),
            Node("end", noop, input_mapping=choose_input),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("inner-enter", "outer", "inner", reject),
            Edge("direct", "outer", "latch", route),
            Edge("inner-work", "inner", "work"),
            Edge("inner-back", "work", "inner", route),
            Edge("inner-latch", "work", "latch", reject),
            Edge("inner-exit", "work", "end", reject),
            Edge("outer-back", "latch", "outer", again),
            Edge("outer-exit", "latch", "end", done),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 3


async def test_dormant_inner_loop_cannot_issue_a_back_edge_owned_by_outer_loop() -> (
    None
):
    operator = Operator("identity", identity)
    workflow = Workflow(
        "ancestor-back-edge",
        tuple(
            Node(name, operator) for name in ("start", "head", "inner", "body", "exit")
        ),
        (
            Edge("enter", "start", "head"),
            Edge("nested", "head", "inner", reject),
            Edge("outer-exit", "head", "exit", route),
            Edge("work", "inner", "body"),
            Edge("outer-back", "inner", "head", route),
            Edge("inner-back", "body", "inner", route),
        ),
    )
    compiled = WorkflowCompiler().compile(workflow)
    assert len(compiled.loop_regions) == 2
    result = await Runtime().run(compiled, input=7)
    assert result.output == 7


async def test_inner_exit_selected_as_outer_back_starts_only_one_iteration() -> None:
    def continue_outer(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def stop_outer(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    op = Operator("identity", identity)
    workflow = Workflow(
        "selected-ancestor-back-edge",
        (
            Node("start", op),
            Node("head", op),
            Node("inner", Operator("inc", increment)),
            Node("body", op),
            Node("exit", op),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("nested", "head", "inner", continue_outer),
            Edge("outer-exit", "head", "exit", stop_outer),
            Edge("work", "inner", "body", reject),
            Edge("outer-back", "inner", "head", route),
            Edge("inner-back", "body", "inner", route),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 3


@pytest.mark.parametrize("selected", [False, True])
async def test_dormant_sibling_publishes_skipped_join_input(selected: bool) -> None:
    def combine(ctx: InputMappingContext) -> int:
        return max(ctx.incoming.values())

    def join_input(ctx: InputMappingContext) -> int:
        assert dict(ctx.incoming) == {"external-join": 5}
        return ctx.incoming["external-join"]

    op = Operator("identity", identity)
    workflow = Workflow(
        "pending-sibling-join",
        (
            *(Node(name, op) for name in ("start", "head", "left", "latch", "right")),
            Node("early", op, input_mapping=combine),
            Node("join", op, input_mapping=join_input),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("early", "start", "early"),
            Edge("external-join", "start", "join", route if selected else reject),
            Edge("left", "head", "left", reject),
            Edge("right", "head", "right", route),
            Edge("latch", "left", "latch"),
            Edge("left-back", "latch", "head", reject),
            Edge("left-join", "latch", "join", route),
            Edge("right-back", "right", "head", reject),
            Edge("right-exit", "right", "early", route),
        ),
    )
    result = await Runtime().run(workflow, input=5)
    assert result.status == "completed", result.error
    assert result.output == ({"early": 5, "join": 5} if selected else {"early": 5})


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


async def test_sibling_switch_delays_a_join_until_the_selected_body_runs() -> None:
    def start_right(ctx: ConditionContext) -> bool:
        return ctx.output == 0

    def start_left(ctx: ConditionContext) -> bool:
        return ctx.output == 1

    def combine(ctx: InputMappingContext) -> int:
        return sum(ctx.incoming.values())

    op = Operator("identity", identity)
    inc = Operator("increment", increment)
    workflow = Workflow(
        "sibling-switch-join",
        (
            Node("start", op),
            Node("head", op),
            Node("right", inc),
            Node("left", op),
            Node("latch", inc),
            Node("join", op, input_mapping=combine),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("initial-input", "start", "join"),
            Edge("to-right", "head", "right", start_right),
            Edge("to-left", "head", "left", start_left),
            Edge("right-back", "right", "head"),
            Edge("latch", "left", "latch"),
            Edge("left-back", "latch", "head", reject),
            Edge("join", "latch", "join"),
        ),
    )
    result = await Runtime().run(workflow, input=0)
    assert result.status == "completed", result.error
    assert result.output == 2
