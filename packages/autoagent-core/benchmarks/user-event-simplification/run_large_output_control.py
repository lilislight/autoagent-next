"""Isolate the 16 MiB Event-off allocation workload from the full suite."""

import argparse
import asyncio
import json
import runpy
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
)


async def measure(source_tree: str) -> None:
    reference = (
        Path(__file__).resolve().parents[1] / "phase4.2-runtime-event/run_events.py"
    )
    workload = runpy.run_path(str(reference))

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec(ctx.phase, ctx.value)

    mappers = UserEvents(node_output=message)
    ir = WorkflowCompiler().compile(
        Workflow(
            "large-output",
            (
                Node(
                    "make",
                    Operator("payload", workload["payload"]),
                    user_events=mappers,
                ),
                Node(
                    "exit", Operator("length", workload["length"]), user_events=mappers
                ),
            ),
            (Edge("measure", "make", "exit"),),
        )
    )
    payload_bytes = 16 * 1024**2
    samples = []
    for _ in range(49):
        started = perf_counter_ns()
        result = await Invocation(ir, input=payload_bytes).run()
        samples.append(perf_counter_ns() - started)
        assert result.state.status == "completed" and result.outputs == {
            "exit": payload_bytes,
        }
    print(
        json.dumps(
            {
                "source_tree": source_tree,
                "payload_bytes": payload_bytes,
                "warmups_ns": samples[:8],
                "samples_ns": samples[8:],
                "median_ns": median(samples[8:]),
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-tree", required=True)
    asyncio.run(measure(parser.parse_args().source_tree))
