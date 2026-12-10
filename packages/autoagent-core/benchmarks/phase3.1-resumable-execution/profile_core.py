"""Profile Core execution workloads independently of wall-clock timings."""

import argparse
import asyncio
import cProfile
import json
import platform
import pstats
from importlib.metadata import version
from pathlib import Path

from run_phase11 import chain, context_loop, identity, join_graph, suspended

from autoagent.core import Invocation, Map, Node, Operator, Workflow, WorkflowCompiler


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    workloads = {
        "sync_chain": (chain(1000, identity), 1, None),
        "async_chain": (chain(1000, suspended), 1, None),
        "join": (join_graph(1000), 0, None),
        "loop": (context_loop(1000, ""), 0, {"step": 0}),
        "sync_map": (
            Workflow(
                "map", (Node("map", Operator("identity", identity), map=Map(32)),), ()
            ),
            list(range(10_000)),
            None,
        ),
        "yielding_map": (
            Workflow(
                "map", (Node("map", Operator("yield", suspended), map=Map(32)),), ()
            ),
            list(range(10_000)),
            None,
        ),
    }
    measurements = {}
    for label, (workflow, value, context) in workloads.items():
        ir = WorkflowCompiler().compile(workflow)
        await Invocation(ir, input=value, context=context).run()
        profile = cProfile.Profile()
        with profile:
            for _ in range(4):
                result = await Invocation(ir, input=value, context=context).run()
                assert not result.errors
        stats = pstats.Stats(profile)
        measurements[label] = {
            "total_seconds": stats.total_tt,
            "core": [
                [f"{Path(file).name}:{line}:{name}", hits, self_time, cumulative]
                for (file, line, name), (_, hits, self_time, cumulative, _) in sorted(
                    stats.stats.items(), key=lambda entry: entry[1][2], reverse=True
                )
                if "/autoagent/core/" in Path(file).as_posix() and self_time >= 0.001
            ],
        }
    report = {
        "environment": {
            "revision": args.revision,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "pydantic": version("pydantic"),
            "warmups": 1,
            "profiled_runs": 4,
        },
        "workloads": measurements,
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
