"""Unit tests for functional Tool Policy, OperationResolver, and parse_arguments."""

import asyncio
import enum
import json
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from autoagent.agent.models import (
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    Model,
    TextContent,
)
from autoagent.agent.tools import (
    FunctionTool,
    OperationResolver,
    PolicyContext,
    ToolDecision,
    ToolOperation,
    ToolPolicy,
    ToolSet,
    evaluate_tool_policy,
    tool,
)


class _Mode(enum.Enum):
    READ = "read"
    WRITE = "write"


class _Target(BaseModel):
    path: str
    recursive: bool = False


class _CustomProtocolTool:
    """Plain class satisfying extended Tool Protocol without inheriting FunctionTool."""

    def __init__(
        self,
        name: str,
        *,
        policies: list[ToolPolicy] | None = None,
        operation_resolver: OperationResolver | None = None,
    ) -> None:
        self._definition = LLMToolDefinition(
            name=name,
            description=f"Custom {name}",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        self.policies: list[ToolPolicy] = list(policies or ())
        self.default_policy: ToolPolicy | None = None
        self.operation_resolver = operation_resolver
        self.parse_calls = 0

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]:
        self.parse_calls += 1
        raw = json.loads(call.arguments)
        if not isinstance(raw, dict):
            raise ValueError("Expected JSON object")  # noqa: TRY004
        return raw

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        return LLMToolResult(
            call_id=call.call_id,
            name=call.name,
            content=[TextContent(text="custom-ok")],
            is_error=False,
        )


async def test_bound_default_priority_and_replacement() -> None:
    def execute() -> str:
        return "done"

    async def ask(ctx: PolicyContext) -> ToolDecision:
        return ToolDecision(action="ask")

    action = FunctionTool(execute, default_policy=ask)
    call = LLMToolCall(call_id="c", name="execute", arguments="{}")
    assert (await evaluate_tool_policy(action, call)).action == "ask"
    action.policies.append(lambda ctx: None)
    action.default_policy = lambda ctx: ToolDecision(action="deny")
    assert (await evaluate_tool_policy(action, call)).action == "deny"
    assert (
        await evaluate_tool_policy(action, call, default_policy=ask)
    ).action == "ask"
    action.default_policy = lambda ctx: None
    with pytest.raises(ValueError, match="default_policy"):
        await evaluate_tool_policy(action, call)
    action.policies.append(lambda ctx: ToolDecision(action="allow"))
    assert (await evaluate_tool_policy(action, call)).action == "allow"
    action.policies.clear()
    action.default_policy = None
    assert (await evaluate_tool_policy(action, call)).action == "allow"


async def test_legacy_tool_and_preparsed_arguments() -> None:
    custom = _CustomProtocolTool("custom")
    del custom.default_policy
    call = LLMToolCall(call_id="c", name="custom", arguments="{}")
    assert (await evaluate_tool_policy(custom, call)).action == "allow"
    assert custom.parse_calls == 0
    args = custom.parse_arguments(call)
    seen = []

    def policy(ctx: PolicyContext) -> ToolDecision:
        seen.append(ctx.args)
        return ToolDecision(action="ask")

    def resolve(
        values: dict[str, Any], context: Mapping[str, Any]
    ) -> list[ToolOperation]:
        seen.append(values)
        return []

    custom.operation_resolver = resolve
    result = await evaluate_tool_policy(
        custom, call, default_policy=policy, parsed_args=args
    )
    assert result.action == "ask"
    assert custom.parse_calls == 1
    assert len(seen) == 2 and all(value is args for value in seen)

    def broken(ctx: PolicyContext) -> None:
        raise ValueError("policy failure")

    custom.policies = [broken]
    with pytest.raises(ValueError, match="policy failure"):
        await evaluate_tool_policy(custom, call, parsed_args=args)
    assert custom.parse_calls == 1


async def test_parse_arguments_native_values_errors_and_ainvoke_boundary() -> None:
    executed = 0

    @tool
    def manage(
        target: _Target,
        count: int,
        mode: _Mode = _Mode.READ,
    ) -> str:
        nonlocal executed
        executed += 1
        return f"{target.path}:{target.recursive}:{count}:{mode.value}"

    call = LLMToolCall(
        call_id="c1",
        name="manage",
        arguments='{"target": {"path": "/tmp/a"}, "count": "5"}',
    )
    parsed = manage.parse_arguments(call)
    assert executed == 0
    assert isinstance(parsed["target"], _Target)
    assert parsed["target"] == _Target(path="/tmp/a", recursive=False)
    assert parsed["count"] == 5 and type(parsed["count"]) is int
    assert parsed["mode"] is _Mode.READ

    # Invalid inputs raise native exceptions from parse_arguments, while ainvoke preserves error ToolResult.
    with pytest.raises(json.JSONDecodeError):
        manage.parse_arguments(
            LLMToolCall(call_id="bad_json", name="manage", arguments="{oops")
        )
    with pytest.raises(ValueError, match="expected JSON object"):
        manage.parse_arguments(
            LLMToolCall(call_id="bad_obj", name="manage", arguments="[1, 2]")
        )
    with pytest.raises(ValidationError):
        manage.parse_arguments(
            LLMToolCall(
                call_id="bad_extra",
                name="manage",
                arguments='{"target": {"path": "/a"}, "count": 1, "extra": true}',
            )
        )
    assert executed == 0

    err_res = await manage.ainvoke(
        LLMToolCall(call_id="bad_json", name="manage", arguments="{oops")
    )
    assert err_res.is_error is True
    assert isinstance(err_res.content[0], TextContent)
    assert "Invalid tool arguments JSON" in err_res.content[0].text
    assert executed == 0


async def test_tool_policy_binding_independence_dynamic_updates_and_custom_protocol() -> (
    None
):
    def shared_ask(ctx: PolicyContext) -> ToolDecision:
        return ToolDecision(action="ask", reason=f"shared:{ctx.tool.name}")

    def allow_all(ctx: PolicyContext) -> ToolDecision:
        return ToolDecision(action="allow", reason="ok")

    def fn_a(x: str) -> str:
        return x

    def fn_b(x: str) -> str:
        return x

    # Generator Iterable creates independent policy lists sharing the same function reference.
    tool_a = FunctionTool(fn_a, policies=(p for p in (shared_ask,)))
    tool_b = FunctionTool(fn_b, policies=[shared_ask])
    assert tool_a.policies is not tool_b.policies
    assert tool_a.policies[0] is tool_b.policies[0] is shared_ask

    # Mutating tool_a's policies does not affect tool_b.
    tool_a.policies.append(lambda ctx: ToolDecision(action="deny", reason="blocked-a"))
    call_a = LLMToolCall(call_id="a1", name="fn_a", arguments='{"x": "hi"}')
    call_b = LLMToolCall(call_id="b1", name="fn_b", arguments='{"x": "hi"}')
    assert (await evaluate_tool_policy(tool_a, call_a)) == ToolDecision(
        action="deny", reason="blocked-a"
    )
    assert (await evaluate_tool_policy(tool_b, call_b)) == ToolDecision(
        action="ask", reason="shared:fn_b"
    )

    # Dynamic replacement / removal / @tool post-binding takes effect on subsequent evaluations.
    tool_a.policies.remove(shared_ask)
    tool_a.policies = [allow_all]
    assert (await evaluate_tool_policy(tool_a, call_a)) == ToolDecision(
        action="allow", reason="ok"
    )

    @tool
    def decorated(path: str) -> str:
        return path

    assert decorated.policies == []
    assert decorated.default_policy is None
    assert decorated.operation_resolver is None
    decorated.operation_resolver = lambda args, ctx: [
        ToolOperation(action="file.read", resource=args["path"])
    ]
    decorated.policies.append(
        lambda ctx: ToolDecision(action="ask", reason=ctx.operations[0].resource)
    )
    dec_res = await evaluate_tool_policy(
        decorated,
        LLMToolCall(call_id="d1", name="decorated", arguments='{"path": "/etc/hosts"}'),
    )
    assert dec_res == ToolDecision(action="ask", reason="/etc/hosts")
    decorated.operation_resolver = None
    decorated.policies.clear()
    assert (
        await evaluate_tool_policy(
            decorated,
            LLMToolCall(call_id="d2", name="decorated", arguments='{"path": "/a"}'),
        )
    ) == ToolDecision(action="allow")

    # Custom Tool Protocol works with ToolSet and evaluate_tool_policy without inheriting FunctionTool.
    custom = _CustomProtocolTool("custom_op", policies=[shared_ask])
    tools = ToolSet([tool_a, custom])
    selected = tools.get("custom_op")
    assert selected is custom
    assert (
        await evaluate_tool_policy(
            selected,
            LLMToolCall(call_id="c1", name="custom_op", arguments='{"path": "/x"}'),
        )
    ) == ToolDecision(action="ask", reason="shared:custom_op")


async def test_policy_context_native_inputs_and_sync_async_resolvers() -> None:
    @tool
    def sync_files(target: _Target, mode: _Mode = _Mode.WRITE) -> str:
        return f"{target.path}:{mode.value}"

    resolver_calls = 0
    policy_calls = 0
    seen_contexts: list[PolicyContext] = []

    async def async_resolver(
        args: dict[str, Any], ctx: Mapping[str, Any]
    ) -> list[ToolOperation]:
        nonlocal resolver_calls
        resolver_calls += 1
        await asyncio.sleep(0)
        assert isinstance(args["target"], _Target)
        assert args["mode"] is _Mode.WRITE
        return [
            ToolOperation(
                action="fs.scan",
                resource=args["target"].path,
                attributes={"recursive": args["target"].recursive},
            ),
            ToolOperation(
                action="fs.write",
                resource=f"{args['target'].path}/out",
                attributes={"role": ctx["role"]},
            ),
        ]

    def inspect_policy(ctx: PolicyContext) -> ToolDecision:
        nonlocal policy_calls
        policy_calls += 1
        seen_contexts.append(ctx)
        return ToolDecision(action="allow", reason=f"ops={len(ctx.operations)}")

    sync_files.operation_resolver = async_resolver
    sync_files.policies = [inspect_policy]
    caller_context = {"role": "editor", "workspace": "/repo"}

    decision = await evaluate_tool_policy(
        sync_files,
        LLMToolCall(
            call_id="c1",
            name="sync_files",
            arguments='{"target": {"path": "/repo/docs"}}',
        ),
        context=caller_context,
    )
    assert decision == ToolDecision(action="allow", reason="ops=2")
    assert resolver_calls == 1
    assert policy_calls == 1
    ctx = seen_contexts[0]
    assert ctx.tool is sync_files.definition
    assert isinstance(ctx.args["target"], _Target)
    assert ctx.args["mode"] is _Mode.WRITE
    assert ctx.context is caller_context
    assert [op.action for op in ctx.operations] == ["fs.scan", "fs.write"]

    # Zero operations (sync resolver returning []) and None context -> empty dict {}.
    sync_files.operation_resolver = lambda args, c: []
    seen_contexts.clear()
    await evaluate_tool_policy(
        sync_files,
        LLMToolCall(
            call_id="c2",
            name="sync_files",
            arguments='{"target": {"path": "/repo/docs"}}',
        ),
    )
    assert seen_contexts[0].operations == []
    assert seen_contexts[0].context == {}

    # No resolver -> operations is empty list [].
    sync_files.operation_resolver = None
    seen_contexts.clear()
    await evaluate_tool_policy(
        sync_files,
        LLMToolCall(
            call_id="c3",
            name="sync_files",
            arguments='{"target": {"path": "/repo/docs"}}',
        ),
    )
    assert seen_contexts[0].operations == []


async def test_multi_policy_merge_priority_reasons_and_default_fallback() -> None:
    @tool
    def act(name: str) -> str:
        return name

    call = LLMToolCall(call_id="c1", name="act", arguments='{"name": "deploy"}')

    # All policies execute in order (no short-circuit after deny); deny > ask > allow;
    # only winning priority non-empty reasons are joined in binding order.
    order: list[str] = []

    def p_deny_1(ctx: PolicyContext) -> ToolDecision:
        order.append("deny1")
        return ToolDecision(action="deny", reason="first deny")

    async def p_ask(ctx: PolicyContext) -> ToolDecision:
        order.append("ask")
        await asyncio.sleep(0)
        return ToolDecision(action="ask", reason="lower ask reason")

    def p_none(ctx: PolicyContext) -> ToolDecision | None:
        order.append("none")
        return None

    async def p_deny_empty(ctx: PolicyContext) -> ToolDecision:
        order.append("deny_empty")
        return ToolDecision(action="deny", reason="")

    def p_allow(ctx: PolicyContext) -> ToolDecision:
        order.append("allow")
        return ToolDecision(action="allow", reason="lower allow reason")

    def p_deny_2(ctx: PolicyContext) -> ToolDecision:
        order.append("deny2")
        return ToolDecision(action="deny", reason="second deny")

    default_called = 0

    def strict_default(ctx: PolicyContext) -> ToolDecision:
        nonlocal default_called
        default_called += 1
        return ToolDecision(action="deny", reason="default")

    act.policies = [p_deny_1, p_ask, p_none, p_deny_empty, p_allow, p_deny_2]
    res = await evaluate_tool_policy(act, call, default_policy=strict_default)
    assert order == ["deny1", "ask", "none", "deny_empty", "allow", "deny2"]
    assert res == ToolDecision(action="deny", reason="first deny; second deny")
    assert default_called == 0

    # Winning priority with no non-empty reason yields reason=None (does not inherit lower reasons).
    act.policies = [
        lambda ctx: ToolDecision(action="ask", reason="needs approval"),
        lambda ctx: ToolDecision(action="deny", reason=None),
    ]
    assert (await evaluate_tool_policy(act, call)) == ToolDecision(
        action="deny", reason=None
    )

    # ask beats allow regardless of order; default does not compete when allow matched.
    act.policies = [
        lambda ctx: ToolDecision(action="allow", reason="ok"),
    ]
    res_allow = await evaluate_tool_policy(act, call, default_policy=strict_default)
    assert res_allow == ToolDecision(action="allow", reason="ok")
    assert default_called == 0

    act.policies = [
        lambda ctx: ToolDecision(action="allow", reason="ok"),
        lambda ctx: ToolDecision(action="ask", reason="confirm 1"),
        lambda ctx: ToolDecision(action="ask", reason="confirm 2"),
    ]
    assert (await evaluate_tool_policy(act, call)) == ToolDecision(
        action="ask", reason="confirm 1; confirm 2"
    )

    # All policies return None -> fallback to sync default, async default, or allow if None.
    act.policies = [lambda ctx: None, lambda ctx: None]
    assert (await evaluate_tool_policy(act, call)) == ToolDecision(action="allow")
    assert (
        await evaluate_tool_policy(act, call, default_policy=strict_default)
    ) == ToolDecision(action="deny", reason="default")
    assert default_called == 1

    async def async_default(ctx: PolicyContext) -> ToolDecision:
        await asyncio.sleep(0)
        return ToolDecision(action="ask", reason=f"async-default:{ctx.args['name']}")

    assert (
        await evaluate_tool_policy(act, call, default_policy=async_default)
    ) == ToolDecision(action="ask", reason="async-default:deploy")

    # Default policy returning None raises ValueError.
    with pytest.raises(ValueError, match="default_policy"):
        await evaluate_tool_policy(act, call, default_policy=lambda ctx: None)


async def test_fast_path_default_only_exceptions_cancellation_and_ainvoke_isolation() -> (
    None
):
    resolver_called = 0
    executed = 0

    def resolver(args: dict[str, Any], ctx: Mapping[str, Any]) -> list[ToolOperation]:
        nonlocal resolver_called
        resolver_called += 1
        return [ToolOperation(action="op.run", resource=str(args.get("x")))]

    custom = _CustomProtocolTool("fast_tool", operation_resolver=resolver)

    # Fast path: no bound policies and no default_policy skips parse_arguments and resolver entirely.
    bad_call = LLMToolCall(call_id="c0", name="fast_tool", arguments="{invalid-json")
    assert (await evaluate_tool_policy(custom, bad_call)) == ToolDecision(
        action="allow"
    )
    assert custom.parse_calls == 0
    assert resolver_called == 0

    # Empty policies WITH default_policy still parses args and runs resolver.
    seen: list[PolicyContext] = []

    def default_only(ctx: PolicyContext) -> ToolDecision:
        seen.append(ctx)
        return ToolDecision(action="ask", reason="default-only")

    good_call = LLMToolCall(call_id="c1", name="fast_tool", arguments='{"x": 42}')
    res = await evaluate_tool_policy(
        custom, good_call, context={"tenant": "acme"}, default_policy=default_only
    )
    assert res == ToolDecision(action="ask", reason="default-only")
    assert custom.parse_calls == 1
    assert resolver_called == 1
    assert seen[0].args == {"x": 42}
    assert seen[0].context == {"tenant": "acme"}
    assert seen[0].operations == [ToolOperation(action="op.run", resource="42")]

    # Exceptions in parse_arguments, resolver, policy, and default_policy propagate without executing tool.
    @tool
    def guarded(x: int) -> int:
        nonlocal executed
        executed += 1
        return x

    guarded.policies = [lambda ctx: ToolDecision(action="deny", reason="nope")]

    with pytest.raises(json.JSONDecodeError):
        await evaluate_tool_policy(
            guarded, LLMToolCall(call_id="e1", name="guarded", arguments="{bad")
        )

    def boom_resolver(
        args: dict[str, Any], ctx: Mapping[str, Any]
    ) -> list[ToolOperation]:
        raise RuntimeError("resolver boom")

    guarded.operation_resolver = boom_resolver
    with pytest.raises(RuntimeError, match="resolver boom"):
        await evaluate_tool_policy(
            guarded, LLMToolCall(call_id="e2", name="guarded", arguments='{"x": 1}')
        )

    guarded.operation_resolver = None

    def boom_policy(ctx: PolicyContext) -> ToolDecision:
        raise RuntimeError("policy boom")

    guarded.policies = [boom_policy]
    with pytest.raises(RuntimeError, match="policy boom"):
        await evaluate_tool_policy(
            guarded, LLMToolCall(call_id="e3", name="guarded", arguments='{"x": 1}')
        )

    guarded.policies = []

    def boom_default(ctx: PolicyContext) -> ToolDecision:
        raise RuntimeError("default boom")

    with pytest.raises(RuntimeError, match="default boom"):
        await evaluate_tool_policy(
            guarded,
            LLMToolCall(call_id="e4", name="guarded", arguments='{"x": 1}'),
            default_policy=boom_default,
        )
    assert executed == 0

    # Cancellation inside async policy propagates naturally.
    started = asyncio.Event()

    async def slow_policy(ctx: PolicyContext) -> ToolDecision:
        started.set()
        await asyncio.Future()
        return ToolDecision(action="allow")

    guarded.policies = [slow_policy]
    task = asyncio.create_task(
        evaluate_tool_policy(
            guarded,
            LLMToolCall(call_id="c_cancel", name="guarded", arguments='{"x": 1}'),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert executed == 0

    # Direct ainvoke does NOT implicitly evaluate bound policies.
    guarded.policies = [lambda ctx: ToolDecision(action="deny", reason="blocked")]
    direct_res = await guarded.ainvoke(
        LLMToolCall(call_id="c_direct", name="guarded", arguments='{"x": 7}')
    )
    assert direct_res.is_error is False
    assert direct_res.content == [TextContent(text="7")]
    assert executed == 1


def test_decision_and_operation_pydantic_json_roundtrip() -> None:
    class AuditEnvelope(Model):
        call: LLMToolCall
        decision: ToolDecision
        operations: list[ToolOperation]
        result: LLMToolResult | None = None

    envelope = AuditEnvelope(
        call=LLMToolCall(
            call_id="c1", name="write_note", arguments='{"title": "plan"}'
        ),
        decision=ToolDecision(action="ask", reason="Note modification"),
        operations=[
            ToolOperation(
                action="note.write",
                resource="plan",
                attributes={"tags": ["work", "q4"], "priority": 2, "draft": True},
            )
        ],
        result=LLMToolResult(
            call_id="c1",
            name="write_note",
            content=[TextContent(text="saved")],
            is_error=False,
        ),
    )
    raw_json = envelope.model_dump_json()
    restored = AuditEnvelope.model_validate_json(raw_json)
    assert restored == envelope
    assert isinstance(restored.decision, ToolDecision)
    assert isinstance(restored.operations[0], ToolOperation)
    assert restored.operations[0].attributes == {
        "tags": ["work", "q4"],
        "priority": 2,
        "draft": True,
    }

    # Defaults serialize and deserialize cleanly as well.
    minimal_op = ToolOperation.model_validate_json('{"action": "ping"}')
    assert minimal_op == ToolOperation(action="ping", resource=None, attributes={})
    minimal_dec = ToolDecision.model_validate_json('{"action": "allow"}')
    assert minimal_dec == ToolDecision(action="allow", reason=None)
