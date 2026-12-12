"""Log a workflow's Runtime and User Events with standard logging."""

import asyncio
import logging

from autoagent.core import (
    Invocation,
    LoggingEventSink,
    Node,
    Operator,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


def double(value: int) -> int:
    return value * 2


def result_message(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(type="result.ready", data={"result": ctx.value})


async def main() -> None:
    node = Node(
        "result",
        Operator("double", double),
        user_events=UserEvents(node_output=result_message),
    )
    workflow = Workflow("double", (node,), ())
    # Standard includes operator calls. Full also logs business data.
    sink = LoggingEventSink(
        runtime_level="standard",
        logger=logging.getLogger("example.workflow"),
        log_level=logging.INFO,
    )
    result = await Invocation(workflow, input=21, event_sink=sink).run()
    print(result.outputs["result"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    asyncio.run(main())
