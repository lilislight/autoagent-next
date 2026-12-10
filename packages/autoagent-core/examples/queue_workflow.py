"""Resume an in-memory workflow with queue messages until a None response."""

import asyncio

from autoagent.core import (
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    Suspension,
    Workflow,
)


async def main() -> None:
    messages: asyncio.Queue[int | None] = asyncio.Queue()

    def start() -> int | None:
        return 0

    def receive(previous: int | None) -> Suspension:
        return RuntimeAPI.current().suspend(request={"kind": "message"}, output=None)

    def deliver(output: None, message: int | None) -> int | None:
        return message

    def accumulate(ctx: OutputBindingContext) -> ContextPatch | None:
        if ctx.output is None:
            return None

        return ContextPatch(set={"total": ctx.context["total"] + ctx.output})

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
            Node(
                "receive",
                Operator("receive", receive, continuations={"deliver": deliver}),
                output_binding=accumulate,
            ),
            Node("finish", Operator("finish", finish), input_mapping=total),
        ),
        (
            Edge("enter", "start", "receive"),
            Edge("next", "receive", "receive", want_more),
            Edge("stop", "receive", "finish", stop),
        ),
    )

    invocation = Invocation(workflow, context={"total": 0})
    for value in (3, 5, None):
        await messages.put(value)
    result = await invocation.run()
    while result.state.status == "suspended":
        [suspension_id] = result.state.suspensions
        result = await invocation.resume({suspension_id: await messages.get()})
    assert result.outputs["finish"] == 8, result
    print(result.outputs["finish"])


if __name__ == "__main__":
    asyncio.run(main())
