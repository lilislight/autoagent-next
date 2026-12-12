"""Calling-protocol contracts, type metadata, execution protocols, and sink checks."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Annotated, Any

import pytest

from autoagent import core
from autoagent.core import (
    ConditionContext,
    ContractError,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OperatorContract,
    OutputBindingContext,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    Suspension,
    UserEvent,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)

from .event_helpers import handlers


def single(node: Node) -> Workflow:
    return Workflow("single", (node,), ())


def test_removed_value_contract_exports_are_absent() -> None:
    for removed in (
        "ValueContract",
        "JsonValue",
        "serialize_value",
        "deserialize_value",
    ):
        assert not hasattr(core, removed)
        assert removed not in core.__all__


def test_operator_contract_metadata_and_calling_protocol_checks() -> None:
    def zero() -> int:
        return 1

    def one(value: str) -> list[int]:
        return [len(value)]

    def accepts_none(value: None) -> None:
        return value

    def cont(output: dict[str, Any], response: tuple[int, str]) -> float:
        return float(response[0])

    def gen(value: int) -> Iterator[bytes]:
        yield str(value).encode()

    compiler = WorkflowCompiler()

    ir_zero = compiler.compile(single(Node("z", Operator("z", zero))))
    assert ir_zero.node("z").contract == OperatorContract(None, int, None)
    assert not ir_zero.node("z").contract.accepts_input
    assert ir_zero.node("z").entry.inputs == ()

    ir_one = compiler.compile(single(Node("o", Operator("o", one))))
    assert ir_one.node("o").contract == OperatorContract(str, list[int], None)
    assert ir_one.node("o").contract.accepts_input
    assert ir_one.node("o").entry.inputs == (str,)

    ir_none = compiler.compile(single(Node("n", Operator("n", accepts_none))))
    assert ir_none.node("n").contract.accepts_input
    assert ir_none.node("n").contract.input is type(None)
    assert ir_none.node("n").contract.output is type(None)

    ir_cont = compiler.compile(
        single(Node("c", Operator("c", one, continuations={"next": cont})))
    )
    assert ir_cont.node("c").continuations["next"].inputs == (
        dict[str, Any],
        tuple[int, str],
    )
    assert ir_cont.node("c").output_type == (list[int] | float)

    class Collect:
        def initial(self, ctx: StreamContext) -> list[bytes]:
            return []

        def add(
            self, ctx: StreamContext, state: list[bytes], chunk: bytes
        ) -> list[bytes]:
            state.append(chunk)
            return state

        def finish(self, ctx: StreamContext, state: list[bytes]) -> int:
            return len(state)

    ir_stream = compiler.compile(
        single(Node("s", Operator("s", gen), stream=Stream(Collect())))
    )
    assert ir_stream.node("s").contract.chunk is bytes
    assert ir_stream.node("s").unit_output_type is int

    # Calling-protocol mismatches are still rejected.
    with pytest.raises(WorkflowCompileError, match="does not match operator arity"):
        compiler.compile(
            single(Node("bad", Operator("bad", zero, OperatorContract(int, int))))
        )
    with pytest.raises(WorkflowCompileError, match="Chunk contract requires"):
        compiler.compile(
            single(Node("bad", Operator("bad", one, OperatorContract(str, int, bytes))))
        )


def test_annotated_and_pydantic_metadata_preserved_without_validation() -> None:
    pydantic = pytest.importorskip("pydantic")

    class CustomModel(pydantic.BaseModel):
        @pydantic.field_validator("x")
        @classmethod
        def must_be_positive(cls, v: int) -> int:
            if v <= 0:
                raise ValueError("must be positive")
            return v

        @pydantic.computed_field
        @property
        def doubled(self) -> int:
            return self.x * 2

        x: int

    meta = Annotated[CustomModel, "external-schema-tag"]

    def work(value, /) -> Any:
        return value

    ir = WorkflowCompiler().compile(
        single(
            Node("work", Operator("work", work, OperatorContract(meta, CustomModel)))
        )
    )
    assert ir.node("work").contract.input == meta
    assert ir.node("work").contract.output is CustomModel


async def test_execution_protocols_remain_enforced_at_runtime() -> None:
    def identity(value: Any) -> Any:
        return value

    def bad_condition(ctx: ConditionContext) -> Any:
        return "truthy-not-bool"

    def bad_binding(ctx: OutputBindingContext) -> Any:
        return {"not": "a patch"}

    def bad_map_input(ctx: InputMappingContext) -> Any:
        return (1, 2, 3)

    # 1. Condition must return bool.
    wf_cond = Workflow(
        "cond",
        (Node("a", Operator("id", identity)), Node("b", Operator("id", identity))),
        (Edge("ab", "a", "b", condition=bad_condition),),
    )
    res_cond = await Invocation(wf_cond, input=1).run()
    assert res_cond.state.status == "failed"
    assert res_cond.errors[0].phase == "condition"
    assert res_cond.errors[0].edge_id == "ab"

    # 2. OutputBinding must return ContextPatch | None.
    res_bind = await Invocation(
        single(Node("a", Operator("id", identity), output_binding=bad_binding)),
        input=1,
    ).run()
    assert res_bind.state.status == "failed"
    assert res_bind.errors[0].phase == "output_binding"

    # 3. Map entry and mapped input must be a list.
    with pytest.raises(ContractError, match="Map input must be a list"):
        Invocation(single(Node("m", Operator("id", identity), map=Map(1))), input=(1,))

    res_map = await Invocation(
        single(
            Node(
                "m",
                Operator("id", identity),
                input_mapping=bad_map_input,
                map=Map(1),
            )
        ),
        input=1,
    ).run()
    assert res_map.state.status == "failed"
    assert res_map.errors[0].phase == "input_contract"

    # 4. Suspension with undeclared target still fails suspension_contract.
    def bad_suspend(value: Any) -> Suspension:
        return RuntimeAPI.current().suspend(
            request=value, output=value, continuation="missing"
        )

    res_susp = await Invocation(
        single(Node("s", Operator("s", bad_suspend))), input=1
    ).run()
    assert res_susp.state.status == "failed"
    assert res_susp.errors[0].phase == "suspension_contract"


async def test_decorated_event_sink_adapter_is_accepted_without_false_rejection() -> (
    None
):
    recorded_runtime: list[RuntimeEvent] = []
    recorded_user: list[UserEvent] = []

    def two_arg_target(tag: str, event: Any) -> None:
        if tag == "rt":
            recorded_runtime.append(event)
        else:
            recorded_user.append(event)

    def adapt(tag: str):
        @functools.wraps(two_arg_target)
        def wrapper(self: Any, event: Any) -> None:
            two_arg_target(tag, event)

        return wrapper

    class DecoratedSink:
        collect_runtime = True
        collect_user = True
        runtime_level: RuntimeEventLevel = "basic"

        record_runtime = adapt("rt")
        record_user = adapt("user")

    @dataclass
    class Box:
        v: int

    def work(item: Box) -> Box:
        return item

    from autoagent.core import UserEventContext, UserEvents, UserEventSpec

    def to_user(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("done", ctx.value)

    box = Box(7)
    res = await Invocation(
        single(
            Node(
                "work",
                Operator("work", work),
                user_events=UserEvents(node_output=to_user),
            )
        ),
        input=box,
        **handlers(DecoratedSink()),
    ).run()
    assert res.state.status == "completed"
    assert res.outputs["work"] is box
    assert recorded_runtime
    assert len(recorded_user) == 1 and recorded_user[0].data is box


async def test_stream_return_annotation_resolves_independently_of_unresolved_param() -> (
    None
):
    """R2 regression (with future annotations): unresolved param does not break stream return."""

    def stream(data: UnknownInputType) -> Iterator[int]:  # noqa: F821
        return iter([data, data + 1, data + 2])

    async def _aiter(items: list[int]) -> AsyncIterator[int]:
        for item in items:
            yield item

    def astream(data: UnknownInputType) -> AsyncIterator[int]:  # noqa: F821
        return _aiter([data, data + 1])

    def entry_suspend(data: UnknownInputType) -> Suspension:  # noqa: F821
        return RuntimeAPI.current().suspend(request="go", output=data)

    def cont_stream(
        out: UnknownOut,  # noqa: F821
        resp: UnknownResp,  # noqa: F821
    ) -> Iterator[int]:
        return iter([out, resp])

    class SumReducer:
        def initial(self, ctx: UnknownStreamCtx) -> int:  # noqa: F821
            return 0

        def add(
            self,
            ctx: UnknownStreamCtx,  # noqa: F821
            state: int,
            chunk: int,
        ) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    compiler = WorkflowCompiler()

    # Sync non-generator function declaring Iterator[int] with unresolved param.
    ir_sync = compiler.compile(
        single(Node("s", Operator("s", stream), stream=Stream(SumReducer())))
    )
    assert ir_sync.node("s").is_streaming is True
    assert ir_sync.node("s").entry.stream_kind == "sync"
    assert ir_sync.node("s").contract.input == "UnknownInputType"
    assert ir_sync.node("s").contract.chunk is int
    assert ir_sync.node("s").unit_output_type is int
    assert (await Invocation(ir_sync, input=1).run()).outputs == {"s": 6}

    # Missing Stream reducer is still rejected at compile time.
    with pytest.raises(WorkflowCompileError, match="requires a Stream reducer"):
        compiler.compile(single(Node("s", Operator("s", stream))))

    # Async non-generator function declaring AsyncIterator[int] with unresolved param.
    ir_async = compiler.compile(
        single(Node("s", Operator("s", astream), stream=Stream(SumReducer())))
    )
    assert ir_async.node("s").is_streaming is True
    assert ir_async.node("s").entry.stream_kind == "async"
    assert (await Invocation(ir_async, input=5).run()).outputs == {"s": 11}

    # Streaming continuation with unresolved param annotations.
    ir_cont = compiler.compile(
        single(
            Node(
                "s",
                Operator("s", entry_suspend, continuations={"fin": cont_stream}),
                stream=Stream(SumReducer()),
            )
        )
    )
    assert ir_cont.node("s").is_streaming is True
    assert ir_cont.node("s").continuations["fin"].stream_kind == "sync"
    assert ir_cont.node("s").continuations["fin"].inputs == (
        "UnknownOut",
        "UnknownResp",
    )
    inv = Invocation(ir_cont, input=10)
    waiting = await inv.run()
    [sid] = waiting.state.suspensions
    done = await inv.resume({sid: 7})
    assert done.state.status == "completed" and done.outputs == {"s": 17}


def test_suspension_info_repr_omits_request_payload() -> None:
    """R5 regression: SuspensionInfo.request keeps repr=False."""
    from autoagent.core import SuspensionInfo

    secret = {"token": "do-not-dump-in-repr"}
    info = SuspensionInfo("sid-42", secret)
    assert info.request is secret
    assert repr(info) == "SuspensionInfo(id='sid-42')"
    assert "do-not-dump-in-repr" not in repr(info)
