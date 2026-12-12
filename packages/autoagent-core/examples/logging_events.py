"""Log a workflow's Runtime and User Events with standard logging."""

import asyncio
import logging
from functools import partial

from autoagent.core import (
    Invocation,
    Node,
    Operator,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    log_runtime_event,
    log_user_event,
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
    logger = logging.getLogger("example.workflow")
    result = await Invocation(
        workflow,
        input=21,
        runtime_event_handler=partial(log_runtime_event, logger=logger),
        user_event_handler=partial(log_user_event, logger=logger),
        runtime_event_level="standard",
    ).run()
    print(result.outputs["result"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    asyncio.run(main())
