"""Regression cases for the Phase 1.1 review."""

import asyncio
import weakref
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContractError,
    Edge,
    InputMappingContext,
    Map,
    Node,
    Operator,
    OperatorContract,
    OutputBindingContext,
    RetryPolicy,
    Runtime,
    Stream,
    StreamContext,
    TimeoutPolicy,
    UnitTimeoutError,
    ValueContract,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


def identity(value: int) -> int:
    return value


class Child(BaseModel):
    count: int

    @field_validator("count")
    @classmethod
    def positive(cls, value: int) -> int:
        if value < 0:
            raise ValueError("negative count")
        return value


class Parent(BaseModel):
    children: list[Child]


class Aliased(BaseModel):
    model_config = ConfigDict(extra="allow")
    left: int = Field(alias="right")
    right: int
    _scratch: list[int] = PrivateAttr(default_factory=list)


@pytest.mark.parametrize("invalid", ["wrong type", -1])
async def test_nested_model_instances_are_revalidated_on_input_and_output(
    invalid: Any,
) -> None:
    def consume(value: Parent) -> int:
        return value.children[0].count

    def produce(value: int) -> Parent:
        return Parent.model_construct(children=[Child.model_construct(count=invalid)])

    unchecked = Parent.model_construct(children=[Child.model_construct(count=invalid)])
    with pytest.raises(ContractError):
        await Runtime().run(single(Operator("consume", consume)), input=unchecked)

    result = await Runtime().run(single(Operator("produce", produce)), input=1)
    assert result.status == "failed"
    assert result.error.phase == "output_contract"


async def test_nested_existing_models_in_raw_container_are_checked() -> None:
    def consume(value: list[Child]) -> int:
        return value[0].count

    with pytest.raises(ContractError, match="count"):
        await Runtime().run(
            single(Operator("consume", consume)),
            input=[Child.model_construct(count="bad")],
        )


async def test_model_aliases_extras_private_defaults_and_readonly_hook_api() -> None:
    original = Aliased.model_validate(
        {"left": 1, "right": 2, "tag": ["value"]}, by_alias=False, by_name=True
    )
    original._scratch.append(99)

    def inspect_value(value: Aliased) -> Aliased:
        assert (value.left, value.right, value.tag) == (1, 2, ["value"])
        assert value._scratch == []
        value._scratch.append(3)
        return value

    def bind(ctx: OutputBindingContext) -> None:
        assert ctx.output == ctx.context["original"]
        assert ctx.output == original
        data = ctx.output.model_dump()
        assert data == {"left": 1, "right": 2, "tag": ["value"]}
        data["tag"].append("caller-owned")
        assert ctx.output.model_dump()["tag"] == ["value"]

    result = await Runtime().run(
        single(Operator("inspect", inspect_value), output_binding=bind),
        input=original,
        context={"original": original},
    )
    assert result.status == "completed", result.error
    assert result.output.model_dump() == original.model_dump()
    assert result.output._scratch == []
    assert original._scratch == [99]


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


async def test_direct_edge_checks_distinct_destination_constraints() -> None:
    def positive(value: Annotated[int, Field(gt=0)]) -> int:
        return value

    workflow = Workflow(
        "destination-constraint",
        (
            Node("source", Operator("identity", identity)),
            Node("end", Operator("positive", positive)),
        ),
        (Edge("value", "source", "end"),),
    )
    result = await Runtime().run(workflow, input=-1)
    assert result.status == "failed"
    assert result.error.phase == "input_contract"


def test_missing_annotations_require_explicit_contracts() -> None:
    def unspecified(value):
        return value

    def unspecified_return(value: int):
        return value

    compiler = WorkflowCompiler()
    with pytest.raises(WorkflowCompileError, match="input requires"):
        compiler.compile(single(Operator("untyped", unspecified)))
    with pytest.raises(WorkflowCompileError, match="output requires"):
        compiler.compile(single(Operator("untyped", unspecified_return)))
    contract = OperatorContract(ValueContract(int), ValueContract(int))
    compiler.compile(single(Operator("explicit", unspecified, contract)))

    with pytest.raises(WorkflowCompileError, match="disagrees"):
        compiler.compile(
            single(
                Operator(
                    "wrong",
                    identity,
                    OperatorContract(ValueContract(float), ValueContract(int)),
                )
            )
        )


def test_generator_mode_mismatch_fails_before_invocation() -> None:
    def wrong(value: int) -> AsyncIterator[int]:
        yield value

    with pytest.raises(WorkflowCompileError, match="synchronous|sync stream"):
        WorkflowCompiler().compile(single(Operator("wrong", wrong)))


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

    def aggregate(ctx: AggregationContext) -> tuple[int, ...]:
        assert ctx.inputs[0] is refs[0]()
        return ctx.outputs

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
    assert result.output == ((1, 1) if aggregate_inputs else [1, 1])
    assert refs[0]() is None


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
            Operator("process", process),
            timeout=TimeoutPolicy(0.01),
            retry=RetryPolicy(2, retry_on=(UnitTimeoutError,)),
        ),
        input=7,
    )
    assert (result.output, attempts) == (7, 2)


@pytest.mark.parametrize("kind", ["sync", "async", "map"])
async def test_self_cancellation_cannot_publish_success(kind: str) -> None:
    def process(value: int) -> int:
        asyncio.current_task().cancel()
        return value

    async def process_async(value: int) -> int:
        process(value)
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return value
        return value

    operator = Operator("cancel", process if kind == "sync" else process_async)
    workflow = single(operator, map=Map(1)) if kind == "map" else single(operator)
    async with asyncio.timeout(2):
        result = await Runtime().run(workflow, input=[1] if kind == "map" else 1)
    assert result.status == "failed"
    assert result.error.phase == "operator"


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


async def test_inline_chain_shares_attempt_and_yields_to_other_invocations() -> None:
    seen = []
    owner = asyncio.current_task()
    other_ran = asyncio.Event()

    async def observe() -> None:
        other_ran.set()

    def process(value: int) -> int:
        seen.append(asyncio.current_task())
        if value >= 32:
            assert other_ran.is_set()
        return value + 1

    op = Operator("process", process)
    nodes = tuple(Node(str(i), op) for i in range(96))
    edges = tuple(Edge(str(i), str(i), str(i + 1)) for i in range(95))
    observer = asyncio.create_task(observe())
    result = await Runtime().run(Workflow("inline", nodes, edges), input=0)
    await observer
    assert result.output == 96
    assert all(task is owner for task in seen)
