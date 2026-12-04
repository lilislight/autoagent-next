"""Context bindings edit owned snapshots without mutating prior values."""

import pytest

from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
)
from autoagent.core.values import commit_context, edit_context, prepare_context


def identity(value: int) -> int:
    return value


def test_context_list_edits_compare_by_value_with_lists_and_snapshots() -> None:
    original = {"items": [1, [2, 3], {"nested": [4]}]}
    base = prepare_context(original)
    edit = edit_context(base)
    items = edit["items"]

    assert items == original["items"]
    assert original["items"] == items
    assert items == base["items"]
    assert base["items"] == items
    assert items == edit_context(base)["items"]
    assert edit == original
    assert original == edit
    assert items != [1, [2, 3], {"nested": [5]}]
    assert items != original["items"][:-1]
    assert items != tuple(original["items"])
    assert commit_context(edit) is base


def test_context_list_indices_and_mapping_mutations_commit_owned_values() -> None:
    original = {"items": [{"n": 1}, {"n": 2}], "replace": {"items": [0]}, "drop": [6]}
    base = prepare_context(original)
    edit = edit_context(base)
    items = edit["items"]
    replacement_item = {"n": 9}

    assert items[-1] == {"n": 2}
    items[-1]["n"] = 8
    items[-2] = replacement_item
    assert items[0] == {"n": 9}
    assert items[1] == {"n": 8}
    with pytest.raises(IndexError):
        items[-3] = {"n": 0}
    items.append({"n": 3})
    items[-1] = {"n": 4}
    assert items[-1] == {"n": 4}

    del edit["replace"]
    with pytest.raises(KeyError, match="replace"):
        edit["replace"]
    replacement_mapping = {"items": [7]}
    edit["replace"] = replacement_mapping
    assert edit.setdefault("replace", {"items": []}) == replacement_mapping
    added = edit.setdefault("added", [])
    added.append(10)
    assert edit.pop("drop") == [6]
    assert edit.pop("absent", None) is None

    committed = commit_context(edit)
    original["items"][0]["n"] = 50
    replacement_item["n"] = 60
    replacement_mapping["items"].append(70)
    added.append(80)

    assert base == {
        "items": [{"n": 1}, {"n": 2}],
        "replace": {"items": [0]},
        "drop": [6],
    }
    assert committed == {
        "items": [{"n": 9}, {"n": 8}, {"n": 4}],
        "replace": {"items": [7]},
        "added": [10],
    }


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
    result = await Invocation(workflow, input=1).run()
    assert result.outputs["done"] == [1, 5, 5]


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
        expected = [{"values": [1]}, {"values": [9]}]
        assert ctx.context["items"] == expected
        assert ctx.context == {"items": expected}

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
    result = await Invocation(workflow, input=1, context={"items": initial}).run()
    assert result.state.status == "completed", result.errors
    before, after_read, after_write = snapshots
    assert before is after_read
    assert before[1] is after_write[1]
    assert tuple(before[0]["values"]) == (1,)
    assert tuple(after_write[0]["values"]) == (1, 2)
    assert initial[0]["values"] == [1]
