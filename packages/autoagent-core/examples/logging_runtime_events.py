"""Log a workflow's Runtime Events with the standard logging module."""

import asyncio
import logging

from autoagent.core import Invocation, LoggingRuntimeEventSink, Node, Operator, Workflow


def double(value: int) -> int:
    return value * 2


async def main() -> None:
    workflow = Workflow("double", (Node("result", Operator("double", double)),), ())
    # Standard includes operator calls. Full also logs business data.
    sink = LoggingRuntimeEventSink(
        level="standard",
        logger=logging.getLogger("example.workflow"),
        log_level=logging.INFO,
    )
    result = await Invocation(workflow, input=21, event_sink=sink).run()
    print(result.outputs["result"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    asyncio.run(main())
