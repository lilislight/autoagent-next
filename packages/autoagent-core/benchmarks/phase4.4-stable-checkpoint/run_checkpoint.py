"""Measure stable Map checkpoint creation, load and runtime memory release."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import platform
import statistics
import tracemalloc
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from autoagent.core import (
    Invocation,
    Map,
    Node,
    Operator,
    RuntimeAPI,
    Suspension,
    Workflow,
)


def park(value: dict[str, Any]) -> Suspension:
    return RuntimeAPI.current().suspend(request=value["index"], output=value)


def finish(value: dict[str, Any], delta: int) -> int:
    return value["index"] + delta


WORKFLOW = Workflow(
    "checkpoint-map",
    (
        Node(
            "exit",
            Operator("park", park, continuations={"finish": finish}),
            map=Map(16),
        ),
    ),
    (),
    version="1",
)


async def sample(size: int, payload_bytes: int, *, memory: bool) -> dict[str, int]:
    gc.collect()
    if memory:
        tracemalloc.start()
    values = [
        {"index": index, "data": ("a" * payload_bytes).encode()}
        for index in range(size)
    ]
    inv = Invocation(WORKFLOW, input=values)
    del values
    result = await inv.run()
    assert result.state.status == "suspended"
    assert len(result.state.suspensions) == size
    del result
    started = perf_counter_ns()
    data = inv.checkpoint()
    encoded = perf_counter_ns()
    if memory:
        parked, peak = tracemalloc.get_traced_memory()
    inv.unload()
    unloaded = perf_counter_ns()
    if memory:
        gc.collect()
        released, _ = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    loading = perf_counter_ns()
    inv.load(data)
    loaded = perf_counter_ns()
    final = await inv.resume(dict.fromkeys(inv.result.state.suspensions, 1))
    assert final.outputs == {"exit": list(range(1, size + 1))}
    measured = {
        "checkpoint_ns": encoded - started,
        "unload_ns": unloaded - encoded,
        "load_ns": loaded - loading,
        "json_bytes": len(data.encode("utf-8")),
    }
    if memory:
        return {
            "tracked_parked_bytes": parked,
            "tracked_unloaded_bytes": released,
            "tracked_peak_bytes": peak,
        }
    return measured


async def run(args: argparse.Namespace) -> None:
    cases = {}
    for size, payload in ((100, 256), (5000, 1024)):
        await sample(size, payload, memory=False)
        samples = [
            await sample(size, payload, memory=False) for _ in range(args.repeats)
        ]
        cases[f"map-{size}-payload-{payload}"] = {
            "size": size,
            "payload_bytes_per_unit": payload,
            "max_concurrency": 16,
            "samples": samples,
            "median": {
                key: statistics.median(item[key] for item in samples)
                for key in samples[0]
            },
            "memory": await sample(size, payload, memory=True),
        }
    result = {
        "source_tree": args.source_tree,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "warmups": 1,
        "repeats": args.repeats,
        "cases": cases,
    }
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
