"""Context bindings edit owned snapshots without mutating prior values."""

from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Node,
    Operator,
    OutputBindingContext,
    Runtime,
    Workflow,
)


def identity(value: int) -> int:
    return value


async def test_binding_can_assign_frozen_output_then_edit_without_aliasing() -> None:
    def produce(value: int) -> dict[str, list[dict[str, int]]]:
        return {"items": [{"n": value}, {"n": 2}]}

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context["copy"] = ctx.output
        ctx.context["copy"]["items"][-1]["n"] += 3
        ctx.context["copy"]["items"].insert(1, ctx.output["items"][0])
        ctx.context["copy"]["items"][1]["n"] += 4

    def verify(ctx: ConditionContext) -> bool:
        assert [item["n"] for item in ctx.output["items"]] == [1, 2]
        assert [item["n"] for item in ctx.context["copy"]["items"]] == [1, 5, 5]
        return True

    workflow = Workflow(
        "assigned-snapshot",
        (
            Node("produce", Operator("produce", produce), output_binding=bind),
            Node("done", Operator("produce", read_result), input_mapping=copy_result),
        ),
        (Edge("next", "produce", "done", verify),),
    )
    result = await Runtime().run(workflow, input=1)
    assert result.output == [1, 5, 5]


def copy_result(ctx: InputMappingContext) -> list[int]:
    return [item["n"] for item in ctx.context["copy"]["items"]]


def read_result(value: list[int]) -> list[int]:
    return value


async def test_list_reads_and_local_edits_preserve_previous_context_snapshots() -> None:
    snapshots = []

    def capture(ctx: ConditionContext) -> bool:
        snapshots.append(ctx.context["items"])
        return True

    def read(ctx: OutputBindingContext) -> None:
        assert ctx.context["items"][0]["values"][0] == 1

    def update(ctx: OutputBindingContext) -> None:
        ctx.context["items"][0]["values"].append(2)

    op = Operator("id", identity)
    workflow = Workflow(
        "snapshots",
        (
            Node("open", op),
            Node("read", op, output_binding=read),
            Node("update", op, output_binding=update),
            Node("done", op),
        ),
        (
            Edge("one", "open", "read", capture),
            Edge("two", "read", "update", capture),
            Edge("three", "update", "done", capture),
        ),
    )
    initial = [{"values": [1]}, {"values": [9]}]
    result = await Runtime().run(workflow, input=1, context={"items": initial})
    assert result.status == "completed", result.error
    before, after_read, after_write = snapshots
    assert before is after_read
    assert before[1] is after_write[1]
    assert tuple(before[0]["values"]) == (1,)
    assert tuple(after_write[0]["values"]) == (1, 2)
    assert initial[0]["values"] == [1]
