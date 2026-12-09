"""Shared executable workloads for archived Core and the experimental branch."""

from __future__ import annotations

import asyncio
import runpy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    Suspension,
    TimeoutPolicy,
    Workflow,
)

_REF = Path(__file__).resolve().parents[1] / "phase4.2-runtime-event" / "run_events.py"
REF = runpy.run_path(str(_REF))
identity = REF["identity"]


@dataclass
class Workload:
    graph: Workflow
    value: Any
    expected: dict[str, Any]
    context: dict | None = None
    batches: int = 0
    reset: Any = lambda: None


async def settled(invocation: Invocation, work: Workload):
    result = invocation.result
    if result.state.status not in ("completed", "failed", "cancelled"):
        result = await invocation.run()
    while result.state.status == "suspended" and work.batches:
        ids = list(result.state.suspensions)
        invocation.respond(dict.fromkeys(ids[: work.batches], 1))
        result = await invocation.run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == work.expected, dict(result.outputs)
    return result


def nested_loop(limit: int) -> Workflow:
    def advance(value: int) -> int:
        return value + 1

    def inner_again(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0

    def inner_done(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0

    def outer_again(ctx: ConditionContext) -> bool:
        return ctx.output < limit

    def outer_done(ctx: ConditionContext) -> bool:
        return ctx.output >= limit

    op = Operator("identity", identity)
    return Workflow(
        "nested",
        (
            Node("start", op),
            Node("outer", op),
            Node("inner", op),
            Node("work", Operator("advance", advance)),
            Node("latch", op),
            Node("exit", op),
        ),
        (
            Edge("start", "start", "outer"),
            Edge("open", "outer", "inner"),
            Edge("work", "inner", "work"),
            Edge("inner-back", "work", "inner", inner_again),
            Edge("inner-exit", "work", "latch", inner_done),
            Edge("outer-back", "latch", "outer", outer_again),
            Edge("outer-exit", "latch", "exit", outer_done),
        ),
    )


def shared_header(width: int) -> Workflow:
    def choose(index: int):
        def check(ctx: ConditionContext) -> bool:
            return ctx.output == index

        return check

    def reject(ctx: ConditionContext) -> bool:
        return False

    def route(ctx: ConditionContext) -> bool:
        return True

    def join(ctx: InputMappingContext) -> int:
        return ctx.incoming["last-exit"]

    op = Operator("identity", identity)
    increment = Operator("increment", REF["increment"])
    siblings = tuple(f"body-{index}" for index in range(width))
    return Workflow(
        "shared",
        (
            Node("start", op),
            Node("head", op),
            *(Node(name, increment) for name in siblings),
            Node("join", op, input_mapping=join),
        ),
        (
            Edge("enter", "start", "head"),
            Edge("seed", "start", "join"),
            *(
                Edge(f"to-{name}", "head", name, choose(i))
                for i, name in enumerate(siblings)
            ),
            *(
                Edge(f"back-{name}", name, "head", reject if i == width - 1 else route)
                for i, name in enumerate(siblings)
            ),
            Edge("first-exit", siblings[0], "join", reject),
            Edge("last-exit", siblings[-1], "join", route),
        ),
    )


def large_payload(size: int, width: int) -> Workload:
    def large(value: int) -> str:
        return "x" * value

    async def yield_once(value: int) -> int:
        await asyncio.sleep(0)
        return value

    def consume(ctx: InputMappingContext) -> int:
        return len(ctx.incoming["payload-out"])

    op = Operator("async", yield_once)
    graph = Workflow(
        "large",
        (
            Node("start", Operator("start", identity)),
            Node("payload", Operator("large", large)),
            *(Node(f"step{i}", op) for i in range(width)),
            Node("result", Operator("consume", identity), input_mapping=consume),
        ),
        (
            Edge("payload-in", "start", "payload"),
            Edge("payload-out", "payload", "result"),
            Edge("branch-in", "start", "step0"),
            *(Edge(f"step{i}", f"step{i}", f"step{i + 1}") for i in range(width - 1)),
            Edge("branch-out", f"step{width - 1}", "result"),
        ),
    )
    return Workload(graph, size, {"result": size})


def suspended(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request=value, output=value)


def answer(value: int, response: int) -> int:
    return value + response


def cases(quick: bool) -> dict[str, Workload]:
    size = 100 if quick else 2000
    int_op = Operator("id", identity)
    result = {
        "sync_chain": Workload(REF["chain"](size, identity), 1, {str(size - 1): 1}),
        "async_chain": Workload(
            REF["chain"](size, REF["yielding"]), 1, {str(size - 1): 1}
        ),
        "nested_loop": Workload(
            nested_loop(12 if quick else 150), 0, {"exit": 12 if quick else 150}
        ),
        "shared_header": Workload(
            shared_header(3 if quick else 12), 0, {"join": 3 if quick else 12}
        ),
    }
    for length in (128, 512) if quick else (1_000, 10_000, 100_000):
        for concurrency in (1, 16):
            graph = Workflow("map", (Node("exit", int_op, map=Map(concurrency)),), ())
            data = list(range(length))
            result[f"map_{length}_{concurrency}"] = Workload(
                graph, data, {"exit": data}
            )
    for width in (16, 64 if quick else 256):
        result[f"join_{width}"] = Workload(REF["join"](width), 1, {"exit": width})
    chunk_count = 2_000 if quick else 100_000
    op = Operator("chunks", REF["chunks"])
    count = Stream(REF["Count"]())
    result["stream"] = Workload(
        Workflow("stream", (Node("exit", op, stream=count),), ()),
        chunk_count,
        {"exit": chunk_count},
    )
    result["map_stream"] = Workload(
        Workflow("stream-map", (Node("exit", op, stream=count, map=Map(16)),), ()),
        [chunk_count // 16] * 16,
        {"exit": [chunk_count // 16] * 16},
    )
    for mib in (1,) if quick else (1, 16, 64):
        result[f"payload_{mib}MiB"] = large_payload(mib * 1024**2, 4 if quick else 24)
    for count in (32, 128) if quick else (1_000, 10_000):
        node = Node(
            "exit",
            Operator("ask", suspended, continuations={"answer": answer}),
            map=Map(16),
        )
        result[f"suspension_{count}"] = Workload(
            Workflow("suspend", (node,), ()),
            list(range(count)),
            {"exit": list(range(1, count + 1))},
            batches=max(1, count // 8),
        )

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context["tick"] += 1

    length = 24 if quick else 256
    graph = Workflow(
        "context",
        tuple(Node(str(i), int_op, output_binding=bind) for i in range(length)),
        tuple(Edge(str(i), str(i), str(i + 1)) for i in range(length - 1)),
    )
    result["context"] = Workload(
        graph,
        1,
        {str(length - 1): 1},
        {"bulk": "z" * (32_768 if quick else 262_144), "tick": 0},
    )
    attempts = set()

    async def timeout_once(value: int) -> int:
        if value not in attempts:
            attempts.add(value)
            await asyncio.sleep(0.02)
        return value

    result["retry_timeout"] = Workload(
        Workflow(
            "retry",
            (
                Node(
                    "exit",
                    Operator("timeout", timeout_once),
                    map=Map(16),
                    retry=RetryPolicy(2, 0.002),
                    timeout=TimeoutPolicy(0.01),
                ),
            ),
            (),
        ),
        list(range(16)),
        {"exit": list(range(16))},
        reset=attempts.clear,
    )
    return result
