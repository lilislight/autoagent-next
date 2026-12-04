"""Public graph and invocation behavior."""

import asyncio

import pytest

from autoagent.core import (
    ConditionContext,
    ContractError,
    Edge,
    InputMappingContext,
    Node,
    Operator,
    OutputBindingContext,
    Runtime,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def identity(value: int) -> int:
    return value


def increment(value: int) -> int:
    return value + 1


def choose_never(ctx: ConditionContext) -> bool:
    return False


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
    result = await Runtime().run(workflow, input=2)
    assert result.status == "completed"
    assert result.output == (23 if selected else 3)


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
    runtime = Runtime()
    with pytest.raises(ValueError, match="explicit entry"):
        await runtime.run(workflow, input=3)
    with pytest.raises(ValueError, match="structural entry"):
        await runtime.run(workflow, input=3, entry="a")
    result = await runtime.run(workflow, entry="first", input=3)
    assert result.output == {"a": None, "b": 4}
    assert list(result.output) == ["a", "b"]
    assert (await runtime.run(workflow, entry="second", input=6)).output == {"c": 6}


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
    runtime = Runtime()
    connected = await runtime.run(workflow, entry="start", input=3)
    assert connected.status == "completed", connected.error
    assert connected.output == {"end": 3}
    assert visited == []

    standalone = await runtime.run(workflow, entry="isolated", input=5)
    assert standalone.status == "completed", standalone.error
    assert standalone.output == {"isolated": 5}
    assert visited == [5]


async def test_no_selected_exit_is_a_runtime_failure() -> None:
    operator = Operator("identity", identity)
    workflow = Workflow(
        "no-output",
        (Node("start", operator), Node("end", operator)),
        (Edge("route", "start", "end", choose_never),),
    )
    result = await Runtime().run(workflow, input=4)
    assert result.status == "failed"
    assert result.error.type == "WorkflowNoOutput"


async def test_direct_binding_updates_nested_values_for_conditions_and_mappers() -> (
    None
):
    original = {"settings": {"items": [1], "old": True}}
    retained = []

    def bind(ctx: OutputBindingContext) -> None:
        retained.append(ctx.context)
        ctx.context["settings"]["items"].append(ctx.output)
        del ctx.context["settings"]["old"]

    def condition(ctx: ConditionContext) -> bool:
        values = ctx.context["settings"]
        assert "old" not in values
        with pytest.raises(TypeError):
            values["old"] = True
        return tuple(values["items"]) == (1, 3)

    def read_context(ctx: InputMappingContext) -> int:
        return sum(ctx.context["settings"]["items"])

    operator = Operator("identity", identity)
    workflow = Workflow(
        "direct-binding",
        (
            Node("start", operator, output_binding=bind),
            Node("end", operator, input_mapping=read_context),
        ),
        (Edge("route", "start", "end", condition),),
    )
    result = await Runtime().run(workflow, input=3, context=original)
    assert result.output == 4
    assert original == {"settings": {"items": [1], "old": True}}
    retained[0]["settings"]["items"].append(9)
    assert original["settings"]["items"] == [1]


async def test_binding_failure_and_condition_failure_do_not_run_successors() -> None:
    seen = []

    def broken_binding(ctx: OutputBindingContext) -> None:
        ctx.context["value"] = ctx.output
        raise ValueError("binding")

    def good_binding(ctx: OutputBindingContext) -> None:
        ctx.context["value"] = ctx.output

    def broken_condition(ctx: ConditionContext) -> bool:
        seen.append(ctx.context)
        raise ValueError("condition")

    def unexpected(value: int) -> int:
        pytest.fail("Successor ran after failed finalization.")

    for binding, phase in (
        (broken_binding, "output_binding"),
        (good_binding, "condition"),
    ):
        workflow = Workflow(
            "failed-finalization",
            (
                Node("start", Operator("identity", identity), output_binding=binding),
                Node("end", Operator("never", unexpected)),
            ),
            (Edge("guard", "start", "end", broken_condition),),
        )
        result = await Runtime().run(workflow, input=5)
        assert result.status == "failed"
        assert result.error.phase == phase
    assert [dict(item) for item in seen] == [{"value": 5}]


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
        result = await Runtime().run(workflow, input=1)
    assert result.status == "failed"
    assert (result.error.node_id, result.error.phase, result.error.type) == (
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

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context.setdefault("order", []).append(ctx.output)
        if ctx.output == 1:
            fast_done.set()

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
    result = await Runtime().run(workflow, input=0)
    assert result.output == [1, 2]


async def test_zero_argument_entry_is_distinct_from_explicit_none() -> None:
    def start() -> int:
        return 1

    workflow = Workflow("zero", (Node("start", Operator("start", start)),), ())
    assert (await Runtime().run(workflow)).output == 1
    with pytest.raises(ContractError, match="zero-argument"):
        await Runtime().run(workflow, input=None)


def test_compile_rejects_incompatible_connection_and_async_hooks() -> None:
    def string_input(value: str) -> str:
        return value

    async def async_condition(ctx: ConditionContext) -> bool:
        return True

    nodes = (
        Node("entry", Operator("int", identity)),
        Node("end", Operator("str", string_input)),
    )
    compiler = WorkflowCompiler()
    with pytest.raises(WorkflowCompileError, match="incompatible"):
        compiler.compile(Workflow("mismatch", nodes, (Edge("go", "entry", "end"),)))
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
    result = await Runtime().run(workflow, input=0)
    assert result.output == 42
