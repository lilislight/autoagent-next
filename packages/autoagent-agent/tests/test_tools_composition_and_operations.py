"""Tests for policy binding, ToolOperation, prepare->policy->execute composition, concurrency, and isolation."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import Annotated, Any

import pytest
from pydantic import BeforeValidator, Field

from autoagent.agent.models import (
    DataSource,
    ImageContent,
    LLMMessage,
    LLMRequest,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers import (
    OpenAIChatCompletionsAdapter,
    OpenAIResponsesAdapter,
    ProviderUnsupportedError,
)
from autoagent.agent.tools import (
    AllCondition,
    FieldCondition,
    FunctionTool,
    PreparedToolCall,
    ToolDecision,
    ToolOperation,
    ToolPolicy,
    ToolPolicyLike,
    ToolPolicyRule,
    ToolSet,
    evaluate_tool_policy,
    execute_tool_call,
    prepare_tool_call,
    tool,
)


async def test_single_preparation_reuse_with_counting_validator_and_default_factory() -> (
    None
):
    validator_count = 0
    factory_count = 0
    observed_in_policy: list[dict[str, Any]] = []
    observed_in_handler: list[tuple[int, str]] = []

    def count_int(value: Any) -> int:
        nonlocal validator_count
        validator_count += 1
        return int(value) + validator_count * 10

    def next_nonce() -> str:
        nonlocal factory_count
        factory_count += 1
        return f"nonce-{factory_count}"

    def record(
        value: Annotated[int, BeforeValidator(count_int)],
        nonce: str = Field(default_factory=next_nonce),
    ) -> dict[str, Any]:
        observed_in_handler.append((value, nonce))
        return {"value": value, "nonce": nonce}

    def inspect_policy(facts: dict[str, Any]) -> ToolDecision:
        observed_in_policy.append(dict(facts["args"]))
        # Mutating facts must NOT mutate prepared arguments or handler kwargs!
        facts["args"]["value"] = -999
        facts["args"]["nonce"] = "tampered"
        return ToolDecision(action="allow")

    t = FunctionTool(record, policy=inspect_policy)
    call = LLMToolCall(call_id="c1", name="record", arguments='{"value": "5"}')

    prepared = prepare_tool_call(t, call)
    assert prepared.is_valid
    assert validator_count == 1 and factory_count == 1
    assert prepared.arguments == {"value": 15, "nonce": "nonce-1"}

    decision = await evaluate_tool_policy(t, prepared, context={"role": "tester"})
    assert decision.action == "allow"
    assert validator_count == 1 and factory_count == 1
    assert observed_in_policy == [{"value": 15, "nonce": "nonce-1"}]

    result = await execute_tool_call(t, prepared)
    assert not result.is_error
    assert validator_count == 1 and factory_count == 1
    assert observed_in_handler == [(15, "nonce-1")]
    assert json.loads(result.content[0].text) == {"value": 15, "nonce": "nonce-1"}


async def test_dynamic_binding_decorator_override_and_sharing() -> None:
    default_deny = ToolPolicy(default="deny")
    allow_all = ToolPolicy(default="allow")

    @tool(policy=default_deny)
    def act(x: int) -> int:
        return x

    # Inherits decorator policy by default.
    t_inherited = FunctionTool(act)
    # Explicitly overrides with another policy.
    t_overridden = FunctionTool(act, policy=allow_all)
    # Explicitly unbinds policy (None) despite decorator default.
    t_unbound = FunctionTool(act, policy=None)

    call = LLMToolCall(call_id="1", name="act", arguments='{"x": 1}')
    assert (
        await evaluate_tool_policy(t_inherited, prepare_tool_call(t_inherited, call))
    ).action == "deny"
    assert (
        await evaluate_tool_policy(t_overridden, prepare_tool_call(t_overridden, call))
    ).action == "allow"
    assert (
        await evaluate_tool_policy(t_unbound, prepare_tool_call(t_unbound, call))
    ).action == "allow"

    # Rebinding on one instance does not affect another instance sharing the same ToolPolicy.
    t_shared_1 = FunctionTool(act)
    t_shared_2 = FunctionTool(act)
    t_shared_1.policy = None
    assert (
        await evaluate_tool_policy(t_shared_1, prepare_tool_call(t_shared_1, call))
    ).action == "allow"
    assert (
        await evaluate_tool_policy(t_shared_2, prepare_tool_call(t_shared_2, call))
    ).action == "deny"

    # Same Tool instance shared in two ToolSets sees binding updates in both.
    ts1 = ToolSet([t_shared_2])
    ts2 = ToolSet([t_shared_2])
    ts1["act"].policy = allow_all
    assert ts2["act"].policy is allow_all

    # Non-callable policy fails fast.
    with pytest.raises(TypeError):
        t_shared_1.policy = 123  # type: ignore[assignment]

    # Mid-evaluation policy swap uses captured reference for in-flight call, new policy next.
    seen_versions: list[str] = []

    async def slow_policy_v1(facts: dict[str, Any]) -> ToolDecision:
        seen_versions.append(f"v1:{facts['operation']['action']}")
        await asyncio.sleep(0)
        return ToolDecision(action="allow")

    def policy_v2(facts: dict[str, Any]) -> ToolDecision:
        seen_versions.append(f"v2:{facts['operation']['action']}")
        return ToolDecision(action="deny")

    def two_ops(args: dict[str, Any]) -> tuple[ToolOperation, ToolOperation]:
        return (ToolOperation(action="op.1"), ToolOperation(action="op.2"))

    t_swap = FunctionTool(act, policy=slow_policy_v1, operation_resolver=two_ops)
    prep_swap = prepare_tool_call(t_swap, call)

    async def swap_mid_flight() -> None:
        await asyncio.sleep(0)
        t_swap.policy = policy_v2

    dec_in_flight, _ = await asyncio.gather(
        evaluate_tool_policy(t_swap, prep_swap),
        swap_mid_flight(),
    )
    assert dec_in_flight.action == "allow"
    assert seen_versions == ["v1:op.1", "v1:op.2"]

    dec_next = await evaluate_tool_policy(t_swap, prep_swap)
    assert dec_next.action == "deny"
    assert seen_versions[-2:] == ["v2:op.1", "v2:op.2"]


async def test_policy_and_resolver_failures_never_allow_or_run_handler() -> None:
    handler_ran = False

    def work(x: int) -> int:
        nonlocal handler_ran
        handler_ran = True
        return x

    def broken_policy(facts: dict[str, Any]) -> ToolDecision:
        raise RuntimeError("policy engine failure")

    async def bad_return_policy(facts: dict[str, Any]) -> Any:
        return "allow"  # Not a ToolDecision!

    def broken_resolver(args: dict[str, Any]) -> list[ToolOperation]:
        raise RuntimeError("resolver boom")

    def bad_resolver(args: dict[str, Any]) -> Any:
        return [{"action": "not-a-model"}]

    call = LLMToolCall(call_id="c1", name="work", arguments='{"x": 1}')

    t1 = FunctionTool(work, policy=broken_policy)
    with pytest.raises(RuntimeError, match="policy engine failure"):
        await evaluate_tool_policy(t1, prepare_tool_call(t1, call))

    t2 = FunctionTool(work, policy=bad_return_policy)
    with pytest.raises(TypeError, match="ToolDecision"):
        await evaluate_tool_policy(t2, prepare_tool_call(t2, call))

    t3 = FunctionTool(work, policy=ToolPolicy(), operation_resolver=broken_resolver)
    with pytest.raises(RuntimeError, match="resolver boom"):
        await evaluate_tool_policy(t3, prepare_tool_call(t3, call))

    t4 = FunctionTool(work, policy=ToolPolicy(), operation_resolver=bad_resolver)
    with pytest.raises(TypeError, match="ToolOperation"):
        await evaluate_tool_policy(t4, prepare_tool_call(t4, call))

    # Invalid PreparedToolCall cannot enter evaluate_tool_policy.
    bad_call = LLMToolCall(call_id="c2", name="work", arguments='{"x": "bad"}')
    bad_prep = prepare_tool_call(t1, bad_call)
    assert not bad_prep.is_valid
    with pytest.raises(ValueError, match="argument errors"):
        await evaluate_tool_policy(t1, bad_prep)

    # Non-JSON context (e.g., service object) rejected at boundary.
    t_ok = FunctionTool(work, policy=ToolPolicy())
    with pytest.raises(TypeError, match="JSON-compatible"):
        await evaluate_tool_policy(
            t_ok, prepare_tool_call(t_ok, call), context={"service": object()}
        )

    assert not handler_ran


async def test_operations_independent_evaluation_zero_ops_and_schema_separation() -> (
    None
):
    op_schema = {
        "type": "object",
        "properties": {"action": {"type": "string"}, "resource": {"type": "string"}},
    }

    async def async_resolver(args: dict[str, Any]) -> tuple[ToolOperation, ...]:
        await asyncio.sleep(0)
        if args["mode"] == "none":
            return ()
        return (
            ToolOperation(
                action="file.read",
                resource="/outside/a",
                attributes={"scope": "external"},
            ),
            ToolOperation(
                action="file.write",
                resource="/inside/b",
                attributes={"scope": args["write_scope"]},
            ),
        )

    def sync_move(mode: str, write_scope: str = "workspace") -> str:
        return f"{mode}:{write_scope}"

    policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-external-write",
                when=AllCondition(
                    all=(
                        FieldCondition(
                            field="operation.action", op="equals", value="file.write"
                        ),
                        FieldCondition(
                            field="operation.attributes.scope",
                            op="equals",
                            value="external",
                        ),
                    )
                ),
                decision="deny",
                reason="Cannot write externally.",
            ),
            ToolPolicyRule(
                id="ask-no-op-admin",
                when=AllCondition(
                    all=(
                        FieldCondition(field="operation", op="exists", value=False),
                        FieldCondition(
                            field="context.role", op="equals", value="guest"
                        ),
                    )
                ),
                decision="ask",
                reason="Guest call without operations needs review.",
            ),
        ),
    )

    t = FunctionTool(
        sync_move,
        policy=policy,
        operation_resolver=async_resolver,
        operation_schema=op_schema,
    )

    # operation_schema stays separate from LLM parameters schema and is detached.
    assert t.operation_schema == op_schema
    assert "action" not in t.definition.parameters["properties"]
    schema_copy = t.operation_schema
    assert schema_copy is not None
    schema_copy["mutated"] = True
    assert "mutated" not in (t.operation_schema or {})

    # Read external + write workspace -> must NOT cross-combine into deny!
    c1 = LLMToolCall(
        call_id="1",
        name="sync_move",
        arguments='{"mode": "copy", "write_scope": "workspace"}',
    )
    assert (await evaluate_tool_policy(t, prepare_tool_call(t, c1))).action == "allow"

    # Read external + write external -> deny!
    c2 = LLMToolCall(
        call_id="2",
        name="sync_move",
        arguments='{"mode": "copy", "write_scope": "external"}',
    )
    dec2 = await evaluate_tool_policy(t, prepare_tool_call(t, c2))
    assert dec2.action == "deny" and dec2.reason == "Cannot write externally."

    # Zero operations still evaluates policy once with operation absent.
    c3 = LLMToolCall(call_id="3", name="sync_move", arguments='{"mode": "none"}')
    dec3 = await evaluate_tool_policy(
        t, prepare_tool_call(t, c3), context={"role": "guest"}
    )
    assert dec3.action == "ask"


async def test_concurrent_calls_have_no_prepared_state_crosstalk_and_identity_checked() -> (
    None
):
    async def slow_echo(tag: str, delay: float = 0.01) -> str:
        await asyncio.sleep(delay)
        return tag

    t = FunctionTool(
        slow_echo,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=FieldCondition(field="args.tag", op="equals", value="blocked"),
                    decision="deny",
                ),
            )
        ),
    )

    async def run_one(call_id: str, tag: str, delay: float) -> tuple[str, str | None]:
        call = LLMToolCall(
            call_id=call_id,
            name="slow_echo",
            arguments=json.dumps({"tag": tag, "delay": delay}),
        )
        prepared = prepare_tool_call(t, call)
        dec = await evaluate_tool_policy(t, prepared)
        if dec.action != "allow":
            return dec.action, None
        res = await execute_tool_call(t, prepared)
        return dec.action, res.content[0].text

    outcomes = await asyncio.gather(
        run_one("1", "alpha", 0.02),
        run_one("2", "blocked", 0.005),
        run_one("3", "beta", 0.001),
    )
    assert outcomes == [
        ("allow", "alpha"),
        ("deny", None),
        ("allow", "beta"),
    ]

    # PreparedToolCall cannot be evaluated or executed against a different Tool instance.
    t_other = FunctionTool(slow_echo)
    prep = prepare_tool_call(
        t, LLMToolCall(call_id="x", name="slow_echo", arguments='{"tag": "ok"}')
    )
    with pytest.raises(ValueError, match="does not match"):
        await evaluate_tool_policy(t_other, prep)
    with pytest.raises(ValueError, match="does not match"):
        await execute_tool_call(t_other, prep)


async def test_custom_non_function_tool_with_custom_prepare_reuses_preparation() -> (
    None
):
    """Verify future remote/MCP-style tools work without inheriting FunctionTool."""

    class RemoteQueryTool:
        def __init__(self, policy: ToolPolicyLike | None = None) -> None:
            self.policy = policy
            self.prepare_calls = 0
            self.exec_calls = 0
            self._definition = LLMToolDefinition(
                name="mcp_query",
                description="Remote query tool.",
                parameters={
                    "type": "object",
                    "properties": {"sql": {"type": "string"}},
                    "required": ["sql"],
                },
            )

        @property
        def definition(self) -> LLMToolDefinition:
            return self._definition.model_copy(deep=True)

        def prepare(self, call: LLMToolCall) -> PreparedToolCall:
            self.prepare_calls += 1
            raw = json.loads(call.arguments)
            normalized = {"sql": str(raw["sql"]).strip().upper()}
            return PreparedToolCall(
                call=call,
                tool_name=self._definition.name,
                arguments=normalized,
                _tool=self,
                _payload=normalized["sql"],
            )

        async def ainvoke_prepared(self, prepared: PreparedToolCall) -> LLMToolResult:
            self.exec_calls += 1
            return LLMToolResult(
                call_id=prepared.call.call_id,
                name=self._definition.name,
                content=(TextContent(text=f"RESULT:{prepared._payload}"),),
                is_error=False,
            )

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            prepared = self.prepare(call)
            return await self.ainvoke_prepared(prepared)

    policy = ToolPolicy(
        rules=(
            ToolPolicyRule(
                when=FieldCondition(field="args.sql", op="prefix", value="DROP "),
                decision="deny",
                reason="DROP statements blocked.",
            ),
        )
    )
    remote = RemoteQueryTool(policy=policy)
    tools = ToolSet([remote])

    # Denied call: prepared once, policy sees normalized uppercase SQL, never executes.
    p_drop = prepare_tool_call(
        tools["mcp_query"],
        LLMToolCall(
            call_id="r1", name="mcp_query", arguments='{"sql": "  drop table users "}'
        ),
    )
    dec_drop = await evaluate_tool_policy(tools["mcp_query"], p_drop)
    assert dec_drop.action == "deny"
    assert remote.prepare_calls == 1 and remote.exec_calls == 0

    # Allowed call: prepared once, reused in ainvoke_prepared!
    p_sel = prepare_tool_call(
        tools["mcp_query"],
        LLMToolCall(call_id="r2", name="mcp_query", arguments='{"sql": " select 1 "}'),
    )
    dec_sel = await evaluate_tool_policy(tools["mcp_query"], p_sel)
    assert dec_sel.action == "allow"
    res = await execute_tool_call(tools["mcp_query"], p_sel)
    assert res.content == (TextContent(text="RESULT:SELECT 1"),)
    assert remote.prepare_calls == 2 and remote.exec_calls == 1


def test_provider_tool_result_encoding_after_output_contract_migration() -> None:
    json_ok = LLMToolResult(
        call_id="c1",
        name="lookup",
        content=(TextContent(text='{"ok": true}'),),
        is_error=False,
    )
    err_res = LLMToolResult(
        call_id="c2",
        name="lookup",
        content=(TextContent(text="Tool execution failed (ValueError): bad id"),),
        is_error=True,
    )
    empty_res = LLMToolResult(call_id="c3", name="noop", content=(), is_error=False)
    mm_res = LLMToolResult(
        call_id="c4",
        name="render",
        content=(
            TextContent(text="rendered"),
            ImageContent(source=DataSource(data="QUJD", mime_type="image/png")),
        ),
        is_error=False,
    )

    text_req = LLMRequest(
        model="gpt-5",
        input=(
            LLMMessage(role="user", content=(TextContent(text="hi"),)),
            LLMToolCall(call_id="c1", name="lookup", arguments="{}"),
            LLMToolCall(call_id="c2", name="lookup", arguments="{}"),
            LLMToolCall(call_id="c3", name="noop", arguments="{}"),
            json_ok,
            err_res,
            empty_res,
        ),
    )

    chat_body = (
        OpenAIChatCompletionsAdapter().build_request(text_req, stream=False).json_body
    )
    resp_body = OpenAIResponsesAdapter().build_request(text_req, stream=False).json_body
    assert chat_body is not None and resp_body is not None

    chat_tools = [m for m in chat_body["messages"] if m["role"] == "tool"]
    assert chat_tools == [
        {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": "Tool execution failed (ValueError): bad id",
        },
        {"role": "tool", "tool_call_id": "c3", "content": ""},
    ]

    resp_tools = [
        i for i in resp_body["input"] if i.get("type") == "function_call_output"
    ]
    assert resp_tools == [
        {"type": "function_call_output", "call_id": "c1", "output": '{"ok": true}'},
        {
            "type": "function_call_output",
            "call_id": "c2",
            "output": "Tool execution failed (ValueError): bad id",
        },
        {"type": "function_call_output", "call_id": "c3", "output": ""},
    ]

    # Multimodal tool result: supported by Responses, cleanly rejected by Chat Completions.
    mm_req = LLMRequest(
        model="gpt-5",
        input=(
            LLMMessage(role="user", content=(TextContent(text="draw"),)),
            LLMToolCall(call_id="c4", name="render", arguments="{}"),
            mm_res,
        ),
    )
    mm_resp_body = (
        OpenAIResponsesAdapter().build_request(mm_req, stream=False).json_body
    )
    assert mm_resp_body is not None
    mm_out = next(
        i for i in mm_resp_body["input"] if i.get("type") == "function_call_output"
    )
    assert mm_out["call_id"] == "c4"
    assert isinstance(mm_out["output"], list) and len(mm_out["output"]) == 2

    with pytest.raises(ProviderUnsupportedError):
        OpenAIChatCompletionsAdapter().build_request(mm_req, stream=False)


def test_import_isolation_across_agent_models_and_tools() -> None:
    checks = [
        (
            "import sys, autoagent.agent; "
            "assert 'httpx' not in sys.modules; "
            "assert 'autoagent.agent.tools' not in sys.modules; "
            "assert 'autoagent.core' not in sys.modules"
        ),
        (
            "import sys, autoagent.agent.models; "
            "assert 'httpx' not in sys.modules; "
            "assert 'autoagent.agent.tools' not in sys.modules; "
            "assert 'autoagent.core' not in sys.modules"
        ),
        (
            "import sys, autoagent.agent.tools; "
            "assert 'httpx' not in sys.modules; "
            "assert 'autoagent.core' not in sys.modules"
        ),
    ]
    for code in checks:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Isolation check failed:\n{proc.stderr}"
