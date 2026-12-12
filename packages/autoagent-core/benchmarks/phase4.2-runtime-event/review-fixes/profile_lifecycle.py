"""Sample delivery costs of less frequent Runtime Event types."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from unittest.mock import patch

from profile_events import MeasuredSink, workloads

from autoagent import core
from autoagent.core import (
    AggregationContext,
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    RuntimeEventType,
    Suspension,
    Workflow,
    WorkflowCompiler,
    _event_recording,
)


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request={"value": value}, output=value)


def finish(value: int, answer: int) -> int:
    return value + answer


def mapping(ctx: InputMappingContext) -> list[int]:
    return [ctx.invocation_input]


def aggregate(ctx: AggregationContext) -> dict[str, int]:
    return {"sum": sum(ctx.outputs)}


def bind(ctx: OutputBindingContext) -> None:
    ctx.context["last"]["value"] = ctx.output["sum"]


def fail(value: int) -> int:
    raise ValueError("operator failure")


def fail_edge(ctx: ConditionContext) -> bool:
    raise ValueError("condition failure")


def reject(ctx: ConditionContext) -> bool:
    return False


def compile_cases():
    identity = Operator("id", workloads().identity)
    compile_graph = WorkflowCompiler().compile
    interactive = Workflow(
        "interactive",
        (
            Node(
                "ask",
                Operator("ask", ask, continuations={"finish": finish}),
                map=Map(1, aggregate),
                input_mapping=mapping,
                output_binding=bind,
            ),
        ),
        (),
    )
    mixed_failure = Workflow(
        "mixed_failure",
        (
            Node("start", identity),
            Node("bad", Operator("fail", fail)),
            Node("edge", identity),
            Node("exit", identity),
        ),
        (
            Edge("bad", "start", "bad"),
            Edge("edge", "start", "edge"),
            Edge("broken", "edge", "exit", fail_edge),
        ),
        failure_policy="continue_running_branch",
    )
    no_route = Workflow(
        "loop_no_route",
        (Node("start", identity), Node("loop", identity), Node("exit", identity)),
        (
            Edge("start", "start", "loop"),
            Edge("back", "loop", "loop", reject),
            Edge("exit", "loop", "exit", reject),
        ),
    )
    return tuple(map(compile_graph, (interactive, mixed_failure, no_route)))


async def sample(sink: MeasuredSink, cases) -> None:
    interactive, mixed_failure, no_route = cases
    invocation = Invocation(
        interactive,
        input=1,
        context={"last": {"value": 0}},
        runtime_event_handler=sink.record_runtime if sink is not None else None,
        runtime_event_level="standard" if sink is None else sink.runtime_level,
    )
    result = await invocation.run()
    [key] = result.state.suspensions
    await invocation.pause()
    assert (await invocation.resume({key: 2})).outputs == {"ask": {"sum": 3}}
    result = await Invocation(
        mixed_failure,
        input=1,
        runtime_event_handler=sink.record_runtime if sink is not None else None,
        runtime_event_level="standard" if sink is None else sink.runtime_level,
    ).run()
    assert [error.phase for error in result.errors] == ["operator", "condition"]
    result = await Invocation(
        no_route,
        input=1,
        runtime_event_handler=sink.record_runtime if sink is not None else None,
        runtime_event_level="standard" if sink is None else sink.runtime_level,
    ).run()
    assert [error.code for error in result.errors] == ["LOOP_NO_ROUTE"]

    entered = asyncio.Event()

    async def hold(value: int) -> int:
        entered.set()
        await asyncio.Event().wait()
        return value

    cancel = Workflow("cancel", (Node("hold", Operator("hold", hold)),), ())
    invocation = Invocation(
        cancel,
        input=1,
        runtime_event_handler=sink.record_runtime if sink is not None else None,
        runtime_event_level="standard" if sink is None else sink.runtime_level,
    )
    async with asyncio.TaskGroup() as group:
        drive = group.create_task(invocation.run())
        await entered.wait()
        result = await invocation.cancel()
        assert result.state.status == "cancelled" and await drive is result


async def profile(repeats: int, iterations: int) -> list[dict]:
    cases = compile_cases()
    emit = _event_recording.EventRecorder.emit
    results = []
    for _ in range(repeats):
        durations: Counter[str] = Counter()
        sink = MeasuredSink("full")

        def instrumented(recorder, kind, *args, _durations=durations, **kwargs):
            now = kwargs.get("started")
            if now is None:
                now = monotonic_ns()
            result = emit(recorder, kind, *args, **kwargs)
            _durations[kind] += monotonic_ns() - now
            return result

        async with asyncio.timeout(20):
            with patch.object(_event_recording.EventRecorder, "emit", instrumented):
                for _ in range(iterations):
                    await sample(sink, cases)
        # The public alias has all event types across the four workflows.
        assert set(sink.counts) == set(RuntimeEventType.__args__)
        results.append(
            {
                key: {
                    "count": count,
                    "capture_emit_minus_sink_ns": durations[key] - sink.append_ns[key],
                    "sink_body_ns": sink.append_ns[key],
                }
                for key, count in sorted(sink.counts.items())
            }
        )
    return results


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--iterations", type=int, default=50)
    args = parser.parse_args()
    data = {
        "revision": args.revision,
        "source": str(Path(core.__file__).resolve()),
        "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "repeats": args.repeats,
        "iterations": args.iterations,
        "samples": await profile(args.repeats, args.iterations),
    }
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
