"""Compare Core runtime and native Checkpoint costs across timing revisions."""

import argparse
import asyncio
import gc
import json
import platform
import runpy
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from typing import Any

from autoagent import core
from autoagent.core import (
    Invocation,
    Map,
    Node,
    Operator,
    RetryPolicy,
    Stream,
    TimeoutPolicy,
    Workflow,
    WorkflowCompiler,
)

BENCHMARKS = Path(__file__).resolve().parents[1]
EVENTS = runpy.run_path(str(BENCHMARKS / "phase4.2-runtime-event" / "run_events.py"))
CHECKPOINT = runpy.run_path(
    str(BENCHMARKS / "phase4.4-stable-checkpoint" / "run_checkpoint.py")
)


def workflow(node: Node) -> Workflow:
    return Workflow("timing", (node,), ())


def count_events(level: str, counts: Counter[str]) -> dict[str, Any]:
    if level == "off":
        return {}

    def count(event: core.RuntimeEvent) -> None:
        counts[event.event_type] += 1

    return {"runtime_event_handler": count, "runtime_event_level": level}


async def measure(repeats: int) -> dict[str, Any]:
    compiler = WorkflowCompiler()
    op = Operator("identity", EVENTS["identity"])
    stream = Stream(EVENTS["Count"]())
    chunks = Operator("chunks", EVENTS["chunks"])
    attempted = set()

    def retry(value: int) -> int:
        if value not in attempted:
            attempted.add(value)
            raise ValueError("first attempt")
        return value

    cases = (
        ("chain", EVENTS["chain"](150, EVENTS["identity"]), 1, 1, 16),
        (
            "map",
            workflow(Node("exit", op, map=Map(16))),
            list(range(1_000)),
            list(range(1_000)),
            8,
        ),
        ("stream", workflow(Node("exit", chunks, stream=stream)), 20_000, 20_000, 8),
        (
            "timed-stream",
            workflow(Node("exit", chunks, stream=stream, timeout=TimeoutPolicy(1))),
            20_000,
            20_000,
            8,
        ),
        (
            "timed-retry",
            workflow(
                Node(
                    "exit",
                    Operator("retry", retry),
                    map=Map(16),
                    timeout=TimeoutPolicy(1),
                    retry=RetryPolicy(2, 0.001),
                )
            ),
            list(range(32)),
            list(range(32)),
            8,
        ),
    )
    results = {}
    for name, graph, value, expected, iterations in cases:
        compiled = compiler.compile(graph)
        [exit_id] = compiled.exit_node_ids
        for level in ("off", "basic", "standard", "full"):
            samples = []
            event_counts = []
            for _ in range(repeats + 1):
                counts: Counter[str] = Counter()
                options = count_events(level, counts)
                started = perf_counter_ns()
                for _ in range(iterations):
                    attempted.clear()
                    result = await Invocation(compiled, input=value, **options).run()
                    assert result.outputs == {exit_id: expected} and not result.errors
                    if name == "timed-retry":
                        assert len(attempted) == len(value)
                samples.append((perf_counter_ns() - started) / iterations)
                event_counts.append(dict(counts))
            assert all(counts == event_counts[0] for counts in event_counts)
            results[f"{name}/{level}"] = {
                "input_units_or_scalar": len(value)
                if isinstance(value, list)
                else value,
                "verified_output": {"items": len(expected), "sum": sum(expected)}
                if isinstance(expected, list)
                else expected,
                "iterations_per_sample": iterations,
                "event_counts_per_sample": event_counts[0],
                "samples_ns_per_invocation": samples[1:],
                "median_ns_per_invocation": median(samples[1:]),
            }

    for level in ("off", "standard"):
        timings = []
        event_counts = []
        graph = compiler.compile(CHECKPOINT["WORKFLOW"])
        values = [{"index": index, "data": b"x" * 256} for index in range(500)]
        for _ in range(repeats + 1):
            counts = Counter()
            options = count_events(level, counts)
            invocation = Invocation(graph, input=values, **options)
            parked = await invocation.run()
            assert parked.state.status == "suspended" and len(
                parked.state.suspensions
            ) == len(values)
            start = perf_counter_ns()
            saved = invocation.checkpoint()
            captured = perf_counter_ns()
            invocation.unload()
            unloaded = perf_counter_ns()
            invocation.load(saved, **options)
            loaded = perf_counter_ns()
            result = await invocation.resume(dict.fromkeys(parked.state.suspensions, 1))
            assert result.outputs == {"exit": list(range(1, 501))} and not result.errors
            timings.append(
                {
                    "capture": captured - start,
                    "unload": unloaded - captured,
                    "load": loaded - unloaded,
                }
            )
            event_counts.append(dict(counts))
        assert all(counts == event_counts[0] for counts in event_counts)
        results[f"native-checkpoint/{level}"] = {
            "map_units": len(values),
            "payload_bytes_per_unit": 256,
            "verified_output": {"items": 500, "sum": 125_250},
            "event_counts_per_sample": event_counts[0],
            "samples_ns": timings[1:],
            "median_ns": {
                key: median(row[key] for row in timings[1:]) for key in timings[0]
            },
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--repeats", type=int, default=9)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    gc.collect()
    data = {
        "revision": args.revision,
        "source": str(Path(core.__file__).resolve()),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "warmups": 1,
        "repeats": args.repeats,
        "results": asyncio.run(measure(args.repeats)),
    }
    args.output.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
