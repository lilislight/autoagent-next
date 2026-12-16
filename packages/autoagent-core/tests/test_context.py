"""Live Context visibility, atomic ContextPatch commits, and event isolation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    InvocationResult,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    Suspension,
    UserEvent,
    Workflow,
    WorkflowCompiler,
)

from .event_helpers import handlers


class FullEventRecorder:
    collect_runtime = True
    collect_user = False
    runtime_level: RuntimeEventLevel = "full"

    def __init__(self) -> None:
        self.events: list[RuntimeEvent] = []

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.events.append(event)

    def record_user(self, event: UserEvent) -> None:
        pytest.fail("User Event collection is disabled.")


def identity(value: int) -> int:
    return value


async def test_result_context_is_read_only_and_independent_of_exit_outputs() -> None:
    workflow = Workflow("one", (Node("exit", Operator("id", identity)),), ())
    inv = Invocation(workflow, input=7)
    assert inv.result.context == {}
    result = await inv.run()
    assert result.context == {} and result.outputs == {"exit": 7}
    assert InvocationResult(inv.id, result.state).context == {}
    with pytest.raises(TypeError):
        result.context["exit"] = 1  # type: ignore[index]


@pytest.mark.parametrize(
    "case", ["none", "empty", "missing", "replace", "same", "delete"]
)
async def test_watch_only_wakes_for_effective_intermediate_context_commits(
    case: str,
) -> None:
    class Value:
        def __eq__(self, other: object) -> bool:
            pytest.fail("Committing a patch must not compare business values.")

    original, replacement = Value(), Value()
    patches = {
        "none": None,
        "empty": ContextPatch(),
        "missing": ContextPatch(delete=("missing",)),
        "replace": ContextPatch(
            set={"key": replacement, "nullable": None}, delete=("old",)
        ),
        "same": ContextPatch(set={"key": original}),
        "delete": ContextPatch(delete=("old",)),
    }
    entered, commit, committed, finish = (asyncio.Event() for _ in range(4))

    async def first(value: int) -> int:
        entered.set()
        await commit.wait()
        return value

    def bind(ctx: OutputBindingContext) -> ContextPatch | None:
        assert ctx.context is live.context
        return patches[case]

    async def last(value: int) -> int:
        committed.set()
        await finish.wait()
        return value

    workflow = Workflow(
        "watch-context",
        (
            Node("first", Operator("first", first), output_binding=bind),
            Node("exit", Operator("last", last)),
        ),
        (Edge("next", "first", "exit"),),
    )
    inv = Invocation(workflow, input=7, context={"key": original, "old": None})
    live = inv.result
    assert live.context["key"] is original
    with pytest.raises(TypeError):
        del live.context["key"]  # type: ignore[attr-defined]
    async with (
        asyncio.timeout(3),
        aclosing(inv.watch()) as watch,
        asyncio.TaskGroup() as tasks,
    ):
        drive = tasks.create_task(inv.run())
        await entered.wait()
        assert (await anext(watch)).context is live.context
        pending = tasks.create_task(anext(watch))
        commit.set()
        await committed.wait()
        if case in ("none", "empty", "missing"):
            await asyncio.sleep(0)
            assert not pending.done()
        else:
            view = await pending
            assert (
                view.state.status == "running"
                and view.outputs == {}
                and not view.errors
            )
            assert view.context is live.context is inv.result.context
            pending = tasks.create_task(anext(watch))
        assert live.context["key"] is (replacement if case == "replace" else original)
        assert ("old" in live.context) == (case not in ("delete", "replace"))
        if case == "replace":
            assert live.context["nullable"] is None
        finish.set()
        final = await drive
        assert await pending is final is inv.result
        assert final.context is live.context
        assert final.outputs == {"exit": 7}


async def test_live_context_updates_visible_to_running_stream_and_preserves_prior_subvalues() -> (
    None
):
    stream_started = asyncio.Event()
    patch_committed = asyncio.Event()
    observed: list[tuple[str, Any]] = []
    retained_subvalues: list[Any] = []

    async def stream_chunks(value: int) -> AsyncIterator[int]:
        yield value
        await patch_committed.wait()
        yield value + 1

    class ObserveLiveContext:
        def initial(self, ctx: StreamContext) -> list[int]:
            retained_subvalues.append(ctx.context["box"])
            observed.append(
                ("initial", ctx.context["box"]["v"], "obsolete" in ctx.context)
            )
            return []

        def add(self, ctx: StreamContext, state: list[int], chunk: int) -> list[int]:
            observed.append(
                (
                    f"add-{chunk}",
                    ctx.context["box"]["v"],
                    ctx.context.get("added"),
                    "obsolete" in ctx.context,
                )
            )
            state.append(chunk)
            if chunk == 1:
                stream_started.set()
            return state

        def finish(self, ctx: StreamContext, state: list[int]) -> int:
            observed.append(("finish", ctx.context["box"]["v"], ctx.context["added"]))
            return sum(state) + ctx.context["box"]["v"]

    async def writer(value: int) -> int:
        await stream_started.wait()
        return value

    def write_patch(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(
            set={"box": {"v": 20}, "added": "live"},
            delete=("obsolete",),
        )

    def notify_committed(ctx: ConditionContext) -> bool:
        assert ctx.context["box"]["v"] == 20
        assert "obsolete" not in ctx.context
        patch_committed.set()
        return True

    workflow = Workflow(
        "live-stream-context",
        (
            Node("start", Operator("id", identity)),
            Node(
                "streamer",
                Operator("stream", stream_chunks),
                stream=Stream(ObserveLiveContext()),
            ),
            Node("writer", Operator("writer", writer), output_binding=write_patch),
            Node("writer_tail", Operator("id", identity)),
        ),
        (
            Edge("to_stream", "start", "streamer"),
            Edge("to_writer", "start", "writer"),
            Edge("after_writer", "writer", "writer_tail", condition=notify_committed),
        ),
    )
    result = await Invocation(
        workflow,
        input=1,
        context={"box": {"v": 1}, "obsolete": "bye"},
    ).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == {"streamer": 23, "writer_tail": 1}
    assert observed == [
        ("initial", 1, True),
        ("add-1", 1, None, True),
        ("add-2", 20, "live", False),
        ("finish", 20, "live"),
    ]
    # Previously read sub-value was never mutated in place by the top-level patch.
    assert retained_subvalues[0]["v"] == 1


async def test_live_context_updates_visible_across_retry_and_map_aggregation() -> None:
    first_attempt_failed = asyncio.Event()
    patch_done = asyncio.Event()
    seen_in_stream: list[int] = []
    seen_in_agg: list[int] = []
    attempts = 0

    async def flaky_stream(value: int) -> AsyncIterator[int]:
        nonlocal attempts
        attempts += 1
        yield value
        if attempts == 1:
            first_attempt_failed.set()
            await patch_done.wait()
            raise ValueError("retry after peer patch")

    class ReadStage:
        def initial(self, ctx: StreamContext) -> int:
            seen_in_stream.append(ctx.context["stage"])
            return ctx.context["stage"]

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    def aggregate(ctx: AggregationContext) -> int:
        seen_in_agg.append(ctx.context["stage"])
        return sum(ctx.outputs)

    async def peer_update(value: int) -> int:
        await first_attempt_failed.wait()
        return value

    def bind_stage(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"stage": 2})

    def signal_done(ctx: ConditionContext) -> bool:
        patch_done.set()
        return True

    def make_list(ctx: InputMappingContext) -> list[int]:
        return [ctx.incoming["to_map"]]

    workflow = Workflow(
        "live-retry-map",
        (
            Node("start", Operator("id", identity)),
            Node(
                "mapped",
                Operator("flaky", flaky_stream),
                input_mapping=make_list,
                stream=Stream(ReadStage()),
                map=Map(1, aggregate=aggregate),
                retry=RetryPolicy(2),
            ),
            Node("peer", Operator("peer", peer_update), output_binding=bind_stage),
            Node("peer_end", Operator("id", identity)),
        ),
        (
            Edge("to_map", "start", "mapped"),
            Edge("to_peer", "start", "peer"),
            Edge("after_peer", "peer", "peer_end", condition=signal_done),
        ),
    )
    result = await Invocation(workflow, input=5, context={"stage": 1}).run()
    assert result.state.status == "completed", result.errors
    assert seen_in_stream == [1, 2]
    assert seen_in_agg == [2]
    assert result.outputs == {"mapped": 7, "peer_end": 5}
    assert result.context == {"stage": 2}


async def test_initial_context_is_isolated_from_caller_and_across_invocations() -> None:
    def bump(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"count": ctx.context["count"] + ctx.output})

    def read_count(ctx: InputMappingContext) -> int:
        return ctx.context["count"] + ctx.context["nested"]["n"]

    workflow = Workflow(
        "isolated-initial",
        (
            Node("step", Operator("id", identity), output_binding=bump),
            Node("end", Operator("id", identity), input_mapping=read_count),
        ),
        (Edge("next", "step", "end"),),
    )
    ir = WorkflowCompiler().compile(workflow)
    initial = {"count": 10, "nested": {"n": 1}}

    inv1 = Invocation(ir, input=3, context=initial)
    inv2 = Invocation(ir, input=7, context=initial)
    # Top-level caller dict edits after creation do not affect live Context.
    initial["count"] = 999
    initial["extra"] = True

    res1, res2 = await asyncio.gather(inv1.run(), inv2.run())
    assert res1.outputs == {"end": 14}
    assert res2.outputs == {"end": 18}


async def test_patch_set_delete_none_empty_missing_and_duplicate_deletes_and_events() -> (
    None
):
    sink = FullEventRecorder()

    def noop_none(ctx: OutputBindingContext) -> None:
        return None

    def noop_empty(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch()

    def update(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(
            set={"kept": 2, "added": [1, 2]},
            delete=("drop", "missing", "drop", "also_drop", "also_drop"),
        )

    def verify(ctx: ConditionContext) -> bool:
        assert dict(ctx.context) == {"kept": 2, "added": [1, 2], "untouched": "ok"}
        return True

    op = Operator("id", identity)
    workflow = Workflow(
        "patch-shapes",
        (
            Node("n1", op, output_binding=noop_none),
            Node("n2", op, output_binding=noop_empty),
            Node("n3", op, output_binding=update),
            Node("end", op),
        ),
        (
            Edge("e1", "n1", "n2"),
            Edge("e2", "n2", "n3"),
            Edge("e3", "n3", "end", condition=verify),
        ),
    )
    result = await Invocation(
        workflow,
        input=1,
        context={"kept": 1, "drop": "x", "also_drop": "y", "untouched": "ok"},
        **handlers(sink),
    ).run()
    assert result.state.status == "completed", result.errors

    created = sink.events[0]
    assert created.event_type == "InvocationCreated"
    # InvocationCreated snapshot must not be mutated by later live Context patches.
    assert created.data["context"] == {
        "kept": 1,
        "drop": "x",
        "also_drop": "y",
        "untouched": "ok",
    }

    bound = [e for e in sink.events if e.event_type == "OutputBound"]
    assert len(bound) == 3
    assert bound[0].data == {"set": {}, "deleted": []}
    assert bound[1].data == {"set": {}, "deleted": []}
    assert bound[2].data == {
        "set": {"kept": 2, "added": [1, 2]},
        "deleted": ["drop", "also_drop"],
    }


class FailingSetMapping(dict[str, Any]):
    def items(self):  # type: ignore[override]
        yield ("new", 42)
        raise RuntimeError("set iteration failed")


def failing_delete_iter():
    yield "drop"
    raise RuntimeError("delete iteration failed")


@pytest.mark.parametrize(
    "case_name",
    [
        "dict_return",
        "int_return",
        "same_key_conflict",
        "non_str_set_key",
        "non_mapping_set",
        "str_delete",
        "bytes_delete",
        "dict_delete",
        "non_str_delete_item",
        "delete_then_conflict",
        "set_iter_exception",
        "delete_iter_exception",
        "binding_raises",
    ],
)
async def test_invalid_patch_is_rejected_atomically_without_partial_commit(
    case_name: str,
) -> None:
    bad_failed = asyncio.Event()
    order: list[str] = []

    class WatchFailure:
        collect_runtime = True
        collect_user = False
        runtime_level: RuntimeEventLevel = "basic"

        def record_runtime(self, event: RuntimeEvent) -> None:
            if (
                event.event_type == "NodeFailed"
                and event.payload.get("node_id") == "bad"
            ):
                order.append("bad_failed")
                bad_failed.set()

        def record_user(self, event: UserEvent) -> None:
            pytest.fail("User Event collection is disabled.")

    def bad_bind(ctx: OutputBindingContext) -> Any:
        if case_name == "binding_raises":
            raise ValueError("binding exploded")
        cases: dict[str, Any] = {
            "dict_return": {"new": 1},
            "int_return": 123,
            "same_key_conflict": ContextPatch(set={"k": 1}, delete=("k",)),
            "non_str_set_key": ContextPatch(set={"new": 1, 1: "bad"}),  # type: ignore[dict-item]
            "non_mapping_set": ContextPatch(set="not-a-mapping"),  # type: ignore[arg-type]
            "str_delete": ContextPatch(set={"new": 1}, delete="drop"),
            "bytes_delete": ContextPatch(set={"new": 1}, delete=b"drop"),  # type: ignore[arg-type]
            "dict_delete": ContextPatch(set={"new": 1}, delete={"drop": 1}),  # type: ignore[arg-type]
            "non_str_delete_item": ContextPatch(
                set={"new": 1},
                delete=("drop", 1),  # type: ignore[arg-type]
            ),
            "delete_then_conflict": ContextPatch(
                set={"new": 1}, delete=("drop", "new")
            ),
            "set_iter_exception": ContextPatch(
                set=FailingSetMapping({"new": 42}), delete=("drop",)
            ),
            "delete_iter_exception": ContextPatch(
                set={"new": 1}, delete=failing_delete_iter()
            ),
        }
        return cases[case_name]

    async def wait_for_bad_failure(value: int) -> int:
        await bad_failed.wait()
        return value

    def peer_condition(ctx: ConditionContext) -> bool:
        order.append("peer_condition")
        assert dict(ctx.context) == {"drop": "stay", "orig": 1}
        assert "new" not in ctx.context and "k" not in ctx.context
        return True

    def peer_read(ctx: InputMappingContext) -> dict[str, Any]:
        order.append("peer_read")
        return dict(ctx.context)

    def peer_op(value: dict[str, Any]) -> dict[str, Any]:
        return value

    workflow = Workflow(
        "atomic-reject",
        (
            Node("start", Operator("id", identity)),
            Node("bad", Operator("id", identity), output_binding=bad_bind),
            Node("peer_gate", Operator("gate", wait_for_bad_failure)),
            Node("peer", Operator("peer", peer_op), input_mapping=peer_read),
        ),
        (
            Edge("e_bad", "start", "bad"),
            Edge("e_gate", "start", "peer_gate"),
            Edge("e_peer", "peer_gate", "peer", condition=peer_condition),
        ),
        failure_policy="continue_running_branch",
    )
    result = await Invocation(
        workflow,
        input=1,
        context={"drop": "stay", "orig": 1},
        **handlers(WatchFailure()),
    ).run()
    assert result.state.status == "failed"
    assert len(result.errors) == 1
    assert result.errors[0].node_id == "bad"
    assert result.errors[0].phase == "output_binding"
    assert order == ["bad_failed", "peer_condition", "peer_read"]
    assert result.outputs["peer"] == {"drop": "stay", "orig": 1}
    assert result.context == result.outputs["peer"]


async def test_invalid_patch_fail_fast_stops_peer_and_preserves_context() -> None:
    peer_started = asyncio.Event()
    observed_after_failure: list[dict[str, Any]] = []

    class CaptureOnFail:
        collect_runtime = True
        collect_user = False
        runtime_level: RuntimeEventLevel = "basic"

        def record_runtime(self, event: RuntimeEvent) -> None:
            if (
                event.event_type == "NodeFailed"
                and event.payload.get("node_id") == "bad"
            ):
                observed_after_failure.append(dict(state.context))

        def record_user(self, event: UserEvent) -> None:
            pytest.fail("User Event collection is disabled.")

    async def slow_peer(value: int) -> int:
        peer_started.set()
        await asyncio.Event().wait()
        return value

    async def bad_op(value: int) -> int:
        await peer_started.wait()
        return value

    def bad_bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"new": 1}, delete=("drop", "new"))

    wf = Workflow(
        "atomic-fail-fast",
        (
            Node("start", Operator("id", identity)),
            Node("bad", Operator("bad", bad_op), output_binding=bad_bind),
            Node("peer", Operator("peer", slow_peer)),
        ),
        (Edge("eb", "start", "bad"), Edge("ep", "start", "peer")),
        failure_policy="fail_fast",
    )
    inv = Invocation(
        wf, input=1, context={"drop": "stay", "orig": 1}, **handlers(CaptureOnFail())
    )
    state = inv._state
    assert state is not None
    res = await inv.run()
    assert res.state.status == "failed" and res.outputs == {}
    assert res.errors[0].phase == "output_binding"
    assert observed_after_failure == [{"drop": "stay", "orig": 1}]


async def test_dynamic_mapping_capture_avoids_id_reuse_and_keeps_shared_refs() -> None:
    from collections.abc import Mapping as MappingABC
    from types import MappingProxyType

    class DynamicMapping(MappingABC[str, Any]):
        def __init__(self, prefix: str, count: int) -> None:
            self._prefix = prefix
            self._count = count

        def __getitem__(self, key: str) -> Any:
            idx = int(key.removeprefix(self._prefix))
            return [idx, {"id": idx}]

        def __iter__(self):
            return (f"{self._prefix}{i}" for i in range(self._count))

        def __len__(self) -> int:
            return self._count

    class DynamicDict(dict[str, Any]):
        def __init__(self, count: int) -> None:
            super().__init__()
            self._count = count

        def __getitem__(self, key: str) -> Any:
            idx = int(key.removeprefix("p"))
            return [idx * 10]

        def __iter__(self):
            return (f"p{i}" for i in range(self._count))

        def items(self):  # type: ignore[override]
            for i in range(self._count):
                yield f"p{i}", [i * 10]

    shared = [7, 8]

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        # Verify initial dynamic mapping captured distinct values without memo collision.
        for i in range(8):
            assert list(ctx.context[f"init{i}"]) == [i, {"id": i}]
        return ContextPatch(
            set=DynamicMapping("patch", 8),
        )

    def bind_nested(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(
            set={
                "proxy": MappingProxyType(DynamicDict(8)),
                "shared_a": shared,
                "shared_b": shared,
            }
        )

    def verify(ctx: InputMappingContext) -> dict[str, Any]:
        for i in range(8):
            assert list(ctx.context[f"patch{i}"]) == [i, {"id": i}]
            assert list(ctx.context["proxy"][f"p{i}"]) == [i * 10]
        # Legitimate shared reference still reuses the same frozen object.
        assert ctx.context["shared_a"] is ctx.context["shared_b"]
        assert list(ctx.context["shared_a"]) == [7, 8]
        return {"ok": 1}

    def echo_dict(value: dict[str, Any]) -> dict[str, Any]:
        return value

    op = Operator("id", identity)
    wf = Workflow(
        "dynamic-mapping-capture",
        (
            Node("a", op, output_binding=bind),
            Node("b", op, output_binding=bind_nested),
            Node("c", Operator("echo", echo_dict), input_mapping=verify),
        ),
        (Edge("ab", "a", "b"), Edge("bc", "b", "c")),
    )
    result = await Invocation(wf, input=1, context=DynamicMapping("init", 8)).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == {"c": {"ok": 1}}


async def test_condition_failure_does_not_rollback_committed_patch() -> None:
    seen: list[dict[str, Any]] = []

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"committed": ctx.output}, delete=("old",))

    def fail_edge(ctx: ConditionContext) -> bool:
        assert ctx.context["committed"] == 9
        assert "old" not in ctx.context
        raise ValueError("edge failed")

    def ok_edge(ctx: ConditionContext) -> bool:
        seen.append(dict(ctx.context))
        return True

    def read_ctx(ctx: InputMappingContext) -> int:
        return ctx.context["committed"]

    op = Operator("id", identity)
    workflow = Workflow(
        "no-rollback-on-condition-fail",
        (
            Node("start", op, output_binding=bind),
            Node("bad_branch", op),
            Node("good_branch", op, input_mapping=read_ctx),
        ),
        (
            Edge("bad", "start", "bad_branch", condition=fail_edge),
            Edge("good", "start", "good_branch", condition=ok_edge),
        ),
        failure_policy="continue_running_branch",
    )
    result = await Invocation(workflow, input=9, context={"old": True}).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "condition"
    assert result.outputs == {"good_branch": 9}
    assert result.context == {"committed": 9}
    assert seen == [{"committed": 9}]


@pytest.mark.parametrize("cancel_at", [None, "suspended", "paused"])
async def test_live_context_persists_across_pause_suspend_and_resume(
    cancel_at: str | None,
) -> None:
    def first_bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"step": 1})

    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"v": value}, output=value)

    def cont(output: int, response: int) -> int:
        return output + response

    def second_bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(
            set={"step": ctx.context["step"] + ctx.output}, delete=("old",)
        )

    def read_step(ctx: InputMappingContext) -> int:
        return ctx.context["step"]

    op = Operator("id", identity)
    workflow = Workflow(
        "pause-suspend-context",
        (
            Node("a", op, output_binding=first_bind),
            Node(
                "b",
                Operator("ask", ask, continuations={"cont": cont}),
                output_binding=second_bind,
            ),
            Node("c", op, input_mapping=read_step),
        ),
        (Edge("ab", "a", "b"), Edge("bc", "b", "c")),
    )
    value = object()
    inv = Invocation(
        workflow, input=2, context={"step": 0, "old": None, "value": value}
    )
    live = inv.result
    suspended = await inv.run()
    assert suspended.state.status == "suspended"
    assert suspended.context == live.context == {"step": 1, "old": None, "value": value}
    if cancel_at == "suspended":
        assert (await inv.cancel()).context == suspended.context
        return
    paused = await inv.pause()
    assert paused.state.status == "paused"
    if cancel_at == "paused":
        assert (await inv.cancel()).context == paused.context
        return
    [sid] = paused.state.suspensions
    final = await inv.resume({sid: 3})
    assert final.state.status == "completed"
    assert final.outputs == {"c": 6}
    assert live.context is final.context
    assert final.context == {"step": 6, "value": value}
    for snapshot in (suspended, paused):
        assert snapshot.context == {"step": 1, "old": None, "value": value}
        assert snapshot.context["value"] is value
        with pytest.raises(TypeError):
            snapshot.context["step"] = 0  # type: ignore[index]


async def test_cyclic_and_arbitrary_values_in_context_and_patch_succeed() -> None:
    cyclic_initial: dict[str, Any] = {}
    cyclic_initial["self"] = cyclic_initial
    op = Operator("id", identity)

    def bind_cyclic(ctx: OutputBindingContext) -> ContextPatch:
        assert ctx.context["self"] is cyclic_initial
        cyclic: dict[str, Any] = {"ok": 1}
        cyclic["self"] = cyclic
        return ContextPatch(set={"cyclic": cyclic, "nan": float("nan")})

    def read_back(ctx: InputMappingContext) -> int:
        assert ctx.context["cyclic"]["self"] is ctx.context["cyclic"]
        assert ctx.context["nan"] != ctx.context["nan"]
        return ctx.context["cyclic"]["ok"]

    res = await Invocation(
        Workflow(
            "cyc-patch",
            (
                Node("a", op, output_binding=bind_cyclic),
                Node("b", op, input_mapping=read_back),
            ),
            (Edge("ab", "a", "b"),),
        ),
        input=1,
        context=cyclic_initial,
    ).run()
    assert res.state.status == "completed", res.errors
    assert res.outputs == {"b": 1}
    assert res.context["cyclic"]["self"] is res.context["cyclic"]


async def test_cancel_preserves_committed_patch_and_skips_cancelled_branch_binding() -> (
    None
):
    committed = asyncio.Event()
    blocked = asyncio.Event()
    cancelled_binding_ran = False

    def fast_bind(ctx: OutputBindingContext) -> ContextPatch:
        committed.set()
        return ContextPatch(set={"done": ctx.output})

    async def slow_op(value: int) -> int:
        blocked.set()
        await asyncio.Event().wait()
        return value

    def slow_bind(ctx: OutputBindingContext) -> ContextPatch:
        nonlocal cancelled_binding_ran
        cancelled_binding_ran = True
        return ContextPatch(set={"should_not_commit": 1})

    op = Operator("id", identity)
    wf = Workflow(
        "cancel-patch",
        (
            Node("start", op),
            Node("fast", op, output_binding=fast_bind),
            Node("slow", Operator("slow", slow_op), output_binding=slow_bind),
        ),
        (Edge("ef", "start", "fast"), Edge("es", "start", "slow")),
    )
    inv = Invocation(wf, input=4)
    state = inv._state
    assert state is not None
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(inv.run())
        await committed.wait()
        await blocked.wait()
        assert state.context == {"done": 4}
        cancel = tasks.create_task(inv.cancel())
    assert cancel.result() is drive.result()
    assert cancel.result().state.status == "cancelled"
    assert cancel.result().outputs == {"fast": 4}
    assert cancel.result().context == {"done": 4}
    assert not cancelled_binding_ran


async def test_patch_set_accepts_owned_map_output_and_mapping_proxy_initial_context() -> (
    None
):
    from types import MappingProxyType

    def produce(value: int) -> dict[str, int]:
        return {"a": value, "b": value + 1}

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set=ctx.output)

    def read_both(ctx: InputMappingContext) -> int:
        return ctx.context["init"] + ctx.context["a"] + ctx.context["b"]

    wf = Workflow(
        "owned-map-patch",
        (
            Node("p", Operator("produce", produce), output_binding=bind),
            Node("end", Operator("id", identity), input_mapping=read_both),
        ),
        (Edge("next", "p", "end"),),
    )
    res = await Invocation(wf, input=5, context=MappingProxyType({"init": 10})).run()
    assert res.state.status == "completed", res.errors
    assert res.outputs == {"end": 21}
