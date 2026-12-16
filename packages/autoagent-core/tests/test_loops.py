"""Loop routing and workflow lifetime scenarios."""

import asyncio
from dataclasses import replace
from itertools import pairwise

import pytest

from autoagent.core import (
    Condition,
    ConditionContext,
    ContextPatch,
    Edge,
    FailurePolicy,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    RuntimeEvent,
    Suspension,
    UserEvent,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    WorkflowIR,
)
from autoagent.core.runtime import runtime as runtime_module
from autoagent.core.runtime.state import RuntimeState
from autoagent.core.scheduler import loop

from .event_helpers import handlers


class LoopEvents:
    collect_runtime = True
    collect_user = False

    def record_user(self, event: UserEvent) -> None:
        pytest.fail("User Event collection is disabled.")

    runtime_level = "basic"

    def __init__(self) -> None:
        self.events: list[RuntimeEvent] = []

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.events.append(event)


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


async def test_loop_context_retains_the_last_commit() -> None:
    def track(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"total": ctx.context.get("total", 0) + ctx.output})

    workflow = self_loop(3)
    start, step, end = workflow.nodes
    workflow = replace(
        workflow, nodes=(start, replace(step, output_binding=track), end)
    )
    result = await Invocation(workflow, input=0).run()
    assert result.outputs == {"end": 3}
    assert result.context == {"total": 6}


async def test_self_loop_repeated_invocations_share_ir() -> None:
    ir = WorkflowCompiler().compile(self_loop(81))
    assert ir.loop_regions[0].node_ids == {"step"}
    first, second = await asyncio.gather(
        Invocation(ir, input=0).run(), Invocation(ir, input=100).run()
    )
    assert (first.outputs["end"], second.outputs["end"]) == (81, 101)
    assert first.invocation_id != second.invocation_id


async def test_failed_loop_finishes_independent_work_and_stops_at_its_boundary() -> (
    None
):
    failed = asyncio.Event()
    seen = []

    def may_fail(value: int) -> int:
        seen.append(("attempt", value))
        if value == 1:
            failed.set()
            raise ValueError("loop body failed")
        return value

    async def peer(value: int) -> int:
        if value == 1:
            await failed.wait()
        return value

    def peer_tail(value: int) -> int:
        seen.append(("peer-tail", value))
        return value

    async def outside(value: int) -> int:
        await failed.wait()
        return value

    def outside_tail(value: int) -> int:
        seen.append(("outside-tail", value))
        return value

    def latch(ctx: InputMappingContext) -> int:
        seen.append(("latch", ctx.incoming["good-latch"]))
        return ctx.incoming["good-latch"] + 1

    def block_join(ctx: InputMappingContext) -> int:
        seen.append(("join", 0))
        return 0

    op = Operator("identity", identity)
    workflow = Workflow(
        "failed-iteration",
        (
            Node("start", op),
            Node("head", op),
            Node("bad", Operator("may-fail", may_fail)),
            Node("peer", Operator("peer", peer)),
            Node("local-tail", Operator("peer-tail", peer_tail)),
            Node("latch", op, input_mapping=latch),
            Node("outside", Operator("outside", outside)),
            Node("outside-tail", Operator("outside-tail", outside_tail)),
            Node("join", op, input_mapping=block_join),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("outside", "start", "outside"),
            Edge("bad", "head", "bad"),
            Edge("peer", "head", "peer"),
            Edge("bad-latch", "bad", "latch"),
            Edge("local-tail", "peer", "local-tail"),
            Edge("good-latch", "local-tail", "latch"),
            Edge("back", "latch", "head", route),
            Edge("loop-join", "latch", "join", reject),
            Edge("outside-tail", "outside", "outside-tail"),
            Edge("outside-join", "outside-tail", "join"),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0).run()
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].message) == (
        "bad",
        "loop body failed",
    )
    assert result.errors[0].scope == (("back", 2),)
    assert sorted(seen) == [
        ("attempt", 0),
        ("attempt", 1),
        ("latch", 0),
        ("outside-tail", 0),
        ("peer-tail", 0),
        ("peer-tail", 1),
    ]


@pytest.mark.parametrize("edge_failure", [False, True])
async def test_failed_nested_loop_releases_scopes_after_propagating_to_outer_join(
    edge_failure: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []
    seen = []

    class ObservedState(RuntimeState):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            observed.append(self)

    monkeypatch.setattr(runtime_module, "RuntimeState", ObservedState)
    check_quiescence = runtime_module.check_quiescence

    def check_closed(ir: WorkflowIR, state: RuntimeState) -> None:
        assert not state.active_by_scope and not state.by_scope
        assert not state.activated_scopes and not state.failed_scopes
        assert not state.boundaries and not state.resolutions
        assert not state.outputs and not state.consumers
        check_quiescence(ir, state)

    monkeypatch.setattr(runtime_module, "check_quiescence", check_closed)

    def fail(value: int) -> int:
        raise ValueError("inner loop failed")

    def fail_route(ctx: ConditionContext) -> bool:
        fail(ctx.output)
        return False

    def join(ctx: InputMappingContext) -> int:
        seen.append("join")
        return 0

    def latch(value: int) -> int:
        seen.append("latch")
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "nested-failure",
        (
            *(Node(name, op) for name in ("start", "outer", "inner", "outside")),
            Node("work", op if edge_failure else Operator("work", fail)),
            Node("latch", Operator("latch", latch)),
            Node("join", op, input_mapping=join),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("outside", "start", "outside"),
            Edge("open-inner", "outer", "inner"),
            Edge("work", "inner", "work"),
            Edge("inner-back", "work", "inner", route),
            Edge("latch", "work", "latch", fail_route if edge_failure else reject),
            Edge("direct", "work", "join", reject),
            Edge("outer-back", "latch", "outer", route),
            Edge("loop-exit", "latch", "join", reject),
            Edge("independent", "outside", "join"),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0).run()
    assert result.state.status == "failed"
    [error] = result.errors
    assert (error.node_id, error.message) == (
        "work",
        "inner loop failed",
    )
    assert error.edge_id == ("latch" if edge_failure else None)
    assert error.scope == (("outer-back", 1), ("inner-back", 1))
    assert seen == []
    state = observed[0]
    assert not state.active_by_scope
    assert not state.activated_scopes
    assert not state.failed_scopes
    assert not state.failed_loop_roots
    assert not state.by_scope
    assert not state.boundaries
    assert not state.resolutions
    assert not state.outputs
    assert not state.consumers


@pytest.mark.parametrize("late_condition_fails", [False, True])
async def test_failed_loop_entry_discards_a_late_input_from_a_surviving_branch(
    late_condition_fails: bool,
) -> None:
    failed = asyncio.Event()
    seen = []

    def fail(value: int) -> int:
        failed.set()
        raise ValueError("failed loop input")

    async def late(value: int) -> int:
        await failed.wait()
        seen.append("late")
        return value

    def wait(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        seen.append("late")
        return value + response

    def fail_condition(ctx: ConditionContext) -> bool:
        raise ValueError("failed late input")

    def header(ctx: InputMappingContext) -> int:
        seen.append("header")
        return 0

    op = Operator("identity", identity)
    workflow = Workflow(
        "failed-loop-entry",
        (
            Node("start", op),
            Node("bad", Operator("fail", fail)),
            Node(
                "late",
                Operator("late", wait, continuations={"finish": finish})
                if late_condition_fails
                else Operator("late", late),
            ),
            Node("head", op, input_mapping=header),
            Node("end", op),
        ),
        (
            Edge("bad", "start", "bad"),
            Edge("late", "start", "late"),
            Edge("bad-entry", "bad", "head"),
            Edge(
                "late-entry",
                "late",
                "head",
                fail_condition if late_condition_fails else None,
            ),
            Edge("back", "head", "head", route),
            Edge("exit", "head", "end", reject),
        ),
        failure_policy="continue_running_branch",
    )
    invocation = Invocation(workflow, input=0)
    state = invocation._state
    async with asyncio.timeout(2):
        result = await invocation.run()
        if late_condition_fails:
            assert result.state.status == "suspended"
            assert not state.failed_scopes and not state.failed_scope_choices
            [key] = result.state.suspensions
            result = await invocation.resume({key: 1})
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].message) == (
        "bad",
        "failed loop input",
    )
    assert [error.edge_id for error in result.errors] == (
        [None, "late-entry"] if late_condition_fails else [None]
    )
    assert not state.failed_scope_choices and not state.active_by_scope
    assert seen == ["late"]


@pytest.mark.parametrize(
    ("fail_at_header", "edge_failure", "direct", "exit_at_header"),
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, False, False),
        (True, True, False, True),
        (True, True, True, False),
    ],
)
async def test_shared_header_failure_settles_all_external_join_inputs(
    fail_at_header: bool,
    edge_failure: bool,
    direct: bool,
    exit_at_header: bool,
) -> None:
    seen = []
    independent_first = edge_failure and fail_at_header and not direct

    def fail(value: int) -> int:
        raise ValueError("shared loop failure")

    def fail_route(ctx: ConditionContext) -> bool:
        fail(ctx.output)
        return False

    def sibling(value: int) -> int:
        seen.append("sibling")
        return value

    def first(value: int) -> int:
        seen.append("first")
        return value + 1

    def second_route(ctx: ConditionContext) -> bool:
        if ctx.output == 0:
            return fail_route(ctx)
        return False

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 2

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 2

    def join(ctx: InputMappingContext) -> int:
        seen.append("join")
        return 0

    op = Operator("identity", identity)
    workflow = Workflow(
        "shared-header-failure",
        (
            Node("s", op),
            Node(
                "header",
                Operator(
                    "header", fail if fail_at_header and not edge_failure else identity
                ),
            ),
            Node("first", Operator("first", first if edge_failure else fail)),
            Node("second", Operator("sibling", sibling)),
            Node("join", op, input_mapping=join),
            *((Node("healthy", op),) if independent_first or direct else ()),
        ),
        (
            Edge("start", "s", "header"),
            Edge("input", "s", "join"),
            Edge("first", "header", "first", reject if direct else again),
            Edge(
                "second",
                "header",
                "second",
                second_route if independent_first or direct else reject,
            ),
            Edge(
                "first-back",
                "first",
                "header",
                again if independent_first and not exit_at_header else route,
            ),
            Edge("second-back", "second", "header", route),
            Edge(
                "first-exit",
                "first",
                "join",
                fail_route if edge_failure and not fail_at_header else reject,
            ),
            Edge("second-exit", "second", "join", reject),
            *(
                (
                    Edge(
                        "healthy",
                        "header" if exit_at_header else "first",
                        "healthy",
                        done,
                    ),
                )
                if independent_first
                else ()
            ),
            *((Edge("direct", "header", "healthy", route),) if direct else ()),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0).run()
    assert result.state.status == "failed"
    [error] = result.errors
    assert error.node_id == ("header" if fail_at_header else "first")
    assert error.message == "shared loop failure"
    assert error.edge_id == (
        ("second" if fail_at_header else "first-exit") if edge_failure else None
    )
    assert seen == ["first"] * (
        2 if independent_first else int(edge_failure and not direct)
    )
    if independent_first or direct:
        assert result.outputs == {"healthy": 0 if direct else 2}
    else:
        assert result.outputs == {}


async def test_scheduler_failure_is_not_masked_by_an_independent_node_failure() -> None:
    failed = asyncio.Event()

    def fail(value: int) -> int:
        failed.set()
        raise ValueError("independent node failed")

    async def loop_node(value: int) -> int:
        await failed.wait()
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "scheduler-error-after-node-failure",
        (
            Node("s", op),
            Node("bad", Operator("bad", fail)),
            Node("h", Operator("loop", loop_node)),
            Node("end", op),
        ),
        (
            Edge("bad", "s", "bad"),
            Edge("loop", "s", "h"),
            Edge("back", "h", "h", reject),
            Edge("exit", "h", "end", reject),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0).run()
    assert result.state.status == "failed"
    assert len(result.errors) == 2
    assert result.errors[0].message == "independent node failed"
    assert (result.errors[1].phase, result.errors[1].code) == (
        "scheduler",
        "LOOP_NO_ROUTE",
    )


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
    result = await Invocation(ir, input=0).run()
    assert result.outputs["exit"] == 9


@pytest.mark.parametrize("direct", [False, True], ids=["latch-exit", "direct-exit"])
async def test_inner_iterations_defer_cross_scope_exits(direct: bool) -> None:
    rounds = []
    latch_visits = []
    inner_steps = []

    def outer(value: int) -> int:
        rounds.append(value)
        return value

    def latch(value: int) -> int:
        latch_visits.append(value)
        return value

    def advance(value: int) -> int:
        inner_steps.append(value + 1)
        return value + 1

    def direct_exit(ctx: ConditionContext) -> bool:
        return direct and ctx.output == 5

    def inner_back(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0 and not direct_exit(ctx)

    def inner_exit(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0

    def outer_back(ctx: ConditionContext) -> bool:
        return ctx.output < 6

    def outer_exit(ctx: ConditionContext) -> bool:
        return ctx.output >= 6

    def end_input(ctx: InputMappingContext) -> int:
        assert dict(ctx.incoming) == ({"direct": 5} if direct else {"outer-exit": 6})
        return next(iter(ctx.incoming.values()))

    noop = Operator("identity", identity)
    workflow = Workflow(
        "nested-cross-scope-exit",
        (
            Node("s", noop),
            Node("outer", Operator("outer", outer)),
            Node("inner", noop),
            Node("work", Operator("advance", advance)),
            Node("latch", Operator("latch", latch)),
            Node("end", noop, input_mapping=end_input),
        ),
        (
            Edge("enter", "s", "outer"),
            Edge("open", "outer", "inner"),
            Edge("work", "inner", "work"),
            Edge("inner-back", "work", "inner", inner_back),
            Edge("inner-exit", "work", "latch", inner_exit),
            Edge("direct", "work", "end", direct_exit),
            Edge("outer-back", "latch", "outer", outer_back),
            Edge("outer-exit", "latch", "end", outer_exit),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == (5 if direct else 6)
    assert rounds == [0, 3]
    assert latch_visits == ([3] if direct else [3, 6])
    assert inner_steps == list(range(1, result.outputs["end"] + 1))


@pytest.mark.parametrize("shape", ["self-loop", "separate-body", "serial-self-loops"])
async def test_repeated_inner_loops_can_select_an_outer_back_edge(shape: str) -> None:
    rounds = []
    first_steps = []
    second_steps = []

    def outer(value: int) -> int:
        rounds.append(value)
        return value

    def first(value: int) -> int:
        first_steps.append(value + 1)
        return value + 1

    def second(value: int) -> int:
        second_steps.append(value + 1)
        return value + 1

    limit = 12 if shape == "serial-self-loops" else 6

    def inner_back(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0

    def inner_exit(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0

    def outer_back(ctx: ConditionContext) -> bool:
        return inner_exit(ctx) and ctx.output < limit

    def outer_exit(ctx: ConditionContext) -> bool:
        return ctx.output >= limit

    noop = Operator("identity", identity)
    nodes = [
        Node("s", noop),
        Node("outer", Operator("outer", outer)),
        Node("end", noop),
    ]
    edges = [Edge("enter", "s", "outer"), Edge("open", "outer", "inner")]
    if shape == "separate-body":
        nodes.extend((Node("inner", noop), Node("work", Operator("advance", first))))
        edges.append(Edge("work", "inner", "work"))
        source = "work"
    else:
        nodes.append(Node("inner", Operator("advance", first)))
        source = "inner"
    edges.append(Edge("inner-back", source, "inner", inner_back))
    if shape == "serial-self-loops":
        nodes.append(Node("second", Operator("second", second)))
        edges.extend(
            (
                Edge("first-exit", "inner", "second", inner_exit),
                Edge("second-back", "second", "second", inner_back),
            )
        )
        source = "second"
    edges.extend(
        (
            Edge("outer-back", source, "outer", outer_back),
            Edge("end", source, "end", outer_exit),
        )
    )
    result = await Invocation(Workflow("ancestor-back", nodes, edges), input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == limit
    if shape == "serial-self-loops":
        assert rounds == [0, 6]
        assert first_steps == [1, 2, 3, 7, 8, 9]
        assert second_steps == [4, 5, 6, 10, 11, 12]
    else:
        assert rounds == [0, 3]
        assert first_steps == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("entry", ["left", "right"])
async def test_multiple_entries_can_feed_one_loop_header(entry: str) -> None:
    seen = []

    def mapped(ctx: InputMappingContext) -> int:
        seen.append(dict(ctx.incoming))
        return next(iter(ctx.incoming.values()))

    def repeat(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    noop = Operator("identity", identity)
    workflow = Workflow(
        "multiple-entries",
        (
            Node("left", noop),
            Node("right", noop),
            Node("head", Operator("increment", increment), input_mapping=mapped),
            Node("end", noop),
        ),
        (
            Edge("left-entry", "left", "head"),
            Edge("right-entry", "right", "head"),
            Edge("repeat", "head", "head", repeat),
            Edge("done", "head", "end", done),
        ),
    )
    result = await Invocation(workflow, entry=entry, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == 3
    assert seen == [{f"{entry}-entry": 0}, {"repeat": 1}, {"repeat": 2}]


async def test_parallel_diamond_join_receives_only_its_current_loop_round() -> None:
    joined = []

    async def left(value: int) -> int:
        await asyncio.sleep(0)
        return value + 1

    async def right(value: int) -> int:
        if value % 2:
            await asyncio.sleep(0)
        return value + 2

    def combine(ctx: InputMappingContext) -> int:
        joined.append(dict(ctx.incoming))
        return min(ctx.incoming.values())

    def repeat(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    noop = Operator("identity", identity)
    workflow = Workflow(
        "loop-diamond",
        (
            Node("s", noop),
            Node("head", noop),
            Node("left", Operator("left", left)),
            Node("right", Operator("right", right)),
            Node("join", noop, input_mapping=combine),
            Node("end", noop),
        ),
        (
            Edge("enter", "s", "head"),
            Edge("left", "head", "left"),
            Edge("right", "head", "right"),
            Edge("left-input", "left", "join"),
            Edge("right-input", "right", "join"),
            Edge("repeat", "join", "head", repeat),
            Edge("done", "join", "end", done),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == 3
    assert joined == [
        {"left-input": 1, "right-input": 2},
        {"left-input": 2, "right-input": 3},
        {"left-input": 3, "right-input": 4},
    ]


@pytest.mark.parametrize("independent_failure", [False, True])
async def test_shared_header_switches_sibling_regions_and_revives_exit(
    independent_failure: bool,
) -> None:
    reached = []

    def first(ctx: ConditionContext) -> bool:
        return ctx.output == 0

    def second(ctx: ConditionContext) -> bool:
        return ctx.output == 1

    def finish(ctx: ConditionContext) -> bool:
        return ctx.output >= 2

    def record_exit(value: int) -> int:
        reached.append(value)
        return value

    def fail(value: int) -> int:
        raise ValueError("independent failure")

    noop = Operator("identity", identity)
    up = Operator("increment", increment)
    extra_nodes = (Node("bad", Operator("fail", fail)),) if independent_failure else ()
    extra_edges = (Edge("bad", "start", "bad"),) if independent_failure else ()
    workflow = Workflow(
        "shared-header",
        (
            Node("start", noop),
            Node("header", noop),
            Node("first", up),
            Node("second", up),
            Node("end", Operator("exit", record_exit)),
            *extra_nodes,
        ),
        (
            Edge("start-header", "start", "header"),
            Edge("first", "header", "first", first),
            Edge("first-back", "first", "header"),
            Edge("second", "header", "second", second),
            Edge("second-back", "second", "header"),
            Edge("finish", "header", "end", finish),
            *extra_edges,
        ),
        failure_policy="continue_running_branch"
        if independent_failure
        else "fail_fast",
    )
    result = await Invocation(workflow, input=0).run()
    assert reached == [2]
    if independent_failure:
        assert result.state.status == "failed"
        assert (result.errors[0].node_id, result.errors[0].message) == (
            "bad",
            "independent failure",
        )
    else:
        assert result.state.status == "completed", result.errors
        assert result.outputs["end"] == 2


@pytest.mark.parametrize("count", [3, 4])
async def test_shared_header_can_visit_later_siblings_before_exiting_to_join(
    count: int,
) -> None:
    seen = []

    def to_sibling(index: int) -> Condition:
        def selected(ctx: ConditionContext) -> bool:
            return ctx.output == index

        return selected

    def advance(value: int) -> int:
        seen.append(value)
        return value + 1

    def join(ctx: InputMappingContext) -> int:
        assert dict(ctx.incoming) == {"seed": 0, "last-exit": count}
        return ctx.incoming["last-exit"]

    noop = Operator("identity", identity)
    increment_body = Operator("advance", advance)
    siblings = tuple(f"body-{index}" for index in range(count))
    workflow = Workflow(
        "sibling-chain",
        (
            Node("start", noop),
            Node("h", noop),
            *(Node(name, increment_body) for name in siblings),
            Node("join", noop, input_mapping=join),
        ),
        (
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join"),
            *(
                Edge(f"to-{name}", "h", name, to_sibling(i))
                for i, name in enumerate(siblings)
            ),
            *(
                Edge(f"back-{name}", name, "h", reject if i == count - 1 else route)
                for i, name in enumerate(siblings)
            ),
            Edge("first-exit", siblings[0], "join", reject),
            Edge("last-exit", siblings[-1], "join", route),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["join"] == count
    assert seen == list(range(count))


@pytest.mark.parametrize("siblings", [2, 3])
@pytest.mark.parametrize("suspend_header", [False, True], ids=["direct", "resumed"])
async def test_nested_shared_header_switches_siblings_each_outer_iteration(
    siblings: int,
    suspend_header: bool,
) -> None:
    seen = []
    period = siblings + 1
    limit = period * 3

    def first(ctx: ConditionContext) -> bool:
        return ctx.output % period == 0

    def second(ctx: ConditionContext) -> bool:
        return ctx.output % period == 1

    def third(ctx: ConditionContext) -> bool:
        return ctx.output % period == 2

    def leave(ctx: ConditionContext) -> bool:
        return ctx.output % period == period - 1

    def repeat_outer(ctx: ConditionContext) -> bool:
        return ctx.output < limit

    def finish(ctx: ConditionContext) -> bool:
        return ctx.output >= limit

    def advance(value: int) -> int:
        seen.append(value)
        return value + 1

    def second_latch(ctx: InputMappingContext) -> int:
        assert tuple(ctx.incoming) == ("b-input",)
        return ctx.incoming["b-input"]

    noop = Operator("identity", identity)
    up = Operator("advance", advance)

    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def answer(value: int, response: None) -> int:
        return value

    header = (
        Operator("header", ask, continuations={"answer": answer})
        if suspend_header
        else noop
    )
    inner_nodes = ()
    second_back = (Edge("b-h", "b", "h"),)
    if siblings == 3:
        inner_nodes = (
            Node("c", up),
            Node("b-alt", noop),
            Node("b-latch", noop, input_mapping=second_latch),
        )
        second_back = (
            Edge("third", "h", "c", third),
            Edge("c-h", "c", "h"),
            Edge("b-alt", "h", "b-alt", reject),
            Edge("b-input", "b", "b-latch"),
            Edge("b-alt-input", "b-alt", "b-latch"),
            Edge("b-h", "b-latch", "h"),
        )
    workflow = Workflow(
        "nested-sibling-loops",
        (
            *(Node(name, noop) for name in ("start", "outer", "end")),
            Node("h", header),
            *(Node(name, up) for name in ("a", "b", "latch")),
            *inner_nodes,
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("group", "outer", "h"),
            Edge("first", "h", "a", first),
            Edge("second", "h", "b", second),
            Edge("leave", "h", "latch", leave),
            Edge("a-h", "a", "h"),
            *second_back,
            Edge("l-o", "latch", "outer", repeat_outer),
            Edge("exit", "latch", "end", finish),
        ),
    )
    ir = WorkflowCompiler().compile(workflow)
    assert len(ir.loop_regions) == siblings + 1
    sink = LoopEvents()
    invocation = Invocation(ir, input=0, **handlers(sink))
    result = await invocation.run()
    if suspend_header:
        for value in range(limit):
            assert result.state.status == "suspended" and result.errors == ()
            [(key, request)] = result.state.suspensions.items()
            assert request.request == value
            result = await invocation.resume({key: None})
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == limit
    assert seen == list(range(limit))
    starts = [
        event.payload for event in sink.events if event.event_type == "NodeStarted"
    ]
    outer = [payload["scope"] for payload in starts if payload["node_id"] == "outer"]
    header_scopes = {
        payload["scope"] for payload in starts if payload["node_id"] == "h"
    }
    assert [scope[0].iteration for scope in outer] == [1, 2, 3]
    assert set(outer) <= header_scopes and all(
        len(scope) in (1, 2) for scope in header_scopes
    )
    assert {scope[0].iteration for scope in header_scopes} == {1, 2, 3}
    assert {scope[1].loop_region_id for scope in header_scopes if len(scope) == 2} == (
        {"a-h", "b-h", "c-h"} if siblings == 3 else {"a-h", "b-h"}
    )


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
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["join"] == 3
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
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert result.errors[0].code == "LOOP_BACK_EXIT_CONFLICT"


async def test_activated_loop_requires_a_back_edge_or_exit() -> None:
    noop = Operator("identity", identity)
    workflow = Workflow(
        "no-route",
        tuple(Node(name, noop) for name in ("start", "h", "end")),
        (
            Edge("enter", "start", "h"),
            Edge("back", "h", "h", reject),
            Edge("exit", "h", "end", reject),
        ),
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert result.errors[0].code == "LOOP_NO_ROUTE"


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
@pytest.mark.parametrize(
    ("condition", "code"),
    [(reject, "LOOP_NO_ROUTE"), (route, "LOOP_BACK_EXIT_CONFLICT")],
)
async def test_loop_control_error_terminates_independent_work_under_all_policies(
    policy: FailurePolicy, condition: Condition, code: str
) -> None:
    entered, published, cleaned = (asyncio.Event() for _ in range(3))
    rerouted = []
    completed = []

    async def healthy(value: int) -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        return value

    def publish(ctx: OutputBindingContext) -> None:
        published.set()

    async def head(value: int) -> int:
        await entered.wait()
        await published.wait()
        return value

    def remember_head(ctx: OutputBindingContext) -> None:
        completed.extend(
            occurrence
            for occurrence in state.occurrences.values()
            if occurrence.node_id == "head"
        )

    def tail(value: int) -> int:
        rerouted.append(value)
        return value

    op = Operator("echo", identity)
    workflow = Workflow(
        "loop-control-failure",
        (
            Node("start", op),
            Node("exit", op, output_binding=publish),
            Node("healthy", Operator("healthy", healthy)),
            Node("tail", Operator("tail", tail)),
            Node("head", Operator("head", head), output_binding=remember_head),
            Node("loop-exit", op),
        ),
        (
            Edge("early-exit", "start", "exit"),
            Edge("healthy", "start", "healthy"),
            Edge("tail", "healthy", "tail"),
            Edge("loop", "start", "head"),
            Edge("back", "head", "head", condition),
            Edge("out", "head", "loop-exit", condition),
        ),
        failure_policy=policy,
    )
    invocation = Invocation(workflow, input=5)
    state = invocation._state
    async with asyncio.timeout(2):
        result = await invocation.run()
    assert (result.state.status, result.outputs) == ("failed", {"exit": 5})
    assert [(error.type, error.phase, error.code) for error in result.errors] == [
        ("LoopControlError", "scheduler", code)
    ]
    assert cleaned.is_set()
    assert rerouted == []
    assert result.errors[0].edge_id is None
    [source] = completed
    assert source.status == "completed"


async def test_parallel_loop_branches_cannot_both_continue_and_exit() -> None:
    seen = []

    async def left(value: int) -> int:
        await asyncio.sleep(0)
        seen.append("left")
        return value

    def right(value: int) -> int:
        seen.append("right")
        return value

    def latch_input(ctx: InputMappingContext) -> int:
        assert dict(ctx.incoming) == {"left-latch": 1}
        return ctx.incoming["left-latch"]

    noop = Operator("identity", identity)
    workflow = Workflow(
        "parallel-back-exit-conflict",
        (
            *(Node(name, noop) for name in ("start", "h", "end")),
            Node("left", Operator("left", left)),
            Node("right", Operator("right", right)),
            Node("latch", noop, input_mapping=latch_input),
        ),
        (
            Edge("enter", "start", "h"),
            Edge("fork-left", "h", "left"),
            Edge("fork-right", "h", "right"),
            Edge("left-latch", "left", "latch"),
            Edge("right-latch", "right", "latch", reject),
            Edge("back", "latch", "h"),
            Edge("exit", "right", "end", route),
        ),
    )
    result = await Invocation(workflow, input=1).run()
    assert sorted(seen) == ["left", "right"]
    assert result.state.status == "failed"
    assert result.errors[0].code == "LOOP_BACK_EXIT_CONFLICT"


@pytest.mark.parametrize("edge_failure", [False, True])
async def test_nested_loop_rejects_exits_that_close_different_scope_sets(
    edge_failure: bool,
) -> None:
    def mapped(ctx: InputMappingContext) -> int:
        return next(iter(ctx.incoming.values()))

    def fail_exit(ctx: ConditionContext) -> bool:
        raise ValueError("additional nested exit failed")

    noop = Operator("identity", identity)
    workflow = Workflow(
        "different-close-scopes",
        (
            *(
                Node(name, noop)
                for name in ("start", "outer", "inner", "left", "right", "latch", "end")
            ),
            Node("inner-latch", noop, input_mapping=mapped),
            *((Node("broken-exit", noop),) if edge_failure else ()),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("open-inner", "outer", "inner"),
            Edge("left", "inner", "left"),
            Edge("right", "inner", "right"),
            Edge("left-next", "left", "inner-latch", reject),
            Edge("right-next", "right", "inner-latch", reject),
            Edge("inner-back", "inner-latch", "inner"),
            Edge("to-outer", "left", "latch", route),
            Edge("to-end", "right", "end", route),
            Edge("outer-back", "latch", "outer"),
            *(
                (Edge("broken", "right", "broken-exit", fail_exit),)
                if edge_failure
                else ()
            ),
        ),
        failure_policy="continue_running_branch" if edge_failure else "fail_fast",
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert [error.edge_id for error in result.errors] == (
        ["broken", None] if edge_failure else [None]
    )
    assert result.errors[-1].code == "LOOP_CONTROL_CONFLICT"
    assert "different scopes" in result.errors[-1].message


@pytest.mark.parametrize(
    ("order", "select_second_exit", "condition_fails", "failed_edge_target"),
    [
        (("first", "node", "edge", "second"), True, True, "blocked-exit"),
        (("first", "edge", "node", "second"), True, True, "blocked-exit"),
        (("node", "first", "edge", "second"), True, True, "blocked-exit"),
        (("edge", "first", "node", "second"), True, True, "blocked-exit"),
        (("first", "node", "edge", "second"), False, True, "blocked-exit"),
        (("first", "edge", "node", "second"), False, True, "blocked-exit"),
        (("first", "node", "edge", "second"), True, False, "blocked-exit"),
        (("node", "first", "edge", "second"), True, True, "inner-latch"),
        (("edge", "first", "node", "second"), True, True, "inner-latch"),
    ],
)
async def test_mixed_loop_failures_validate_the_same_confirmed_exits_in_either_order(
    order: tuple[str, ...],
    select_second_exit: bool,
    condition_fails: bool,
    failed_edge_target: str,
) -> None:
    checked: list[tuple[str, bool]] = []

    def finish(value: int, response: bool) -> int:
        if not response:
            raise ValueError("operator failed")
        return value

    def wait_for(branch: str) -> Operator:
        def wait(value: int) -> Suspension:
            return RuntimeAPI.current().suspend(request=branch, output=value)

        return Operator(branch, wait, continuations={"finish": finish})

    def first_exit(ctx: ConditionContext) -> bool:
        checked.append(("first", True))
        return True

    def second_exit(ctx: ConditionContext) -> bool:
        checked.append(("second", select_second_exit))
        return select_second_exit

    def edge_condition(ctx: ConditionContext) -> bool:
        if condition_fails:
            raise ValueError("condition failed")
        return False

    def unexpected(value: int) -> int:
        pytest.fail("A failed Scope must not activate its Back or Exit successors.")

    op = Operator("identity", identity)
    blocked = Operator("blocked", unexpected)
    branches = ("first", "node", "edge", "second")
    workflow = Workflow(
        "mixed-failure-order",
        (
            *(Node(name, op) for name in ("start", "outer", "inner")),
            *(Node(name, wait_for(name)) for name in branches),
            Node("inner-latch", blocked, input_mapping=lambda ctx: 0),
            Node("outer-latch", blocked),
            Node("end", blocked),
            *(
                (Node("blocked-exit", blocked),)
                if failed_edge_target == "blocked-exit"
                else ()
            ),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("open-inner", "outer", "inner"),
            *(Edge(f"open-{name}", "inner", name) for name in branches),
            *(
                Edge(f"join-{name}", name, "inner-latch", reject)
                for name in branches
                if name != "edge" or failed_edge_target != "inner-latch"
            ),
            Edge("to-outer", "first", "outer-latch", first_exit),
            Edge("to-end", "second", "end", second_exit),
            Edge("broken", "edge", failed_edge_target, edge_condition),
            Edge("inner-back", "inner-latch", "inner"),
            Edge("outer-back", "outer-latch", "outer"),
        ),
        failure_policy="continue_running_branch",
    )
    sink = LoopEvents()
    invocation = Invocation(workflow, input=1, **handlers(sink))
    state = invocation._state
    async with asyncio.timeout(2):
        result = await invocation.run()
        keys = {item.request: key for key, item in result.state.suspensions.items()}
        assert keys.keys() == set(branches)
        for branch in order:
            assert result.state.status == "suspended"
            result = await invocation.resume({keys[branch]: branch != "node"})
            if result.errors:
                assert (
                    not state.boundaries and not state.outputs and not state.consumers
                )

    assert checked == [("first", True), ("second", select_second_exit)]
    assert result.state.status == "failed" and result.outputs == {}
    expected = {
        "node": ("node", "operator", None),
        "edge": ("edge", "condition", "broken"),
    }
    failures = [
        expected[branch]
        for branch in order
        if branch == "node" or (branch == "edge" and condition_fails)
    ]
    errors = result.errors[: len(failures)]
    assert [(error.node_id, error.phase, error.edge_id) for error in errors] == failures
    assert all(
        error.scope == (("outer-back", 1), ("inner-back", 1)) for error in errors
    )
    assert [
        (error.phase, error.code, error.edge_id)
        for error in result.errors[len(failures) :]
    ] == (
        [("scheduler", "LOOP_CONTROL_CONFLICT", None)]
        if select_second_exit and condition_fails
        else []
    )
    assert not state.failed_scope_choices and not state.active_by_scope
    errors_from_events = [
        event.payload["error"]
        for event in sink.events
        if event.event_type in ("NodeFailed", "EdgeFailed", "SchedulerFailed")
    ]
    assert tuple(errors_from_events) == result.errors
    if select_second_exit and condition_fails:
        [conflict] = [
            event for event in sink.events if event.event_type == "SchedulerFailed"
        ]
        route = sink.events[sink.events.index(conflict) - 1]
        assert route.event_type == "RoutingResolved"
        assert route.payload["evaluated"]["to-end"] is True
        assert not route.payload["committed"] and route.payload["resolutions"] == ()


async def test_zero_argument_header_can_follow_a_control_back_edge() -> None:
    rounds = []

    def header() -> int:
        rounds.append(len(rounds) + 1)
        return rounds[-1]

    def repeat(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    noop = Operator("identity", identity)
    workflow = Workflow(
        "control-back",
        (
            *(Node(name, noop) for name in ("start", "work", "end")),
            Node("h", Operator("header", header)),
        ),
        (
            Edge("enter", "start", "h"),
            Edge("work", "h", "work"),
            Edge("back", "work", "h", repeat),
            Edge("done", "work", "end", done),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == 3
    assert rounds == [1, 2, 3]


@pytest.mark.parametrize("entry", ["primary", "secondary"])
async def test_skipped_entry_resolves_its_join_input_outside_loop(entry: str) -> None:
    seen = []

    def mapped(ctx: InputMappingContext) -> int:
        return next(iter(ctx.incoming.values()))

    def merge(ctx: InputMappingContext) -> int:
        seen.append(dict(ctx.incoming))
        return sum(ctx.incoming.values())

    def repeat(ctx: ConditionContext) -> bool:
        return ctx.output < 3

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    noop = Operator("identity", identity)
    workflow = Workflow(
        "entry-loop-join",
        (
            Node("primary", noop),
            Node("secondary", noop),
            Node("h", Operator("increment", increment), input_mapping=mapped),
            Node("join", noop, input_mapping=merge),
        ),
        (
            Edge("primary", "primary", "h"),
            Edge("secondary", "secondary", "h"),
            Edge("outside", "secondary", "join"),
            Edge("back", "h", "h", repeat),
            Edge("done", "h", "join", done),
        ),
    )
    result = await Invocation(workflow, entry=entry, input=1).run()
    assert result.state.status == "completed", result.errors
    expected = {"done": 3} if entry == "primary" else {"outside": 1, "done": 3}
    assert seen == [expected]
    assert result.outputs["join"] == sum(expected.values())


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
    task = asyncio.create_task(Invocation(workflow, input=0).run())
    async with asyncio.timeout(2):
        await waiting.wait()
        queue.put_nowait(1)
        queue.put_nowait(2)
        queue.put_nowait(-1)
        result = await task
    assert result.outputs["end"] == -1


@pytest.mark.parametrize("direct", [False, True], ids=["latch-exit", "header-exit"])
async def test_nested_regions_can_share_a_header(direct: bool) -> None:
    def leave_from_header(ctx: ConditionContext) -> bool:
        return direct and ctx.output == 5

    def run_inner_body(ctx: ConditionContext) -> bool:
        return not leave_from_header(ctx)

    def inner_back(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 1

    def inner_exit(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 0

    def outer_back(ctx: ConditionContext) -> bool:
        return ctx.output < 8

    def outer_exit(ctx: ConditionContext) -> bool:
        return ctx.output >= 8

    def end_input(ctx: InputMappingContext) -> int:
        assert dict(ctx.incoming) == (
            {"header-exit": 5} if direct else {"outer-exit": 8}
        )
        return next(iter(ctx.incoming.values()))

    noop = Operator("identity", identity)
    up = Operator("increment", increment)
    workflow = Workflow(
        "same-header-nesting",
        (
            Node("start", noop),
            Node("header", noop),
            Node("inner", up),
            Node("outer", noop),
            Node("end", noop, input_mapping=end_input),
        ),
        (
            Edge("enter", "start", "header"),
            Edge("step", "header", "inner", run_inner_body),
            Edge("header-exit", "header", "end", leave_from_header),
            Edge("inner-back", "inner", "header", inner_back),
            Edge("inner-exit", "inner", "outer", inner_exit),
            Edge("outer-back", "outer", "header", outer_back),
            Edge("outer-exit", "outer", "end", outer_exit),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == (5 if direct else 8)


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
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == 3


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
    result = await Invocation(compiled, input=7).run()
    assert result.outputs["exit"] == 7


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
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["exit"] == 3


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
    result = await Invocation(workflow, input=5).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == ({"early": 5, "join": 5} if selected else {"early": 5})


def test_closed_loop_iterations_release_scheduling_state() -> None:
    ir = WorkflowCompiler().compile(self_loop(10_000))
    state = RuntimeState(ir, "start", 0, {})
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
        occurrence.status = "completed"
        state.settle_completed_route(
            occurrence, value, loop.complete(ir, state, key, choices)
        )
        assert len(state.occurrences) <= 2
        assert len(state.resolutions) <= 1
        assert len(state.boundaries) <= 1
        assert len(state.by_scope) <= 1
        assert len(state.outputs) <= 1
    assert state.observation.outputs == {"end": 10_000}


def test_completed_root_occurrences_are_released_around_a_loop() -> None:
    op = Operator("identity", identity)
    names = (
        "start",
        *(f"before-{i}" for i in range(128)),
        "h",
        *(f"after-{i}" for i in range(128)),
        "end",
    )
    workflow = Workflow(
        "loop-in-chain",
        tuple(Node(name, op) for name in names),
        (
            *(
                Edge(f"next-{source}", source, target, route if source == "h" else None)
                for source, target in pairwise(names)
            ),
            Edge("back", "h", "h", route),
        ),
    )
    ir = WorkflowCompiler().compile(workflow)
    state = RuntimeState(ir, "start", 0, {})
    state.apply(loop.initialize(ir, state))
    while state.ready:
        key = state.ready.popleft()
        occurrence = state.occurrences[key]
        occurrence.status = "running"
        value = next(iter(state.incoming(occurrence).values()), 0)
        state.consume_inputs(occurrence)
        if occurrence.node_id == "h":
            value += 1
            choices = {"back" if value < 3 else "next-h"}
        else:
            choices = {edge.id for edge in ir.outgoing(occurrence.node_id)}
        occurrence.status = "completed"
        state.settle_completed_route(
            occurrence, value, loop.complete(ir, state, key, choices)
        )
        if not occurrence.scope:
            assert key not in state.occurrences
    assert state.observation.outputs == {"end": 3}
    assert state.occurrences == {}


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
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["join"] == 2


@pytest.mark.parametrize("response_only", [False, True], ids=["resume", "respond"])
async def test_suspended_loop_body_can_resolve_join_after_multiple_iterations(
    response_only: bool,
) -> None:
    visits = []

    def suspend(value: int) -> Suspension:
        visits.append(value)
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, response: int) -> int:
        return value + response

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 5

    def leave(ctx: ConditionContext) -> bool:
        return ctx.output >= 5

    def join(ctx: InputMappingContext) -> int:
        return ctx.incoming["direct"] + ctx.incoming["exit"]

    echo = Operator("identity", identity)
    workflow = Workflow(
        "suspended-loop-join",
        (
            Node("start", echo),
            Node("header", echo),
            Node(
                "body", Operator("suspend", suspend, continuations={"finish": finish})
            ),
            Node("join", echo, input_mapping=join),
        ),
        (
            Edge("enter", "start", "header"),
            Edge("direct", "start", "join"),
            Edge("body", "header", "body"),
            Edge("back", "body", "header", again),
            Edge("exit", "body", "join", leave),
        ),
    )
    inv = Invocation(workflow, input=1)
    first = await inv.run()
    assert (
        first.state.status == "suspended" and first.outputs == {} and first.errors == ()
    )
    batch = {next(iter(first.state.suspensions)): 2}
    if response_only:
        inv.respond(batch)
        assert visits == [1]
        second = await inv.run()
    else:
        second = await inv.resume(batch)
    assert (
        second.state.status == "suspended"
        and second.outputs == {}
        and second.errors == ()
    )
    result = await inv.resume({next(iter(second.state.suspensions)): 2})
    assert result.outputs == {"join": 6} and visits == [1, 3]


@pytest.mark.parametrize("edge_failure", [False, True])
async def test_suspended_branch_inside_failed_loop_can_finish_current_iteration(
    edge_failure: bool,
) -> None:
    resumed = []
    local = []

    def suspend(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def route_again(value: int, response: int) -> int:
        resumed.append(value + response)
        return value + response

    def fail(value: int) -> int:
        raise ValueError("loop body failed")

    def fail_route(ctx: ConditionContext) -> bool:
        fail(ctx.output)
        return False

    def current_round(value: int) -> int:
        local.append(value)
        return value

    def join() -> int:
        pytest.fail("The failed branch must prevent the join from executing.")

    echo = Operator("echo", identity)
    op = Operator("request", suspend, continuations={"finish": route_again})
    inv = Invocation(
        Workflow(
            "failed-loop",
            (
                Node("start", echo),
                Node("header", echo),
                Node("peer", op),
                Node("bad", echo if edge_failure else Operator("bad", fail)),
                Node("join", Operator("join", join)),
                Node("exit", echo),
                *(
                    (Node("local", Operator("local", current_round)),)
                    if edge_failure
                    else ()
                ),
            ),
            (
                Edge("enter", "start", "header"),
                Edge("peer", "header", "peer"),
                Edge("bad", "header", "bad"),
                Edge("after-peer", "peer", "join"),
                Edge("after-bad", "bad", "join", fail_route if edge_failure else None),
                Edge("retry", "join", "header", route),
                Edge("leave", "join", "exit", reject),
                *(
                    (
                        Edge("after-bad-local", "bad", "local"),
                        Edge("after-local", "local", "join"),
                    )
                    if edge_failure
                    else ()
                ),
            ),
            failure_policy="continue_running_branch",
        ),
        input=1,
    )
    state = inv._state
    pending = await inv.run()
    assert pending.state.status == "suspended"
    assert [(error.node_id, error.message) for error in pending.errors] == [
        ("bad", "loop body failed"),
    ]
    [scope] = state.active_by_scope
    assert state.active_by_scope[scope] == 1
    assert scope in state.failed_scopes
    bad = state.occurrences["bad", scope]
    assert bad.status == ("completed" if edge_failure else "failed")
    assert pending.errors[0].edge_id == ("after-bad" if edge_failure else None)
    assert pending.errors[0].scope == (("retry", 1),)
    assert local == ([1] if edge_failure else [])
    finished = await inv.resume({next(iter(pending.state.suspensions)): 3})
    assert finished.state.status == "failed" and finished.errors == pending.errors
    assert finished.state.suspensions == {} and finished.outputs == {}
    assert resumed == [4]
    assert not state.failed_loop_roots and not state.active_by_scope


@pytest.mark.parametrize("conflict", [False, True])
async def test_failed_exit_allows_current_round_work_and_preserves_real_loop_errors(
    conflict: bool,
) -> None:
    seen = []

    def fail_exit(ctx: ConditionContext) -> bool:
        raise ValueError("loop exit Condition failed")

    def work(value: int) -> int:
        seen.append(value)
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "mixed-loop-exit",
        (
            Node("start", op),
            Node("header", op),
            Node("body", Operator("work", work)),
            Node("bad-exit", op),
            Node("other-exit", op),
        ),
        (
            Edge("enter", "start", "header"),
            Edge("body", "header", "body", route),
            Edge("broken", "header", "bad-exit", fail_exit),
            Edge("outside", "header", "other-exit", route if conflict else reject),
            Edge("back", "body", "header"),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed" and result.outputs == {}
    assert seen == ([] if conflict else [1])
    error, *scheduler_errors = result.errors
    assert (error.node_id, error.edge_id, error.scope) == (
        "header",
        "broken",
        (("back", 1),),
    )
    assert [(item.phase, item.edge_id, item.code) for item in scheduler_errors] == (
        [("scheduler", None, "LOOP_CONTROL_CONFLICT")] if conflict else []
    )


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("failure_first", [False, True])
async def test_failed_loop_preserves_confirmed_boundary_conflicts(
    resumed: bool, failure_first: bool
) -> None:
    def ask() -> Suspension:
        return RuntimeAPI.current().suspend(request=1, output=1)

    def answer(value: int, response: int) -> int:
        return value + response

    def latch() -> int:
        return 1

    def fail_exit(ctx: ConditionContext) -> bool:
        raise ValueError("additional exit failed")

    source = "choose-exit" if resumed else "latch"
    failed_edge = Edge("broken", source, "broken-exit", fail_exit)
    nodes = (
        *(
            Node(name, Operator("identity", identity))
            for name in (
                "start",
                "header",
                "choose-exit",
                "end",
                "broken-exit",
            )
        ),
        Node(
            "latch",
            Operator("ask", ask, continuations={"answer": answer})
            if resumed
            else Operator("latch", latch),
        ),
    )
    edges = (
        Edge("enter", "start", "header"),
        Edge("choose", "header", "choose-exit"),
        Edge("body", "header", "latch"),
        Edge("selected-exit", "choose-exit", "end", route),
        Edge("skip-latch", "choose-exit", "latch", reject),
        Edge("back", "latch", "header", route),
    )
    edges = (failed_edge, *edges) if failure_first else (*edges, failed_edge)
    workflow = Workflow(
        "mixed-boundary-conflict",
        nodes,
        edges,
        failure_policy="continue_running_branch",
    )
    invocation = Invocation(workflow, input=1)
    state = invocation._state
    async with asyncio.timeout(2):
        result = await invocation.run()
        if resumed:
            assert result.state.status == "suspended"
            assert [error.edge_id for error in result.errors] == ["broken"]
            [choices] = state.failed_scope_choices.values()
            assert choices.condition_failed and choices.edge_ids == {"selected-exit"}
            assert not state.boundaries and not state.outputs and not state.consumers
            [key] = result.state.suspensions
            result = await invocation.resume({key: 7})
    assert result.state.status == "failed" and result.outputs == {}
    error, conflict = result.errors
    assert (error.node_id, error.edge_id, error.phase) == (
        source,
        "broken",
        "condition",
    )
    assert (conflict.phase, conflict.edge_id, conflict.code) == (
        "scheduler",
        None,
        "LOOP_BACK_EXIT_CONFLICT",
    )
    assert not state.failed_scope_choices


async def test_inner_suspension_preserves_self_and_outer_back_edges() -> None:
    visited = []

    def suspend(value: int) -> Suspension:
        visited.append(value)
        return RuntimeAPI.current().suspend(request=value, output=value)

    def respond(value: int, step: int) -> int:
        return value + step

    def inner(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0

    def outer(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0 and ctx.output < 6

    def done(ctx: ConditionContext) -> bool:
        return ctx.output == 6

    echo = Operator("echo", identity)
    workflow = Workflow(
        "nested-suspensions",
        (
            Node("start", echo),
            Node("outer", echo),
            Node(
                "inner", Operator("wait", suspend, continuations={"respond": respond})
            ),
            Node("end", echo),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("inner", "outer", "inner"),
            Edge("repeat-inner", "inner", "inner", inner),
            Edge("repeat-outer", "inner", "outer", outer),
            Edge("end", "inner", "end", done),
        ),
    )
    inv = Invocation(workflow, input=0)
    result = await inv.run()
    requests = []
    for _ in range(6):
        assert result.state.status == "suspended" and not result.errors
        [key] = result.state.suspensions
        requests.append(key)
        result = await inv.resume({key: 1})
    assert len(set(requests)) == 6
    assert result.outputs == {"end": 6} and visited == list(range(6))


async def test_suspended_loop_does_not_hide_an_unresolvable_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    complete = loop.complete

    def lose_header_exit(workflow, state, key, selected):
        delta = complete(workflow, state, key, selected)
        return replace(
            delta,
            boundary_resolutions=tuple(
                record
                for record in delta.boundary_resolutions
                if record.edge_id != "header-exit"
            ),
        )

    monkeypatch.setattr(loop, "complete", lose_header_exit)

    def suspend(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def finish(value: int, reply: int) -> int:
        return value + reply

    def end() -> int:
        return 7

    echo = Operator("echo", identity)
    workflow = Workflow(
        "loop-boundary-stall",
        (
            Node("start", echo),
            Node("header", echo),
            Node(
                "body", Operator("suspend", suspend, continuations={"finish": finish})
            ),
            Node("exit", Operator("end", end)),
        ),
        (
            Edge("enter", "start", "header"),
            Edge("body", "header", "body"),
            Edge("header-exit", "header", "exit", reject),
            Edge("back", "body", "header", reject),
            Edge("exit", "body", "exit", route),
        ),
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed" and result.state.suspensions == {}
    assert [error.type for error in result.errors] == ["WorkflowStalled"]


async def test_pause_on_committed_back_edge_preserves_the_next_iteration() -> None:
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

    def leave(ctx: ConditionContext) -> bool:
        return ctx.output >= 3

    echo = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "pause-loop",
            (
                Node("start", echo),
                Node("head", Operator("iterate", iterate)),
                Node("exit", echo),
            ),
            (
                Edge("enter", "start", "head"),
                Edge("back", "head", "head", repeat),
                Edge("exit", "head", "exit", leave),
            ),
        ),
        input=0,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        pause = tasks.create_task(invocation.pause())
        await asyncio.sleep(0)
        assert invocation.result.state.status == "pausing"
        release.set()
    boundary = drive.result()
    assert boundary is pause.result() and boundary.state.status == "paused"
    assert seen == [0]
    assert (await invocation.run()).outputs == {"exit": 3}
    assert seen == [0, 1, 2]
