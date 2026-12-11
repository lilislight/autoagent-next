"""Reuse a compiled Workflow as two independent placements in a parent."""

import asyncio

from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    SubWorkflow,
    Workflow,
    WorkflowCompiler,
)


def increment(value: int) -> int:
    return value + 1


async def main() -> None:
    child = Workflow(
        "increment", (Node("apply", Operator("increment", increment)),), ()
    )
    workflow = Workflow(
        "increment-twice",
        (SubWorkflow("first", child), SubWorkflow("second", child)),
        (Edge("next", "first", "second"),),
    )
    compiled = WorkflowCompiler().compile(workflow)
    result = await Invocation(compiled, input=40).run()
    print(result.outputs["second/apply"])


if __name__ == "__main__":
    asyncio.run(main())
