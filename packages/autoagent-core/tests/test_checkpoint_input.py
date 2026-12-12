"""Checkpoint input availability for work that can still consume it."""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from autoagent.core import (
    CheckpointError,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    Stream,
    StreamContext,
    Workflow,
)


def _assert_unloaded(invocation: Invocation) -> None:
    with pytest.raises(InvocationControlError, match="unloaded"):
        _ = invocation.result


@pytest.mark.parametrize("paused", [False, True], ids=["created", "ready"])
@pytest.mark.parametrize("input_value", [None, object()], ids=["none", "object"])
async def test_checkpoint_rejects_missing_initial_invocation_input(paused, input_value):
    def identity(value):
        return value

    pauses = []

    def on_event(event: RuntimeEvent) -> None:
        if event.event_type == "InvocationStarted":
            pauses.append(
                asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
            )

    workflow = Workflow("entry", (Node("exit", Operator("identity", identity)),), ())
    inv = Invocation(workflow, input=input_value, runtime_event_handler=on_event)
    if paused:
        result = await asyncio.wait_for(inv.run(), 1)
        assert (await pauses[0]) is result and result.state.status == "paused"
    saved = inv.checkpoint()
    assert saved["input"] is input_value
    assert saved["ready"] == ((("exit", ()),) if paused else ())
    damaged = saved.copy()
    del damaged["input"]
    inv.unload()
    with pytest.raises(CheckpointError, match="missing Invocation input"):
        Invocation.from_checkpoint(workflow, damaged)
    with pytest.raises(CheckpointError, match="missing Invocation input"):
        inv.load(damaged)
    _assert_unloaded(inv)
    assert (await inv.load(saved).run()).outputs["exit"] is input_value


async def test_checkpoint_rejects_missing_unclaimed_map_input():
    values = [object(), None, object()]
    seen = []
    pauses = []

    def work(value):
        seen.append(value)
        return value

    def on_event(event: RuntimeEvent) -> None:
        if event.event_type == "OperatorCallCompleted" and not pauses:
            pauses.append(
                asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
            )

    workflow = Workflow(
        "unclaimed", (Node("exit", Operator("work", work), map=Map(1)),), ()
    )
    inv = Invocation(workflow, input=values, runtime_event_handler=on_event)
    assert (await asyncio.wait_for(inv.run(), 1)).state.status == "paused"
    assert (await pauses[0]).state.status == "paused"
    saved = inv.checkpoint()
    key = ("exit", ())
    node = saved["executions"][key]
    assert node["next_index"] == 1 and node["input_slots"] == {1: None, 2: values[2]}
    damaged = {**saved, "executions": {key: {**node, "input_slots": {2: values[2]}}}}
    inv.unload()
    with pytest.raises(CheckpointError, match="missing Map input slot 1"):
        inv.load(damaged)
    _assert_unloaded(inv)
    assert (await inv.load(saved).run()).outputs["exit"] == values
    assert seen == values


class _ReturnStreamInput:
    def initial(self, ctx: StreamContext) -> Any:
        return ctx.input

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        return state

    def finish(self, ctx: StreamContext, state: Any) -> Any:
        return state


async def _park_work(
    stage: str, *, mapped: bool, zero_arg: bool = False, explicit_none: bool = False
):
    value = None if zero_arg or explicit_none else object()
    seen = []
    pauses = []
    stream = stage.endswith("stream")
    retry_staged = stage in ("queued-retry", "delayed-retry")
    retry = stage.endswith("retry") or stage == "exhausted"

    def work(prepared):
        seen.append(prepared)
        if len(seen) == 1 and (retry_staged or stage == "exhausted"):
            raise ValueError("retry Entry")
        if retry and stage != "exhausted" and len(seen) == 2:
            return prepared
        return RuntimeAPI.current().suspend(request="continue", output=prepared)

    def work_without_input():
        return work(None)

    def finish(output, response):
        if retry and stage != "exhausted":
            raise ValueError("retry from Continuation")
        return output

    def chunks(output, response) -> Iterator[int]:
        yield response

    def prepare(ctx: InputMappingContext):
        return [value] if mapped else value

    def on_event(event: RuntimeEvent) -> None:
        if event.event_type == "OperatorCallFailed" and event.payload["will_retry"]:
            pauses.append(
                asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
            )

    node = Node(
        "exit",
        Operator(
            "work",
            work_without_input if zero_arg else work,
            continuations={"finish": chunks if stream else finish},
        ),
        input_mapping=None if zero_arg else prepare,
        retry=RetryPolicy(2, 0.01 if stage == "delayed-retry" else 0)
        if retry
        else None,
        stream=Stream(_ReturnStreamInput()) if stream else None,
        map=Map(1) if mapped else None,
    )
    workflow = Workflow("fixed-input", (node,), ())
    inv = Invocation(workflow, runtime_event_handler=on_event if retry_staged else None)
    result = await asyncio.wait_for(inv.run(), 1)
    if retry_staged:
        assert (await pauses[0]) is result and result.state.status == "paused"
        sid = None
    else:
        assert result.state.status == "suspended"
        [sid] = result.state.suspensions
        if stage.startswith("accepted-"):
            inv.respond({sid: 1})
            sid = None
    return workflow, inv, value, sid, seen


@pytest.mark.parametrize("mapped", [False, True], ids=["single", "map"])
@pytest.mark.parametrize(
    "stage",
    [
        "queued-retry",
        "delayed-retry",
        "waiting-retry",
        "accepted-retry",
        "waiting-stream",
        "accepted-stream",
    ],
)
async def test_checkpoint_rejects_missing_fixed_input(mapped, stage):
    workflow, inv, value, sid, seen = await _park_work(stage, mapped=mapped)
    saved = inv.checkpoint()
    key = ("exit", ())
    node = saved["executions"][key]
    assert "input" not in saved
    if stage == "delayed-retry":
        assert len(saved["retries"]) == 1
    elif stage == "queued-retry" or stage.startswith("accepted-"):
        [unit] = node["pending"]
        assert (unit["continuation"] is None) == (stage == "queued-retry")
    else:
        assert list(saved["waiting"]) == [sid]
    damaged_node = node.copy()
    if mapped:
        assert node["input_slots"][0] is value
        damaged_node["input_slots"] = {}
    else:
        assert damaged_node.pop("input") is value
    damaged = {**saved, "executions": {key: damaged_node}}
    inv.unload()
    message = "missing Map input slot 0" if mapped else "missing Node input"
    with pytest.raises(CheckpointError, match=message):
        Invocation.from_checkpoint(workflow, damaged)
    with pytest.raises(CheckpointError, match=message):
        inv.load(damaged)
    _assert_unloaded(inv)
    inv.load(saved)
    if sid is not None:
        inv.respond({sid: 1})
    result = await asyncio.wait_for(inv.run(), 1)
    output = result.outputs["exit"]
    assert (output[0] if mapped else output) is value
    assert seen == [value] * (1 if stage.endswith("stream") else 2)


@pytest.mark.parametrize("mapped", [False, True], ids=["single", "map"])
@pytest.mark.parametrize("stage", ["released", "exhausted"])
@pytest.mark.parametrize("accepted", [False, True], ids=["waiting", "accepted"])
async def test_checkpoint_allows_released_input_for_continuation(
    mapped, stage, accepted
):
    workflow, inv, value, sid, seen = await _park_work(stage, mapped=mapped)
    if accepted:
        inv.respond({sid: 1})
    saved = inv.checkpoint()
    node = saved["executions"]["exit", ()]
    if mapped:
        assert node["input_slots"] == {}
    else:
        assert "input" not in node
    inv.unload()
    restored = Invocation.from_checkpoint(workflow, saved)
    if not accepted:
        restored.respond({sid: 1})
    output = (await asyncio.wait_for(restored.run(), 1)).outputs["exit"]
    assert (output[0] if mapped else output) is value
    assert seen == [value] * (2 if stage == "exhausted" else 1)


@pytest.mark.parametrize("stage", ["queued-retry", "waiting-retry", "accepted-stream"])
async def test_checkpoint_allows_zero_argument_retry_and_continuation(stage):
    workflow, inv, _, sid, _ = await _park_work(stage, mapped=False, zero_arg=True)
    saved = inv.checkpoint()
    assert "input" not in saved["executions"]["exit", ()]
    inv.unload()
    restored = Invocation.from_checkpoint(workflow, saved)
    if sid is not None:
        restored.respond({sid: 1})
    assert (await asyncio.wait_for(restored.run(), 1)).outputs == {"exit": None}


@pytest.mark.parametrize("mapped", [False, True], ids=["single", "map"])
async def test_checkpoint_accepts_present_none_as_fixed_input(mapped):
    workflow, inv, _, _, seen = await _park_work(
        "queued-retry", mapped=mapped, explicit_none=True
    )
    saved = inv.checkpoint()
    node = saved["executions"]["exit", ()]
    if mapped:
        assert node["input_slots"] == {0: None}
    else:
        assert node["input"] is None
    inv.unload()
    restored = Invocation.from_checkpoint(workflow, saved)
    result = await asyncio.wait_for(restored.run(), 1)
    assert result.outputs == {"exit": [None] if mapped else None}
    assert seen == [None, None]
