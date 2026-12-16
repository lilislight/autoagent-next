"""Public graph and invocation behavior."""

import asyncio
from typing import cast

import pytest

from autoagent.core import (
    ConditionContext,
    ContextPatch,
    ContractError,
    Edge,
    FailurePolicy,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)
from autoagent.core.runtime import runtime as runtime_module
from autoagent.core.runtime.state import Occurrence, OccurrenceStatus, RuntimeState
from autoagent.core.scheduler.models import OccurrencePlan


def identity(value: int) -> int:
    return value


def increment(value: int) -> int:
    return value + 1


def choose_never(ctx: ConditionContext) -> bool:
    return False


def test_workflow_compiler_rejects_unknown_failure_policy() -> None:
    nodes = (Node("run", Operator("identity", identity)),)
    assert (
        WorkflowCompiler().compile(Workflow("default", nodes, ())).failure_policy
        == "fail_fast"
    )
    invalid = Workflow("invalid", nodes, (), failure_policy="continue")
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(invalid)
    assert caught.value.code == "FAILURE_POLICY_INVALID"


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
@pytest.mark.parametrize("binding_fails", [False, True])
async def test_failure_policy_controls_running_peer_and_its_successor(
    policy: FailurePolicy, binding_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    failure_seen = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    events = []
    observed: dict[str, Occurrence] = {}

    class ObservedState(RuntimeState):
        def _add(self, plan: OccurrencePlan, status: OccurrenceStatus) -> None:
            super()._add(plan, status)
            observed[plan.node_id] = self.occurrences[plan.id]

    monkeypatch.setattr(runtime_module, "RuntimeState", ObservedState)

    async def peer(value: int) -> int:
        started.set()
        try:
            await release.wait()
            events.append("peer-returned")
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            await asyncio.sleep(0)
            events.append("peer-cleaned")
        return value

    async def fail_after_peer_starts(value: int) -> int:
        await started.wait()
        return value

    def publish(ctx: OutputBindingContext) -> ContextPatch:
        if binding_fails:
            failure_seen.set()
            raise ValueError("binding failed")
        return ContextPatch(set={"published": ctx.output})

    def reject(ctx: ConditionContext) -> bool:
        failure_seen.set()
        raise ValueError("route evaluation failed")

    def peer_binding(ctx: OutputBindingContext) -> ContextPatch:
        assert ctx.context.get("published") == (None if binding_fails else 7)
        events.append("peer-committed")
        return ContextPatch(set={"peer-output": ctx.output})

    def peer_condition(ctx: ConditionContext) -> bool:
        events.append("peer-condition")
        if policy == "continue_running_node":
            raise ValueError("routing during failure drain")
        assert ctx.context["peer-output"] == 7
        return True

    def tail(value: int) -> int:
        events.append("successor")
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "peer-after-failure",
        (
            Node("start", op),
            Node(
                "failing",
                Operator("failing", fail_after_peer_starts),
                output_binding=publish,
            ),
            Node("peer", Operator("peer", peer), output_binding=peer_binding),
            Node("failed-tail", Operator("tail", tail)),
            Node("peer-tail", Operator("tail", tail)),
        ),
        (
            Edge("fail", "start", "failing"),
            Edge("peer", "start", "peer"),
            Edge("failed-tail", "failing", "failed-tail", reject),
            Edge("peer-tail", "peer", "peer-tail", peer_condition),
        ),
        failure_policy=policy,
    )
    ir = WorkflowCompiler().compile(workflow)
    assert ir.failure_policy == policy
    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as tasks:
            run = tasks.create_task(Invocation(ir, input=7).run())
            await failure_seen.wait()
            if policy == "fail_fast":
                await cancelled.wait()
            else:
                release.set()
    result = run.result()
    assert result.state.status == "failed"
    assert result.outputs == (
        {"peer-tail": 7} if policy == "continue_running_branch" else {}
    )
    assert (result.errors[0].node_id, result.errors[0].phase) == (
        "failing",
        "output_binding" if binding_fails else "condition",
    )
    assert len(result.errors) == 1
    assert result.errors[0].edge_id == (None if binding_fails else "failed-tail")
    assert observed["failing"].status == ("failed" if binding_fails else "completed")
    if policy == "fail_fast":
        assert events == ["peer-cleaned"]
        assert observed["peer"].status == "cancelled"
    else:
        assert observed["peer"].status == "completed"
        assert events == ["peer-returned", "peer-cleaned", "peer-committed"] + (
            ["peer-condition", "successor"]
            if policy == "continue_running_branch"
            else []
        )
    if policy != "continue_running_branch":
        assert "peer-tail" not in observed


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_completion_batch_respects_commit_order_and_terminal_occurrences(
    policy: FailurePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: dict[str, Occurrence] = {}
    returned = []
    committed = []

    class ObservedState(RuntimeState):
        def _add(self, plan: OccurrencePlan, status: OccurrenceStatus) -> None:
            super()._add(plan, status)
            observed[plan.node_id] = self.occurrences[plan.id]

    monkeypatch.setattr(runtime_module, "RuntimeState", ObservedState)

    def succeed(value: int) -> int:
        returned.append("success")
        return value

    def fail_first(value: int) -> int:
        raise ValueError("first")

    def fail_second(value: int) -> int:
        raise TypeError("second")

    def bind(ctx: OutputBindingContext) -> None:
        committed.append(ctx.output)

    success = Operator("success", succeed)
    workflow = Workflow(
        "completion-batch",
        (
            Node("start", Operator("identity", identity)),
            Node("first-success", success, output_binding=bind),
            Node("first-failure", Operator("fail-first", fail_first)),
            Node("second-failure", Operator("fail-second", fail_second)),
            Node("last-success", success, output_binding=bind),
            Node("newly-ready", success),
        ),
        (
            Edge("early", "start", "first-success"),
            Edge("fail-first", "start", "first-failure"),
            Edge("fail-second", "start", "second-failure"),
            Edge("late", "start", "last-success"),
            Edge("ready", "first-success", "newly-ready"),
        ),
        failure_policy=policy,
    )
    result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].message) == (
        "first-failure",
        "first",
    )
    assert [error.node_id for error in result.errors] == (
        ["first-failure"]
        if policy == "fail_fast"
        else ["first-failure", "second-failure"]
    )
    assert (
        result.outputs
        == {
            "fail_fast": {},
            "continue_running_node": {"last-success": 1},
            "continue_running_branch": {"last-success": 1, "newly-ready": 1},
        }[policy]
    )
    assert observed["start"].status == observed["first-success"].status == "completed"
    assert observed["first-failure"].status == "failed"
    assert observed["second-failure"].status == (
        "cancelled" if policy == "fail_fast" else "failed"
    )
    assert observed["last-success"].status == (
        "cancelled" if policy == "fail_fast" else "completed"
    )
    assert observed["newly-ready"].status == (
        "completed" if policy == "continue_running_branch" else "cancelled"
    )
    assert len(returned) == (3 if policy == "continue_running_branch" else 2)
    assert committed == ([1] if policy == "fail_fast" else [1, 1])


async def test_failed_input_mapping_blocks_its_route_and_control_join() -> None:
    visited = []

    def fail_mapping(ctx: InputMappingContext) -> int:
        raise ValueError("mapping failed")

    def forbidden(value: int) -> int:
        visited.append("blocked operator")
        raise AssertionError("Operator depends on a failed input")

    def forbidden_condition(ctx: ConditionContext) -> bool:
        visited.append("blocked condition")
        raise AssertionError("Failed output cannot be routed")

    def join() -> int:
        visited.append("blocked join")
        raise AssertionError("Control join depends on a failed branch")

    def tail(value: int) -> int:
        visited.append(value)
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "failed-input-mapping",
        (
            Node("start", op),
            Node(
                "failed", Operator("forbidden", forbidden), input_mapping=fail_mapping
            ),
            Node("skipped", Operator("forbidden", forbidden)),
            Node("healthy", op),
            Node("join", Operator("join", join)),
            Node("blocked", Operator("forbidden", forbidden)),
            Node("tail", Operator("tail", tail)),
        ),
        (
            Edge("fail", "start", "failed"),
            Edge("skip", "start", "skipped", choose_never),
            Edge("healthy", "start", "healthy"),
            Edge("failed-join", "failed", "join", forbidden_condition),
            Edge("skipped-join", "skipped", "join"),
            Edge("healthy-join", "healthy", "join"),
            Edge("blocked", "join", "blocked"),
            Edge("tail", "healthy", "tail"),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].phase) == (
        "failed",
        "input_mapping",
    )
    assert visited == [1]


@pytest.mark.parametrize("selected", [True, False])
async def test_join_waits_for_selected_predecessors_and_ignores_skips(
    selected: bool,
) -> None:
    async def slow(value: int) -> int:
        await asyncio.sleep(0)
        return value * 10

    def combine(ctx: InputMappingContext) -> int:
        assert list(ctx.incoming) == (
            ["left-join", "right-join"] if selected else ["left-join"]
        )
        return sum(ctx.incoming.values())

    def choose_right(ctx: ConditionContext) -> bool:
        return selected

    workflow = Workflow(
        "diamond",
        (
            Node("entry", Operator("identity", identity)),
            Node("left", Operator("increment", increment)),
            Node("right", Operator("slow", slow)),
            Node("join", Operator("identity", identity), input_mapping=combine),
        ),
        (
            Edge("entry-left", "entry", "left"),
            Edge("entry-right", "entry", "right", choose_right),
            Edge("left-join", "left", "join"),
            Edge("right-join", "right", "join"),
        ),
    )
    result = await Invocation(workflow, input=2).run()
    assert result.state.status == "completed"
    assert result.outputs["join"] == (23 if selected else 3)


async def test_multi_entry_and_multi_exit_distinguish_skips_and_none() -> None:
    def nothing(value: int) -> None:
        return None

    workflow = Workflow(
        "entry-and-exit",
        tuple(
            Node(name, Operator(name, handler))
            for name, handler in (
                ("first", identity),
                ("second", identity),
                ("a", nothing),
                ("b", increment),
                ("c", identity),
            )
        ),
        (
            Edge("first-b", "first", "b"),
            Edge("first-a", "first", "a"),
            Edge("second-c", "second", "c"),
        ),
    )
    with pytest.raises(ValueError, match="explicit entry"):
        await Invocation(workflow, input=3).run()
    with pytest.raises(ValueError, match="structural entry"):
        await Invocation(workflow, input=3, entry="a").run()
    result = await Invocation(workflow, entry="first", input=3).run()
    assert result.outputs == {"a": None, "b": 4}
    assert list(result.outputs) == ["a", "b"]
    assert (await Invocation(workflow, entry="second", input=6).run()).outputs == {
        "c": 6
    }


async def test_isolated_entry_appears_in_outputs_only_when_selected() -> None:
    visited = []

    def isolated(value: int) -> int:
        visited.append(value)
        return value

    op = Operator("identity", identity)
    workflow = Workflow(
        "isolated-entry",
        (
            Node("start", op),
            Node("isolated", Operator("isolated", isolated)),
            Node("end", op),
        ),
        (Edge("connected", "start", "end"),),
    )
    connected = await Invocation(workflow, entry="start", input=3).run()
    assert connected.state.status == "completed", connected.errors
    assert connected.outputs == {"end": 3}
    assert visited == []

    standalone = await Invocation(workflow, entry="isolated", input=5).run()
    assert standalone.state.status == "completed", standalone.errors
    assert standalone.outputs == {"isolated": 5}
    assert visited == [5]


async def test_no_selected_exit_is_a_runtime_failure() -> None:
    operator = Operator("identity", identity)
    workflow = Workflow(
        "no-output",
        (Node("start", operator), Node("end", operator)),
        (Edge("route", "start", "end", choose_never),),
    )
    result = await Invocation(workflow, input=4).run()
    assert result.state.status == "failed"
    assert result.errors[0].type == "WorkflowNoOutput"


async def test_patch_binding_updates_nested_values_for_conditions_and_mappers() -> None:
    original = {"settings": {"items": [1], "old": True}}

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        with pytest.raises(TypeError):
            ctx.context["settings"] = {}  # type: ignore[index]
        current = ctx.context["settings"]
        updated = {k: v for k, v in current.items() if k != "old"}
        updated["items"] = [*current["items"], ctx.output]
        return ContextPatch(set={"settings": updated})

    def condition(ctx: ConditionContext) -> bool:
        values = ctx.context["settings"]
        assert type(values) is dict
        assert "old" not in values
        return tuple(values["items"]) == (1, 3)

    def read_context(ctx: InputMappingContext) -> int:
        return sum(ctx.context["settings"]["items"])

    operator = Operator("identity", identity)
    workflow = Workflow(
        "patch-binding",
        (
            Node("start", operator, output_binding=bind),
            Node("end", operator, input_mapping=read_context),
        ),
        (Edge("route", "start", "end", condition),),
    )
    result = await Invocation(workflow, input=3, context=original).run()
    assert result.outputs["end"] == 4
    assert original == {"settings": {"items": [1], "old": True}}


@pytest.mark.parametrize("binding_fails", [False, True])
async def test_binding_failure_and_condition_failure_do_not_run_successors(
    binding_fails: bool,
) -> None:
    seen = []

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        observed.append(state.occurrences["start", ()])
        assert observed[0].status == "running"
        if binding_fails:
            raise ValueError("binding")
        return ContextPatch(set={"value": ctx.output})

    def broken_condition(ctx: ConditionContext) -> bool:
        assert observed[0].status == "completed"
        seen.append(ctx.context)
        raise ValueError("condition")

    def unexpected(value: int) -> int:
        pytest.fail("Successor ran after failed finalization.")

    observed = []
    invocation = Invocation(
        Workflow(
            "failed-finalization",
            (
                Node("start", Operator("identity", identity), output_binding=bind),
                Node("end", Operator("never", unexpected)),
            ),
            (Edge("guard", "start", "end", broken_condition),),
        ),
        input=5,
    )
    state = invocation._state
    result = await invocation.run()
    assert result.state.status == "failed"
    [error] = result.errors
    if binding_fails:
        assert observed[0].status == "failed"
        assert error.phase == "output_binding" and error.edge_id is None
        assert seen == []
    else:
        assert observed[0].status == "completed"
        assert (error.phase, error.edge_id) == ("condition", "guard")
        assert [dict(item) for item in seen] == [{"value": 5}]


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
@pytest.mark.parametrize(
    "failure", ["none", "first", "after_selection", "non_bool", "multiple"]
)
@pytest.mark.parametrize("eager", [False, True])
async def test_completed_node_settles_mixed_edges_by_failure_policy(
    policy: FailurePolicy, failure: str, eager: bool
) -> None:
    calls = []
    checked = []

    def work(value: int) -> int:
        calls.append("operator")
        return value + 1

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        calls.append("binding")
        return ContextPatch(set={"bound": ctx.output})

    def reject(ctx: ConditionContext) -> bool:
        checked.append("skip")
        return False

    def first(ctx: ConditionContext) -> bool:
        checked.append("first")
        source = state.occurrences["start", ()]
        assert source.status == "completed"
        assert ctx.output == ctx.context["bound"] == 8
        if failure in ("first", "multiple"):
            raise ValueError("first condition failed")
        return True

    def last(ctx: ConditionContext) -> bool:
        checked.append("last")
        if failure == "after_selection":
            raise TypeError("last condition failed")
        if failure == "non_bool":
            return cast(bool, 1)
        return True

    def final(ctx: ConditionContext) -> bool:
        checked.append("final")
        if failure == "multiple":
            raise RuntimeError("final condition failed")
        return False

    op = Operator("identity", identity)
    workflow = Workflow(
        "atomic-outgoing",
        (
            Node(
                "start",
                Operator("work", work),
                output_binding=bind,
                retry=RetryPolicy(3),
            ),
            *(Node(name, op) for name in ("skip", "first", "default", "last", "final")),
        ),
        (
            Edge("skip", "start", "skip", reject),
            Edge("first", "start", "first", first),
            Edge("default", "start", "default"),
            Edge("last", "start", "last", last),
            Edge("final", "start", "final", final),
        ),
        failure_policy=policy,
    )
    invocation = Invocation(workflow, input=7)
    state = invocation._state
    running_loop = asyncio.get_running_loop()
    previous_factory = running_loop.get_task_factory()
    if eager:
        running_loop.set_task_factory(asyncio.eager_task_factory)
    try:
        result = await invocation.run()
    finally:
        running_loop.set_task_factory(previous_factory)
    assert calls == ["operator", "binding"]
    expected_errors = {
        "none": [],
        "first": [("first", "ValueError")],
        "after_selection": [("last", "TypeError")],
        "non_bool": [("last", "ContractError")],
        "multiple": [("first", "ValueError"), ("final", "RuntimeError")],
    }[failure]
    expected_checks = ["skip", "first", "last", "final"]
    expected_outputs = {"first": 8, "default": 8, "last": 8}
    for edge_id, _ in expected_errors:
        expected_outputs.pop(edge_id, None)
    if expected_errors and policy != "continue_running_branch":
        expected_errors = expected_errors[:1]
        expected_checks = expected_checks[
            : expected_checks.index(expected_errors[0][0]) + 1
        ]
        expected_outputs = {}
    assert checked == expected_checks
    assert result.state.status == ("completed" if failure == "none" else "failed")
    assert result.outputs == expected_outputs
    assert [(error.edge_id, error.type) for error in result.errors] == expected_errors
    assert all(
        (error.node_id, error.phase, error.scope) == ("start", "condition", ())
        for error in result.errors
    )


@pytest.mark.parametrize("failure_first", [False, True])
async def test_failed_edge_blocks_its_join_but_releases_a_same_source_branch(
    failure_first: bool,
) -> None:
    def fail(ctx: ConditionContext) -> bool:
        raise ValueError("broken input to Join")

    def forbidden(ctx: InputMappingContext) -> int:
        pytest.fail("Join with a failed dependency ran.")

    op = Operator("identity", identity)
    outgoing = (Edge("good", "start", "good"), Edge("bad", "start", "join", fail))
    if failure_first:
        outgoing = outgoing[::-1]
    workflow = Workflow(
        "mixed-join",
        (
            Node("start", op),
            Node("good", op),
            Node("join", op, input_mapping=forbidden),
            Node("side", op),
        ),
        (*outgoing, Edge("good-join", "good", "join"), Edge("side", "good", "side")),
        failure_policy="continue_running_branch",
    )
    result = await Invocation(workflow, input=19).run()
    assert result.state.status == "failed"
    [error] = result.errors
    assert error.edge_id == "bad"
    assert result.outputs == {"side": 19}


@pytest.mark.parametrize("phase", ["output_binding", "condition"])
async def test_parallel_finalization_failure_waits_for_sibling_cleanup(
    phase: str,
) -> None:
    started = asyncio.Event()
    events = []

    async def waiting(value: int) -> int:
        events.append("started")
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        finally:
            await asyncio.sleep(0)
            events.append("cleaned")
        return value

    async def fail_after_sibling_starts(value: int) -> int:
        await started.wait()
        return value

    def broken_binding(ctx: OutputBindingContext) -> None:
        events.append("output_binding")
        raise ValueError("binding failed")

    def broken_condition(ctx: ConditionContext) -> bool:
        events.append("condition")
        raise ValueError("condition failed")

    op = Operator("identity", identity)
    workflow = Workflow(
        "parallel-finalization",
        (
            Node("entry", op),
            Node("waiting", Operator("waiting", waiting)),
            Node(
                "broken",
                Operator("broken", fail_after_sibling_starts),
                output_binding=broken_binding if phase == "output_binding" else None,
            ),
            Node("end", op),
        ),
        (
            Edge("parallel", "entry", "waiting"),
            Edge("failing", "entry", "broken"),
            Edge(
                "after",
                "broken",
                "end",
                broken_condition if phase == "condition" else None,
            ),
        ),
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=1).run()
    assert result.state.status == "failed"
    assert (
        result.errors[0].node_id,
        result.errors[0].phase,
        result.errors[0].type,
    ) == (
        "broken",
        phase,
        "ValueError",
    )
    assert events == ["started", phase, "cancelled", "cleaned"]


async def test_parallel_bindings_read_latest_context_in_completion_order() -> None:
    fast_done = asyncio.Event()

    async def slow(value: int) -> int:
        await fast_done.wait()
        return 2

    def fast(value: int) -> int:
        return 1

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        order = [*ctx.context.get("order", ()), ctx.output]
        if ctx.output == 1:
            fast_done.set()
        return ContextPatch(set={"order": order})

    def joined(ctx: InputMappingContext) -> list[int]:
        return list(ctx.context["order"])

    def list_identity(value: list[int]) -> list[int]:
        return value

    workflow = Workflow(
        "parallel-binding",
        (
            Node("entry", Operator("identity", identity)),
            Node("slow", Operator("slow", slow), output_binding=bind),
            Node("fast", Operator("fast", fast), output_binding=bind),
            Node("join", Operator("list", list_identity), input_mapping=joined),
        ),
        (
            Edge("es", "entry", "slow"),
            Edge("ef", "entry", "fast"),
            Edge("sj", "slow", "join"),
            Edge("fj", "fast", "join"),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.outputs["join"] == [1, 2]
    assert result.context == {"order": [1, 2]}


async def test_zero_argument_entry_is_distinct_from_explicit_none() -> None:
    def start() -> int:
        return 1

    workflow = Workflow("zero", (Node("start", Operator("start", start)),), ())
    assert (await Invocation(workflow).run()).outputs["start"] == 1
    with pytest.raises(ContractError, match="zero-argument"):
        await Invocation(workflow, input=None).run()


def test_compile_allows_different_business_annotations_and_rejects_async_hooks() -> (
    None
):
    def string_input(value: str) -> str:
        return value

    async def async_condition(ctx: ConditionContext) -> bool:
        return True

    nodes = (
        Node("entry", Operator("int", identity)),
        Node("end", Operator("str", string_input)),
    )
    compiler = WorkflowCompiler()
    ir = compiler.compile(Workflow("direct", nodes, (Edge("go", "entry", "end"),)))
    assert ir.node("entry").output_type is int
    assert ir.node("end").contract.input is str
    with pytest.raises(WorkflowCompileError, match="synchronous"):
        compiler.compile(
            Workflow(
                "wrong-hook", nodes, (Edge("go", "entry", "end", async_condition),)
            )
        )


async def test_zero_argument_control_node_joins_multiple_predecessors() -> None:
    def finish() -> int:
        return 42

    op = Operator("id", identity)
    workflow = Workflow(
        "control-join",
        (
            Node("entry", op),
            Node("left", op),
            Node("right", op),
            Node("end", Operator("finish", finish)),
        ),
        (
            Edge("a", "entry", "left"),
            Edge("b", "entry", "right"),
            Edge("l", "left", "end"),
            Edge("r", "right", "end"),
        ),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.outputs["end"] == 42
