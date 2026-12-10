"""Measure invocation controls, resumable Maps and retained payloads."""

import argparse
import asyncio
import gc
import json
import random
import statistics
import tracemalloc
import weakref
from collections.abc import Awaitable, Callable
from itertools import pairwise
from pathlib import Path
from time import perf_counter
from typing import Any

from autoagent.core import (
    AggregationContext,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Suspension,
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
                assert result is await drive and result.state.status == "cancelled"
                return
            if step == stop and mode == 1:
                drive.cancel()
                try:
                    await drive
                except asyncio.CancelledError:
                    assert invocation.result.state.status == "cancelled"
                else:
                    raise AssertionError("Native drive cancellation returned normally")
                return
            paused = await invocation.pause()
            result = await drive
            assert result is paused
            if result.state.status == "completed":
                assert result.outputs == {ir.exit_node_ids[0]: index}
                return
            assert result.state.status == "paused" and result.outputs == {}
            if step == stop and mode == 2:
                assert (await invocation.cancel()).state.status == "cancelled"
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
        assert pause.result().state.status == drive.result().state.status == "paused"
        paused, _ = tracemalloc.get_traced_memory()
        result = await invocation.cancel()
        assert result.state.status == "cancelled" and len(result.errors) == 1
        assert len(result.outputs["large"]["payload"]) == bytes_to_hold
        with_result, peak = tracemalloc.get_traced_memory()
        del result, drive, pause, tasks
        gc.collect()
        retained, _ = tracemalloc.get_traced_memory()
        del invocation
        gc.collect()
        released, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "payload_bytes": bytes_to_hold,
        "paused_bytes": paused,
        "terminal_bytes": with_result,
        "peak_bytes": peak,
        "retained_by_invocation_bytes": retained,
        "retained_after_release_bytes": released,
    }


def resumable_map() -> WorkflowIR:
    def entry(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=value, output=value)

    def proceed(value: int, finish: bool) -> int | Suspension:
        if finish:
            return value + 1
        return RuntimeAPI.current().suspend(request=value, output=value)

    op = Operator("suspend", entry, continuations={"proceed": proceed})
    return WorkflowCompiler().compile(
        Workflow("resumable-map", (Node("map", op, map=Map(32)),), ())
    )


async def resume_map(ir: WorkflowIR, size: int) -> None:
    invocation = Invocation(ir, input=list(range(size)))
    result = await invocation.run()
    assert result.state.status == "suspended" and len(result.state.suspensions) == size
    first = list(result.state.suspensions)
    result = await invocation.resume(dict.fromkeys(first[::2], False))
    assert len(result.state.suspensions) == size
    result = await invocation.pause()
    assert result.state.status == "paused"
    result = await invocation.run()
    assert result.state.status == "suspended"
    result = await invocation.resume(dict.fromkeys(result.state.suspensions, True))
    assert result.state.status == "completed"
    assert result.outputs == {"map": list(range(1, size + 1))}


async def partial_map(bytes_to_hold: int) -> dict[str, int]:
    entered, release = asyncio.Event(), asyncio.Event()

    def inputs(ctx: InputMappingContext) -> list[dict[str, str]]:
        return [
            {"stage": "finished"},
            {"stage": "active"},
            {"payload": "x" * bytes_to_hold},
        ]

    async def enter(item: dict[str, str]) -> dict[str, str] | Suspension:
        if item["stage"] == "finished":
            return {"payload": "y" * bytes_to_hold}
        entered.set()
        await release.wait()
        return RuntimeAPI.current().suspend(request="wait", output="resume")

    def finish(value: str, response: bool) -> dict[str, str]:
        return {"value": value}

    op = Operator("partial", enter, continuations={"finish": finish})
    workflow = Workflow(
        "partial-map", (Node("map", op, map=Map(1), input_mapping=inputs),), ()
    )
    invocation = Invocation(workflow, input=None)
    gc.collect()
    tracemalloc.start()
    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            drive = tasks.create_task(invocation.run())
            await entered.wait()
            pause = tasks.create_task(invocation.pause())
            await asyncio.sleep(0)
            release.set()
        assert pause.result() is drive.result()
        assert pause.result().state.status == "paused"
        assert len(pause.result().state.suspensions) == 1
        gc.collect()
        paused, peak = tracemalloc.get_traced_memory()
        result = await invocation.cancel()
        assert result.state.status == "cancelled"
        assert result.outputs == result.state.suspensions == {}
        gc.collect()
        cancelled, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "payload_bytes_each": bytes_to_hold,
        "paused_bytes": paused,
        "peak_bytes": peak,
        "cancelled_bytes": cancelled,
    }


async def retry_retention(bytes_to_hold: int) -> dict[str, Any]:
    committed, release = asyncio.Event(), asyncio.Event()
    references = []
    attempts = 0

    def mapped(ctx: InputMappingContext) -> list[dict[str, str]]:
        return [{"payload": "x" * bytes_to_hold}]

    def work(value: dict[str, str]) -> dict[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("retry")
        return {"payload": "y" * bytes_to_hold}

    def aggregate(ctx: AggregationContext) -> int:
        references.extend(weakref.ref(item) for item in (*ctx.inputs, *ctx.outputs))
        return 1

    def publish(ctx: OutputBindingContext) -> None:
        committed.set()

    async def peer(value: int) -> int:
        await release.wait()
        return value

    workflow = Workflow(
        "retry-retention",
        (
            Node("start", Operator("echo", identity)),
            Node(
                "map",
                Operator("work", work),
                map=Map(1, aggregate),
                input_mapping=mapped,
                output_binding=publish,
                retry=RetryPolicy(2, backoff_seconds=0.01),
            ),
            Node("peer", Operator("peer", peer)),
        ),
        (Edge("map", "start", "map"), Edge("peer", "start", "peer")),
    )
    invocation = Invocation(workflow, input=7)
    gc.collect()
    tracemalloc.start()
    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            drive = tasks.create_task(invocation.run())
            try:
                await committed.wait()
                assert invocation.result.outputs == {"map": 1} and not drive.done()
                gc.collect()
                during_drive, peak = tracemalloc.get_traced_memory()
                during_references = [ref() is not None for ref in references]
            finally:
                release.set()
        assert attempts == 2 and drive.result().outputs == {"map": 1, "peer": 7}
        gc.collect()
        after_drive, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "payload_bytes_each": bytes_to_hold,
        "after_map_while_peer_waits_bytes": during_drive,
        "map_input_and_output_alive_while_peer_waits": during_references,
        "after_drive_bytes": after_drive,
        "map_input_and_output_alive_after_drive": [
            ref() is not None for ref in references
        ],
        "peak_bytes": peak,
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
            assert result.state.status == "failed" and len(result.errors) == expected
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
    map_size = 500 if args.quick else 10_000
    map_ir = resumable_map()
    data["resumable_map"] = {
        "units": map_size,
        **await measure(lambda: resume_map(map_ir, map_size), 7),
    }
    payload_size = 1_000_000 if args.quick else 100_000_000
    data["partial_output"] = await partial_output(payload_size)
    data["partial_map"] = await partial_map(payload_size)
    data["retry_retention"] = await retry_retention(payload_size)
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
