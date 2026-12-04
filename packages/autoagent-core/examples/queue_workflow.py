"""Run an in-memory workflow that waits for messages and stops on None."""

import asyncio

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


async def main() -> None:
    messages: asyncio.Queue[int | None] = asyncio.Queue()

    def start() -> int | None:
        return 0

    async def receive(previous: int | None) -> int | None:
        return await messages.get()

    def accumulate(ctx: OutputBindingContext) -> None:
        if ctx.output is not None:
            ctx.context["total"] += ctx.output

    def want_more(ctx: ConditionContext) -> bool:
        return ctx.output is not None

    def stop(ctx: ConditionContext) -> bool:
        return ctx.output is None

    def total(ctx: InputMappingContext) -> int:
        return ctx.context["total"]

    def finish(value: int) -> int:
        return value

    workflow = Workflow(
        "queue",
        (
            Node("start", Operator("start", start)),
            Node("receive", Operator("receive", receive), output_binding=accumulate),
            Node("finish", Operator("finish", finish), input_mapping=total),
        ),
        (
            Edge("enter", "start", "receive"),
            Edge("next", "receive", "receive", want_more),
            Edge("stop", "receive", "finish", stop),
        ),
    )

    invocation = Invocation(workflow, context={"total": 0})
    drive = asyncio.create_task(invocation.run())
    for value in (3, 5, None):
        await messages.put(value)
    result = await drive
    assert result.outputs["finish"] == 8, result
    print(result.outputs["finish"])


if __name__ == "__main__":
    asyncio.run(main())
