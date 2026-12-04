"""Compare growing stream state and typed Map transfers across Core revisions."""

import argparse
import asyncio
import json
import platform
import statistics
import tracemalloc
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from pydantic import BaseModel

from autoagent.core import (
    Edge,
    Invocation,
    Map,
    Node,
    Operator,
    Stream,
    StreamContext,
    Workflow,
    WorkflowCompiler,
)


def count(limit: int) -> Iterator[int]:
    yield from range(limit)


class Collect:
    def initial(self, ctx: StreamContext) -> list[int]:
        return []

    def add(self, ctx: StreamContext, state: list[int], chunk: int) -> list[int]:
        state.append(chunk)
        return state

    def finish(self, ctx: StreamContext, state: list[int]) -> int:
        return sum(state)


class Row(BaseModel):
    values: list[int]


def rows(size: int) -> list[Row]:
    return [Row(values=list(range(16))) for _ in range(size)]


def total(row: Row) -> int:
    return sum(row.values)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    compiler = WorkflowCompiler()
    stream = compiler.compile(
        Workflow(
            "stream",
            (Node("count", Operator("count", count), stream=Stream(Collect())),),
            (),
        )
    )
    mapped = compiler.compile(
        Workflow(
            "map",
            (
                Node("rows", Operator("rows", rows)),
                Node("total", Operator("total", total), map=Map(32)),
            ),
            (Edge("transfer", "rows", "total"),),
        )
    )
    results = []
    for name, graph, sizes in (
        ("growing_stream", stream, (1000, 2000, 4000)),
        ("typed_map", mapped, (1000, 4000)),
    ):
        for size in sizes:
            expected = (
                size * (size - 1) // 2 if name == "growing_stream" else [120] * size
            )
            expected_outputs = {graph.exit_node_ids[0]: expected}
            assert (
                await Invocation(graph, input=size).run()
            ).outputs == expected_outputs
            samples = []
            for _ in range(3):
                started = perf_counter()
                result = await Invocation(graph, input=size).run()
                samples.append(round((perf_counter() - started) * 1000, 3))
                assert result.outputs == expected_outputs
                del result
            tracemalloc.start()
            try:
                traced = await Invocation(graph, input=size).run()
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert traced.outputs == expected_outputs
            del traced
            results.append(
                {
                    "workload": name,
                    "size": size,
                    "samples_ms": samples,
                    "median_ms": statistics.median(samples),
                    "peak_bytes": peak,
                }
            )
    report = {
        "revision": args.revision,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "pydantic": version("pydantic"),
        "warmups": 1,
        "samples": 3,
        "cases": results,
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
