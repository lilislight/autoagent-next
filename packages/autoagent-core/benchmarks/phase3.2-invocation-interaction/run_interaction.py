"""Compare boundary and parallel interaction and measure payload residency."""

import argparse
import asyncio
import gc
import json
import os
import platform
import statistics
import sys
import tracemalloc
import weakref
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from autoagent import core
from autoagent.core import (
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    RuntimeAPI,
    Suspension,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)


def request(value: int, payload_bytes: int = 0) -> Suspension:
    return RuntimeAPI.current().suspend(
        request="x" * payload_bytes if payload_bytes else value,
        output=value,
    )


def repeated(rounds: int, payload_bytes: int = 0) -> WorkflowIR:
    def start(value: int) -> Suspension:
        return request(value, payload_bytes)

    def step(value: int, reply: int) -> int | Suspension:
        value += reply
        return request(value, payload_bytes) if value < rounds else value

    operator = Operator("repeat", start, continuations={"step": step})
    return WorkflowCompiler().compile(Workflow("repeat", (Node("exit", operator),), ()))


async def boundary_roundtrips(
    ir: WorkflowIR, rounds: int, *, respond: bool
) -> dict[str, int]:
    invocation = Invocation(ir, input=0)
    snapshot = await invocation.run()
    for _ in range(rounds):
        assert snapshot.state.status == "suspended"
        [key] = snapshot.state.suspensions
        if respond:
            invocation.respond({key: 1})
            snapshot = await invocation.run()
        else:
            snapshot = await invocation.resume({key: 1})
    assert snapshot.state.status == "completed" and snapshot.outputs == {"exit": rounds}
    return {"responses": rounds}


async def parallel(units: int, mode: str) -> dict[str, int]:
    hold_started, release, consumed = (asyncio.Event() for _ in range(3))
    count = 0

    def identity(value: int) -> int:
        return value

    def items(ctx: InputMappingContext) -> list[int]:
        return list(range(ctx.incoming["map"]))

    def ask(value: int) -> Suspension:
        return request(value)

    def step(value: int, reply: int) -> int:
        nonlocal count
        count += 1
        if count == units:
            consumed.set()
        return value + reply

    async def hold(value: int) -> int:
        hold_started.set()
        await release.wait()
        return value

    workflow = Workflow(
        "parallel",
        (
            Node("start", Operator("identity", identity)),
            Node(
                "map",
                Operator("request", ask, continuations={"step": step}),
                map=Map(8),
                input_mapping=items,
            ),
            Node("hold", Operator("hold", hold)),
        ),
        (Edge("map", "start", "map"), Edge("hold", "start", "hold")),
    )
    invocation = Invocation(workflow, input=units)
    metrics = {"responses": 0, "batches": 0, "poll_turns": 0, "watch_yields": 0}
    async with asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await hold_started.wait()
        if mode == "watch-respond":
            async with aclosing(invocation.watch()) as watch:
                while metrics["responses"] < units:
                    live = await anext(watch)
                    metrics["watch_yields"] += 1
                    assert live.state.status == "running" and not drive.done()
                    batch = dict.fromkeys(live.state.suspensions, 1)
                    if batch:
                        invocation.respond(batch)
                        metrics["responses"] += len(batch)
                        metrics["batches"] += 1
        else:
            live = invocation.result
            while metrics["responses"] < units:
                batch = dict.fromkeys(live.state.suspensions, 1)
                if batch:
                    if mode == "poll-resume":
                        tasks.create_task(invocation.resume(batch))
                    else:
                        invocation.respond(batch)
                    metrics["responses"] += len(batch)
                    metrics["batches"] += 1
                metrics["poll_turns"] += 1
                await asyncio.sleep(0)
        await consumed.wait()
        assert not drive.done()
        release.set()
    final = drive.result()
    assert final.outputs == {"map": list(range(1, units + 1)), "hold": units}
    return metrics


def allocations() -> dict[str, int]:
    gc.collect()
    current, peak = tracemalloc.get_traced_memory()
    return {"current_bytes": current, "peak_bytes": peak}


async def pending_response(payload_bytes: int, *, cancel: bool) -> dict:
    def ask(value: int) -> Suspension:
        return request(value)

    def size(value: int, response: str) -> int:
        return value + len(response)

    operator = Operator("ask", ask, continuations={"size": size})
    invocation = Invocation(Workflow("ask", (Node("exit", operator),), ()), input=1)
    boundary = await invocation.run()
    [key] = boundary.state.suspensions
    if cancel:
        boundary = await invocation.pause()
    tracemalloc.start()
    try:
        before = allocations()
        invocation.respond({key: "x" * payload_bytes})
        await asyncio.sleep(0)
        staged = allocations()
        assert invocation.result.state.status == boundary.state.status
        assert not invocation.result.state.suspensions and not invocation.result.outputs
        result = await invocation.cancel() if cancel else await invocation.run()
        released = allocations()
        if cancel:
            assert result.state.status == "cancelled" and not result.outputs
        else:
            assert result.outputs == {"exit": payload_bytes + 1}
    finally:
        tracemalloc.stop()
    assert staged["current_bytes"] - before["current_bytes"] >= payload_bytes
    assert staged["current_bytes"] - released["current_bytes"] >= payload_bytes // 2
    return {"before": before, "staged": staged, "released": released}


async def slow_watch(rounds: int, payload_bytes: int) -> dict:
    ir = repeated(rounds, payload_bytes)
    invocation = Invocation(ir, input=0)
    samples = {}
    tracemalloc.start()
    try:
        async with aclosing(invocation.watch()) as watch:
            live = await anext(watch)
            assert live.state.status == "created"
            result = await invocation.run()
            for index in range(rounds):
                [key] = result.state.suspensions
                invocation.respond({key: 1})
                result = await invocation.run()
                if index + 1 in (10, rounds // 2, rounds - 1):
                    samples[str(index + 1)] = allocations()
            assert result.outputs == {"exit": rounds}
            assert await anext(watch) is result and live.state.status == "completed"
            assert await anext(watch, None) is None
        samples["terminal"] = allocations()
    finally:
        tracemalloc.stop()
    first, last = samples["10"], samples[str(rounds - 1)]
    assert last["current_bytes"] - first["current_bytes"] < payload_bytes * 2
    return samples


async def closed_observers(count: int) -> dict[str, int]:
    invocation = Invocation(repeated(1), input=0)
    references = []
    for _ in range(count):
        watch = invocation.watch()
        assert (await anext(watch)).state.status == "created"
        waiter = asyncio.create_task(anext(watch))
        await asyncio.sleep(0)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        await watch.aclose()
        references.append(weakref.ref(watch))
    del watch, waiter
    await asyncio.sleep(0)
    gc.collect()
    surviving = sum(reference() is not None for reference in references)
    assert invocation.result.state.status == "created" and surviving == 0
    await invocation.cancel()
    return {
        "closed_watches": count,
        "live_watches_before_invocation_finishes": surviving,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument(
        "--legacy", action="store_true", help="Run shared workloads only"
    )
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    rounds, units, slow_rounds, payload_bytes = 1_000, 2_000, 1_000, 16 * 1024**2
    data = {
        "environment": {
            "revision": args.revision,
            "core_source": str(Path(core.__file__).resolve()),
            "command": ["uv", "run", "--no-sync", "python", *sys.argv],
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "warmups": 1,
            "repeats": args.repeats,
        },
        "parameters": {
            "rounds": rounds,
            "parallel_units": units,
            "parallel_map_capacity": 8,
            "slow_rounds": slow_rounds,
            "slow_request_bytes": 128 * 1024,
            "response_bytes": payload_bytes,
            "closed_watches": 512,
        },
        "timings": {},
        "residency": {},
    }

    async def measure(name: str, run: Callable[[], Awaitable[dict[str, int]]]) -> None:
        async with asyncio.timeout(60):
            await run()
            samples, metrics = [], []
            for _ in range(args.repeats):
                started = perf_counter()
                metrics.append(await run())
                samples.append(round(1000 * (perf_counter() - started), 3))
        data["timings"][name] = {
            "samples_ms": samples,
            "median_ms": statistics.median(samples),
            "work": metrics,
        }

    ir = repeated(rounds)
    await measure(
        "boundary-resume", lambda: boundary_roundtrips(ir, rounds, respond=False)
    )
    await measure("parallel-poll-resume", lambda: parallel(units, "poll-resume"))
    if not args.legacy:
        await measure(
            "boundary-respond-run",
            lambda: boundary_roundtrips(ir, rounds, respond=True),
        )
        await measure("parallel-poll-respond", lambda: parallel(units, "poll-respond"))
        await measure(
            "parallel-watch-respond", lambda: parallel(units, "watch-respond")
        )
        data["residency"] = {
            "consumed_suspended_response": [
                await pending_response(payload_bytes, cancel=False)
                for _ in range(args.repeats)
            ],
            "cancelled_paused_response": [
                await pending_response(payload_bytes, cancel=True)
                for _ in range(args.repeats)
            ],
            "slow_watch": [
                await slow_watch(slow_rounds, 128 * 1024) for _ in range(args.repeats)
            ],
            "closed_observers": await closed_observers(512),
        }
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
