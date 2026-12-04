"""Measure invocation controls, genuine errors and retained partial output."""

import argparse
import asyncio
import gc
import json
import random
import statistics
import tracemalloc
from collections.abc import Awaitable, Callable
from itertools import pairwise
from pathlib import Path
from time import perf_counter
from typing import Any

from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)


def identity(value: int) -> int:
    return value


def fail(value: int) -> int:
    raise ValueError("expected benchmark failure")


def failure_graph(size: int, *, independent: bool) -> Workflow:
    source = Node("start", Operator("echo", identity))
    bad = Operator("fail", fail)
    if independent:
        nodes = tuple(Node(f"bad-{i}", bad) for i in range(size))
        return Workflow(
            "independent-failures",
            (source, *nodes),
            tuple(Edge(node.id, source.id, node.id) for node in nodes),
            failure_policy="continue_running_branch",
        )
    first = Node("bad", bad)
    nodes = (first, *(Node(f"blocked-{i}", source.operator) for i in range(size)))
    edges = (
        Edge("first", source.id, first.id),
        *(Edge(right.id, left.id, right.id) for left, right in pairwise(nodes)),
    )
    return Workflow(
        "failed-path",
        (source, *nodes),
        edges,
        failure_policy="continue_running_branch",
    )


async def stress_control(ir: WorkflowIR, rounds: int, workers: int) -> None:
    rng = random.Random(2097)
    schedules = [(rng.randrange(1, rounds), rng.randrange(4)) for _ in range(workers)]

    async def worker(index: int, stop: int, mode: int) -> None:
        invocation = Invocation(ir, input=index)
        for step in range(rounds):
            drive = asyncio.create_task(invocation.run())
            await asyncio.sleep(0)
            if step == stop and mode == 0:
                result = await invocation.cancel()
                assert result is await drive and result.status == "cancelled"
                return
            if step == stop and mode == 1:
                drive.cancel()
                try:
                    await drive
                except asyncio.CancelledError:
                    assert invocation.status == "cancelled"
                else:
                    raise AssertionError("Native drive cancellation returned normally")
                return
            status = await invocation.pause()
            result = await drive
            assert result.status == status
            if result.status == "completed":
                assert result.outputs == {ir.exit_node_ids[0]: index}
                return
            assert result.status == "paused" and result.outputs == {}
            if step == stop and mode == 2:
                assert (await invocation.cancel()).status == "cancelled"
                return
        raise AssertionError("Invocation reached no terminal boundary")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        for index, (stop, mode) in enumerate(schedules):
            tasks.create_task(worker(index, stop, mode))


async def partial_output(bytes_to_hold: int) -> dict[str, int]:
    entered, published, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def produce(value: int) -> dict[str, str]:
        return {"payload": "x" * bytes_to_hold}

    def remember(ctx: OutputBindingContext) -> None:
        published.set()

    async def peer(value: int) -> int:
        entered.set()
        await release.wait()
        return value

    async def delayed_failure(value: int) -> int:
        await published.wait()
        return fail(value)

    op = Operator("echo", identity)
    workflow = Workflow(
        "partial-output",
        (
            Node("start", op),
            Node("large", Operator("produce", produce), output_binding=remember),
            Node("peer", Operator("peer", peer)),
            Node("bad", Operator("fail", delayed_failure)),
            Node("tail", op),
        ),
        (
            Edge("large", "start", "large"),
            Edge("peer", "start", "peer"),
            Edge("bad", "start", "bad"),
            Edge("tail", "peer", "tail"),
        ),
        failure_policy="continue_running_branch",
    )
    gc.collect()
    tracemalloc.start()
    try:
        invocation = Invocation(workflow, input=0)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            drive = tasks.create_task(invocation.run())
            await entered.wait()
            await published.wait()
            pause = tasks.create_task(invocation.pause())
            await asyncio.sleep(0)
            release.set()
        assert pause.result() == drive.result().status == "paused"
        paused, _ = tracemalloc.get_traced_memory()
        result = await invocation.cancel()
        assert result.status == "cancelled" and len(result.errors) == 1
        assert len(result.outputs["large"]["payload"]) == bytes_to_hold
        with_result, peak = tracemalloc.get_traced_memory()
        del result
        gc.collect()
        retained, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "payload_bytes": bytes_to_hold,
        "paused_bytes": paused,
        "caller_result_bytes": with_result,
        "peak_bytes": peak,
        "retained_without_result_bytes": retained,
    }


async def measure(run: Callable[[], Awaitable[None]], repeats: int) -> dict[str, Any]:
    await run()
    samples = []
    for _ in range(repeats):
        start = perf_counter()
        await run()
        samples.append(round((perf_counter() - start) * 1000, 3))
    gc.collect()
    tracemalloc.start()
    try:
        await run()
        _, peak = tracemalloc.get_traced_memory()
        gc.collect()
        live, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "samples_ms": samples,
        "median_ms": statistics.median(samples),
        "peak_bytes": peak,
        "retained_bytes": live,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    size = 500 if args.quick else 10_000
    rounds = 10 if args.quick else 20
    compiler = WorkflowCompiler()
    data = {}
    for independent, name in ((True, "independent_failures"), (False, "failed_path")):
        ir = compiler.compile(failure_graph(size, independent=independent))
        expected = size if independent else 1

        async def execute(ir: WorkflowIR = ir, expected: int = expected) -> None:
            result = await Invocation(ir, input=0).run()
            assert result.status == "failed" and len(result.errors) == expected
            assert result.outputs == {}

        data[name] = {
            "nodes": size,
            "expected_errors": expected,
            **await measure(execute, 3),
        }
    op = Operator("echo", identity)
    ir = compiler.compile(
        Workflow(
            "control-stress",
            tuple(Node(str(i), op) for i in range(rounds)),
            tuple(Edge(str(i), str(i - 1), str(i)) for i in range(1, rounds)),
        )
    )
    workers = 8 if args.quick else 32
    data["control_stress"] = {
        "rounds": rounds,
        "workers": workers,
        **await measure(lambda: stress_control(ir, rounds, workers), 3),
    }
    data["partial_output"] = await partial_output(
        1_000_000 if args.quick else 100_000_000
    )
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
