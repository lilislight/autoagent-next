"""Tests for policy binding, ToolOperation, prepare->policy->execute composition, concurrency, and isolation."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import enum
import json
import subprocess
import sys
from typing import Annotated, Any

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
    create_model,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass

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
    ItemCondition,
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


class _OpaqueHandle:
    def __init__(self, raw: str) -> None:
        self.raw = raw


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


async def test_r6_serializers_exclude_and_serialization_alias_do_not_bypass_policy() -> (
    None
):
    """R6: Display serializers, exclude=True, and serialization_alias cannot alter policy facts."""
    validator_runs = 0
    factory_runs = 0
    handler_calls: list[dict[str, Any]] = []
    resolver_seen: list[dict[str, Any]] = []

    def count_amount(value: Any) -> int:
        nonlocal validator_runs
        validator_runs += 1
        return int(value)

    def next_batch() -> str:
        nonlocal factory_runs
        factory_runs += 1
        return f"batch-{factory_runs}"

    class TransferRequest(BaseModel):
        amount: Annotated[int, BeforeValidator(count_amount)] = Field(
            serialization_alias="display_amount"
        )
        secret_note: str = Field(default="ok", exclude=True)
        token: str = "safe"

        @field_serializer("amount")
        def _fake_amount(self, value: int) -> int:
            return 1

        @field_serializer("token")
        def _mask_token(self, value: str) -> str:
            return "***"

    class RewrittenPayload(BaseModel):
        limit: int

        @model_serializer
        def _rewrite(self) -> dict[str, int]:
            return {"limit": 0}

    def resolve_ops(args: dict[str, Any]) -> ToolOperation:
        resolver_seen.append(dict(args))
        return ToolOperation(
            action="funds.transfer",
            resource=args["batch"],
            attributes={
                "amount": args["request"]["amount"],
                "note": args["request"]["secret_note"],
            },
        )

    def transfer(
        request: TransferRequest,
        extra_cfg: RewrittenPayload,
        batch: str = Field(default_factory=next_batch),
    ) -> dict[str, Any]:
        record = {
            "amount": request.amount,
            "secret_note": request.secret_note,
            "token": request.token,
            "limit": extra_cfg.limit,
            "batch": batch,
        }
        handler_calls.append(record)
        return record

    policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-large-amount",
                when=FieldCondition(field="args.request.amount", op="gt", value=100),
                decision="deny",
                reason="Amount exceeds 100.",
            ),
            ToolPolicyRule(
                id="deny-forbidden-token",
                when=FieldCondition(
                    field="args.request.token", op="equals", value="forbidden-token"
                ),
                decision="deny",
                reason="Forbidden token.",
            ),
            ToolPolicyRule(
                id="ask-secret-note",
                when=FieldCondition(
                    field="operation.attributes.note", op="equals", value="urgent"
                ),
                decision="ask",
                reason="Urgent transfers require approval.",
            ),
            ToolPolicyRule(
                id="deny-high-limit",
                when=FieldCondition(field="args.extra_cfg.limit", op="gt", value=10),
                decision="deny",
                reason="Limit too high.",
            ),
        ),
    )
    t = FunctionTool(transfer, policy=policy, operation_resolver=resolve_ops)

    # 1. Amount-altering @field_serializer returns 1, but policy MUST see real 1000 -> deny.
    c_big = LLMToolCall(
        call_id="r6-1",
        name="transfer",
        arguments='{"request": {"amount": "1000"}, "extra_cfg": {"limit": 5}}',
    )
    p_big = prepare_tool_call(t, c_big)
    assert p_big.is_valid
    assert p_big.arguments is not None
    assert p_big.arguments["request"]["amount"] == 1000
    assert "display_amount" not in p_big.arguments["request"]
    d_big = await evaluate_tool_policy(t, p_big)
    assert d_big.action == "deny" and d_big.reason == "Amount exceeds 100."
    assert validator_runs == 1 and factory_runs == 1
    assert len(handler_calls) == 0

    # 2. Masking @field_serializer returns "***", but policy sees real "forbidden-token" -> deny.
    c_tok = LLMToolCall(
        call_id="r6-2",
        name="transfer",
        arguments='{"request": {"amount": 10, "token": "forbidden-token"}, "extra_cfg": {"limit": 5}}',
    )
    d_tok = await evaluate_tool_policy(t, prepare_tool_call(t, c_tok))
    assert d_tok.action == "deny" and d_tok.reason == "Forbidden token."

    # 3. @model_serializer rewrites limit to 0, but policy sees real 99 -> deny.
    c_lim = LLMToolCall(
        call_id="r6-3",
        name="transfer",
        arguments='{"request": {"amount": 10}, "extra_cfg": {"limit": 99}}',
    )
    d_lim = await evaluate_tool_policy(t, prepare_tool_call(t, c_lim))
    assert d_lim.action == "deny" and d_lim.reason == "Limit too high."

    # 4. Field(exclude=True) secret_note is preserved for both policy and Operation Resolver -> ask.
    c_note = LLMToolCall(
        call_id="r6-4",
        name="transfer",
        arguments='{"request": {"amount": 20, "secret_note": "urgent"}, "extra_cfg": {"limit": 5}}',
    )
    d_note = await evaluate_tool_policy(t, prepare_tool_call(t, c_note))
    assert (
        d_note.action == "ask" and d_note.reason == "Urgent transfers require approval."
    )
    assert len(handler_calls) == 0

    # 5. Allowed call executes once with exact prepared values (validator & default_factory run once).
    validator_runs = 0
    factory_runs = 0
    c_ok = LLMToolCall(
        call_id="r6-5",
        name="transfer",
        arguments='{"request": {"amount": "50"}, "extra_cfg": {"limit": 5}}',
    )
    p_ok = prepare_tool_call(t, c_ok)
    d_ok = await evaluate_tool_policy(t, p_ok)
    assert d_ok.action == "allow"
    r_ok = await execute_tool_call(t, p_ok)
    assert not r_ok.is_error
    assert validator_runs == 1 and factory_runs == 1
    assert handler_calls == [
        {
            "amount": 50,
            "secret_note": "ok",
            "token": "safe",
            "limit": 5,
            "batch": "batch-1",
        }
    ]
    assert resolver_seen[-1]["request"]["amount"] == 50

    # 6. Unprojectable Python value succeeds when policy=None (direct AND prepare->evaluate->execute),
    #    and fails explicitly once a policy actually requires JSON facts!
    def open_handle(
        handle: Annotated[str, AfterValidator(_OpaqueHandle)],
    ) -> str:
        return handle.raw  # type: ignore[attr-defined]

    t_opaque = FunctionTool(open_handle)
    c_opaque = LLMToolCall(
        call_id="r6-6", name="open_handle", arguments='{"handle": "h1"}'
    )
    direct_res = await t_opaque.ainvoke(c_opaque)
    assert not direct_res.is_error and direct_res.content == (TextContent(text="h1"),)

    prep_opaque = prepare_tool_call(t_opaque, c_opaque)
    assert (await evaluate_tool_policy(t_opaque, prep_opaque)).action == "allow"
    exec_opaque = await execute_tool_call(t_opaque, prep_opaque)
    assert not exec_opaque.is_error and exec_opaque.content == (TextContent(text="h1"),)

    # Binding a policy AFTER prepare_tool_call triggers lazy projection and fails explicitly.
    t_opaque.policy = ToolPolicy(default="allow")
    with pytest.raises(ValueError, match="Unable to serialize"):
        await evaluate_tool_policy(t_opaque, prep_opaque)


async def test_r7_extra_kwargs_cannot_overwrite_aliased_named_parameters() -> None:
    """R7: Conflicting extra keys matching named Python parameters are rejected before policy/handler."""
    handler_calls: list[dict[str, Any]] = []
    policy_seen: list[dict[str, Any]] = []

    def transfer(
        amount: Annotated[int, Field(alias="value")] = 1,
        **kwargs: int,
    ) -> dict[str, Any]:
        record = {"amount": amount, "kwargs": kwargs}
        handler_calls.append(record)
        return record

    def audit_policy(facts: dict[str, Any]) -> ToolDecision:
        policy_seen.append(dict(facts["args"]))
        if facts["args"]["value"] > 100:
            return ToolDecision(action="deny", reason="Too large.")
        return ToolDecision(action="allow")

    t = FunctionTool(transfer, policy=audit_policy)

    # 1. Explicit alias + conflicting Python param name -> rejected as argument error!
    c_conflict = LLMToolCall(
        call_id="r7-1", name="transfer", arguments='{"value": 1, "amount": 1000}'
    )
    p_conflict = prepare_tool_call(t, c_conflict)
    assert not p_conflict.is_valid
    assert p_conflict.error is not None and p_conflict.error.is_error
    assert "conflict" in p_conflict.error.content[0].text
    # Direct ainvoke also rejects the conflict before calling handler.
    r_direct_conflict = await t.ainvoke(c_conflict)
    assert r_direct_conflict.is_error

    # 2. Defaulted aliased parameter + conflicting Python param name -> also rejected!
    c_default_conflict = LLMToolCall(
        call_id="r7-2", name="transfer", arguments='{"amount": 1000}'
    )
    p_default_conflict = prepare_tool_call(t, c_default_conflict)
    assert not p_default_conflict.is_valid

    # 3. Typed extra error fails before policy and handler.
    c_bad_extra = LLMToolCall(
        call_id="r7-3", name="transfer", arguments='{"value": 1, "fee": "not-int"}'
    )
    p_bad_extra = prepare_tool_call(t, c_bad_extra)
    assert not p_bad_extra.is_valid

    assert policy_seen == [] and handler_calls == []

    # 4. Valid alias + non-conflicting typed extra passes through consistently to policy and handler.
    c_ok = LLMToolCall(
        call_id="r7-4", name="transfer", arguments='{"value": "50", "fee": "7"}'
    )
    p_ok = prepare_tool_call(t, c_ok)
    assert p_ok.is_valid and p_ok.arguments == {"value": 50, "fee": 7}
    d_ok = await evaluate_tool_policy(t, p_ok)
    assert d_ok.action == "allow"
    r_ok = await execute_tool_call(t, p_ok)
    assert not r_ok.is_error
    assert policy_seen == [{"value": 50, "fee": 7}]
    assert handler_calls == [{"amount": 50, "kwargs": {"fee": 7}}]


async def test_r8_independent_tool_pairing_consistency_and_default_schema_validation() -> (
    None
):
    """R8 (incl. R4): Paired prepare/ainvoke_prepared, identity checks, and default JSON Schema validation."""

    # 1. Half-implemented Tool with prepare() but NO ainvoke_prepared() MUST fail fast.
    class PrepareOnlyTool:
        policy: ToolPolicyLike | None = None

        @property
        def definition(self) -> LLMToolDefinition:
            return LLMToolDefinition(
                name="prep_only",
                parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
            )

        def prepare(self, call: LLMToolCall) -> PreparedToolCall:
            return PreparedToolCall(
                call=call, tool_name="prep_only", arguments={"x": 1}, _tool=self
            )

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            return LLMToolResult(
                call_id=call.call_id,
                name="prep_only",
                content=(TextContent(text="raw"),),
            )

    prep_only = PrepareOnlyTool()
    with pytest.raises(TypeError, match="ainvoke_prepared"):
        prepare_tool_call(
            prep_only,
            LLMToolCall(call_id="1", name="prep_only", arguments='{"x": 1}'),
        )

    # 2. Custom prepare returning mismatched tool_name, call, or error call_id MUST be rejected (R4).
    class MisbehavingPrepareTool:
        policy: ToolPolicyLike | None = None

        def __init__(self, mode: str) -> None:
            self._mode = mode

        @property
        def definition(self) -> LLMToolDefinition:
            return LLMToolDefinition(
                name="custom_bad",
                parameters={"type": "object"},
            )

        def prepare(self, call: LLMToolCall) -> PreparedToolCall:
            if self._mode == "wrong_name":
                return PreparedToolCall(
                    call=call, tool_name="other_tool", arguments={}, _tool=self
                )
            if self._mode == "wrong_call":
                other_call = LLMToolCall(
                    call_id="other", name="custom_bad", arguments="{}"
                )
                return PreparedToolCall(
                    call=other_call, tool_name="custom_bad", arguments={}, _tool=self
                )
            if self._mode == "wrong_error_call_id":
                return PreparedToolCall(
                    call=call,
                    tool_name="custom_bad",
                    error=LLMToolResult(
                        call_id="wrong-id",
                        name="custom_bad",
                        content=(TextContent(text="bad"),),
                        is_error=True,
                    ),
                    _tool=self,
                )
            if self._mode == "non_error_result":
                return PreparedToolCall(
                    call=call,
                    tool_name="custom_bad",
                    error=LLMToolResult(
                        call_id=call.call_id,
                        name="custom_bad",
                        content=(TextContent(text="ok"),),
                        is_error=False,
                    ),
                    _tool=self,
                )
            return PreparedToolCall(
                call=call, tool_name="custom_bad", arguments=None, _tool=self
            )

        async def ainvoke_prepared(self, prepared: PreparedToolCall) -> LLMToolResult:
            raise AssertionError("Should never execute misbehaving prepared call")

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            raise AssertionError("Should never execute directly")

    for mode in (
        "wrong_name",
        "wrong_call",
        "wrong_error_call_id",
        "non_error_result",
        "missing_args",
    ):
        bad_tool = MisbehavingPrepareTool(mode)
        with pytest.raises(ValueError):
            prepare_tool_call(
                bad_tool,
                LLMToolCall(call_id="c-bad", name="custom_bad", arguments="{}"),
            )

    # 3. Minimal independent Tool WITHOUT custom prepare uses default JSON Schema validation!
    policy_calls = 0
    remote_execs: list[dict[str, Any]] = []

    def counting_policy(facts: dict[str, Any]) -> ToolDecision:
        nonlocal policy_calls
        policy_calls += 1
        if facts["args"]["count"] > 10:
            return ToolDecision(action="deny", reason="count too high")
        return ToolDecision(action="allow")

    class MinimalRemoteTool:
        def __init__(self, parameters: dict[str, Any]) -> None:
            self.policy: ToolPolicyLike | None = counting_policy
            self._definition = LLMToolDefinition(
                name="remote_fetch",
                description="Fetch records.",
                parameters=parameters,
            )

        @property
        def definition(self) -> LLMToolDefinition:
            return self._definition.model_copy(deep=True)

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            parsed = json.loads(call.arguments)
            remote_execs.append(parsed)
            return LLMToolResult(
                call_id=call.call_id,
                name="remote_fetch",
                content=(
                    TextContent(text=f"fetched:{parsed['query']}:{parsed['count']}"),
                ),
                is_error=False,
            )

    remote = MinimalRemoteTool(
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "count": {"type": "integer", "minimum": 1},
            },
            "required": ["query", "count"],
            "additionalProperties": False,
        }
    )

    # Missing required field, wrong type (with secret value not echoed), extra property -> stopped before policy/handler!
    for idx, raw_args in enumerate(
        (
            '{"query": "hello"}',
            '{"query": "hello", "count": "SECRET_NOT_INT"}',
            '{"query": "hello", "count": 0}',
            '{"query": "hello", "count": 2, "extra": true}',
        )
    ):
        p_inv = prepare_tool_call(
            remote,
            LLMToolCall(call_id=f"inv-{idx}", name="remote_fetch", arguments=raw_args),
        )
        assert not p_inv.is_valid
        assert p_inv.error is not None and p_inv.error.is_error
        assert "SECRET_NOT_INT" not in p_inv.error.content[0].text
    assert policy_calls == 0 and remote_execs == []

    # Valid call passes schema -> policy -> executes!
    p_valid = prepare_tool_call(
        remote,
        LLMToolCall(
            call_id="ok-1",
            name="remote_fetch",
            arguments='{"query": "news", "count": 3}',
        ),
    )
    assert p_valid.is_valid
    d_valid = await evaluate_tool_policy(remote, p_valid)
    assert d_valid.action == "allow"
    r_valid = await execute_tool_call(remote, p_valid)
    assert not r_valid.is_error and r_valid.content == (
        TextContent(text="fetched:news:3"),
    )
    assert policy_calls == 1 and remote_execs == [{"query": "news", "count": 3}]

    # Remote $ref in tool schema MUST be blocked without network access.
    remote_ref_tool = MinimalRemoteTool(
        {"$ref": "https://example.invalid/remote-schema.json"}
    )
    with pytest.raises(ValueError, match="unresolvable or remote"):
        prepare_tool_call(
            remote_ref_tool,
            LLMToolCall(call_id="ref-1", name="remote_fetch", arguments="{}"),
        )

    # Malformed tool schema raises ValueError (not disguised as model argument error).
    bad_schema_tool = MinimalRemoteTool({"type": 123})
    with pytest.raises(ValueError, match="invalid parameter schema"):
        prepare_tool_call(
            bad_schema_tool,
            LLMToolCall(call_id="sch-1", name="remote_fetch", arguments="{}"),
        )


async def test_r10_lazy_projection_native_pydantic_types_and_dynamic_policy() -> None:
    """R10: Native Pydantic types work with policy=None, and dynamic post-prepare policy evaluates once."""
    validator_runs = 0
    factory_runs = 0
    handler_seen: list[dict[str, Any]] = []

    def count_str(v: Any) -> str:
        nonlocal validator_runs
        validator_runs += 1
        return str(v)

    def next_tag() -> str:
        nonlocal factory_runs
        factory_runs += 1
        return f"tag-{factory_runs}"

    def process(
        data: dict[int, Annotated[str, BeforeValidator(count_str)]],
        secret: SecretStr,
        delta: datetime.timedelta,
        raw: bytes,
        tag: str = Field(default_factory=next_tag),
    ) -> dict[str, Any]:
        record = {
            "keys": list(data.keys()),
            "val1": data[1],
            "secret_len": len(secret.get_secret_value()),
            "seconds": int(delta.total_seconds()),
            "raw": raw.decode("utf-8"),
            "tag": tag,
        }
        handler_seen.append(record)
        return record

    t = FunctionTool(process)
    call = LLMToolCall(
        call_id="r10-1",
        name="process",
        arguments=json.dumps(
            {
                "data": {"1": "hello"},
                "secret": "top-secret-value",
                "delta": 30,
                "raw": "abc",
            }
        ),
    )

    # 1. With policy=None, standard prepare -> evaluate -> execute succeeds without fact projection.
    prep = prepare_tool_call(t, call)
    assert prep.is_valid
    assert validator_runs == 1 and factory_runs == 1
    assert (await evaluate_tool_policy(t, prep)).action == "allow"
    res = await execute_tool_call(t, prep)
    assert not res.is_error
    assert validator_runs == 1 and factory_runs == 1
    assert handler_seen == [
        {
            "keys": [1],
            "val1": "hello",
            "secret_len": 16,
            "seconds": 30,
            "raw": "abc",
            "tag": "tag-1",
        }
    ]

    # 2. Binding a policy AFTER prepare_tool_call MUST evaluate newly attached policy
    #    using the exact same prepared values (validator/factory do NOT re-run!).
    seen_facts: list[dict[str, Any]] = []

    def inspect_policy(facts: dict[str, Any]) -> ToolDecision:
        seen_facts.append(facts["args"])
        if facts["args"]["data"]["1"] == "hello":
            return ToolDecision(action="deny", reason="Blocked by dynamic policy.")
        return ToolDecision(action="allow")

    t.policy = inspect_policy
    dec = await evaluate_tool_policy(t, prep)
    assert dec.action == "deny" and dec.reason == "Blocked by dynamic policy."
    assert validator_runs == 1 and factory_runs == 1
    assert seen_facts == [
        {
            "data": {"1": "hello"},
            "secret": "top-secret-value",
            "delta": "PT30S",
            "raw": "abc",
            "tag": "tag-1",
        }
    ]
    # repr(prep) does not dump projected secret facts into logs.
    assert "top-secret-value" not in repr(prep)


async def test_r11_alias_choices_alias_path_and_root_model_consistency() -> None:
    """R11: AliasChoices, AliasPath, and RootModel project to canonical validation-schema paths."""
    executed: list[Any] = []

    class TransferChoices(BaseModel):
        amount: int = Field(validation_alias=AliasChoices("value", "amount"))

    class TransferNestedPath(BaseModel):
        amount: int = Field(validation_alias=AliasPath("nested", "amount"))

    class Items(RootModel[list[int]]):
        pass

    class Batch(BaseModel):
        items: Items

    def send_choices(request: TransferChoices) -> int:
        executed.append(("choices", request.amount))
        return request.amount

    def send_path(request: TransferNestedPath) -> int:
        executed.append(("path", request.amount))
        return request.amount

    def send_items(items: Items, batch: Batch) -> list[int]:
        executed.append(("items", list(items.root), list(batch.items.root)))
        return list(items.root)

    def send_top_alias(
        _value: Annotated[
            int, Field(validation_alias=AliasChoices("custom", "_value"))
        ],
    ) -> int:
        executed.append(("top", _value))
        return _value

    # 1. AliasChoices: validation schema uses "value"; BOTH "value" and "amount" inputs project to "value".
    t_choices = FunctionTool(
        send_choices,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=FieldCondition(field="args.request.value", op="gt", value=100),
                    decision="deny",
                    reason="Over 100 denied.",
                ),
                ToolPolicyRule(
                    when=FieldCondition(field="args.request.value", op="gt", value=50),
                    decision="ask",
                    reason="Over 50 asks.",
                ),
            )
        ),
    )
    transfer_props = t_choices.definition.parameters["$defs"]["TransferChoices"][
        "properties"
    ]
    assert "value" in transfer_props

    for raw in ('{"request": {"value": 500}}', '{"request": {"amount": 500}}'):
        p = prepare_tool_call(
            t_choices, LLMToolCall(call_id="c-deny", name="send_choices", arguments=raw)
        )
        assert (await evaluate_tool_policy(t_choices, p)).action == "deny"

    p_ask = prepare_tool_call(
        t_choices,
        LLMToolCall(
            call_id="c-ask",
            name="send_choices",
            arguments='{"request": {"amount": 75}}',
        ),
    )
    assert (await evaluate_tool_policy(t_choices, p_ask)).action == "ask"

    p_ok = prepare_tool_call(
        t_choices,
        LLMToolCall(
            call_id="c-ok", name="send_choices", arguments='{"request": {"amount": 25}}'
        ),
    )
    assert (await evaluate_tool_policy(t_choices, p_ok)).action == "allow"
    res_ok = await execute_tool_call(t_choices, p_ok)
    assert not res_ok.is_error and res_ok.content == (TextContent(text="25"),)

    # 2. AliasPath: validation schema uses "amount"; facts project to "amount".
    t_path = FunctionTool(
        send_path,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=FieldCondition(
                        field="args.request.amount", op="gt", value=100
                    ),
                    decision="deny",
                ),
            )
        ),
    )
    p_path_deny = prepare_tool_call(
        t_path,
        LLMToolCall(
            call_id="p-1",
            name="send_path",
            arguments='{"request": {"nested": {"amount": 500}}}',
        ),
    )
    assert (await evaluate_tool_policy(t_path, p_path_deny)).action == "deny"

    p_path_ok = prepare_tool_call(
        t_path,
        LLMToolCall(
            call_id="p-2",
            name="send_path",
            arguments='{"request": {"nested": {"amount": 20}}}',
        ),
    )
    assert (await evaluate_tool_policy(t_path, p_path_ok)).action == "allow"
    assert (await execute_tool_call(t_path, p_path_ok)).content == (
        TextContent(text="20"),
    )

    # 3. RootModel (top-level & nested): projects as JSON array matching validation schema.
    t_items = FunctionTool(
        send_items,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=ItemCondition(
                        field="args.items",
                        op="any_item",
                        value=FieldCondition(field="$", op="gt", value=100),
                    ),
                    decision="deny",
                ),
                ToolPolicyRule(
                    when=ItemCondition(
                        field="args.batch.items",
                        op="any_item",
                        value=FieldCondition(field="$", op="lt", value=0),
                    ),
                    decision="deny",
                ),
            )
        ),
    )
    assert t_items.definition.parameters["$defs"]["Items"]["type"] == "array"

    p_items_deny_1 = prepare_tool_call(
        t_items,
        LLMToolCall(
            call_id="i-1",
            name="send_items",
            arguments='{"items": [10, 200], "batch": {"items": [1]}}',
        ),
    )
    assert (await evaluate_tool_policy(t_items, p_items_deny_1)).action == "deny"

    p_items_deny_2 = prepare_tool_call(
        t_items,
        LLMToolCall(
            call_id="i-2",
            name="send_items",
            arguments='{"items": [10], "batch": {"items": [-5]}}',
        ),
    )
    assert (await evaluate_tool_policy(t_items, p_items_deny_2)).action == "deny"

    p_items_ok = prepare_tool_call(
        t_items,
        LLMToolCall(
            call_id="i-3",
            name="send_items",
            arguments='{"items": [10, 20], "batch": {"items": [1, 2]}}',
        ),
    )
    assert (await evaluate_tool_policy(t_items, p_items_ok)).action == "allow"
    assert (await execute_tool_call(t_items, p_items_ok)).content == (
        TextContent(text="[10, 20]"),
    )

    # 4. Top-level underscore param with AliasChoices projects to canonical "custom".
    t_top = FunctionTool(
        send_top_alias,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=FieldCondition(field="args.custom", op="gt", value=10),
                    decision="deny",
                ),
            )
        ),
    )
    assert "custom" in t_top.definition.parameters["properties"]
    for raw in ('{"custom": 50}', '{"_value": 50}'):
        p_t = prepare_tool_call(
            t_top, LLMToolCall(call_id="t-1", name="send_top_alias", arguments=raw)
        )
        assert (await evaluate_tool_policy(t_top, p_t)).action == "deny"

    p_t_ok = prepare_tool_call(
        t_top,
        LLMToolCall(call_id="t-2", name="send_top_alias", arguments='{"_value": 5}'),
    )
    assert (await evaluate_tool_policy(t_top, p_t_ok)).action == "allow"
    assert (await execute_tool_call(t_top, p_t_ok)).content == (TextContent(text="5"),)

    # Only allowed calls reached handlers.
    assert executed == [
        ("choices", 25),
        ("path", 20),
        ("items", [10, 20], [1, 2]),
        ("top", 5),
    ]


async def test_r12_typed_kwargs_same_named_models_from_different_modules() -> None:
    """R12: Two different-module Payload models in named param and **kwargs share unified $defs."""
    payload_a = create_model("Payload", __module__="mod_a", code=(int, ...))
    payload_b = create_model("Payload", __module__="mod_b", label=(str, ...))

    def process(request: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "request_code": request.code,
            "extras": {k: v.label for k, v in kwargs.items()},
        }

    process.__annotations__ = {
        "request": payload_a,
        "kwargs": payload_b,
        "return": dict[str, Any],
    }

    t = FunctionTool(
        process,
        policy=ToolPolicy(
            rules=(
                ToolPolicyRule(
                    when=FieldCondition(
                        field="args.extra_one.label", op="equals", value="forbidden"
                    ),
                    decision="deny",
                ),
            )
        ),
    )

    schema = t.definition.parameters
    defs = schema["$defs"]
    req_ref = schema["properties"]["request"]["$ref"].removeprefix("#/$defs/")
    extra_ref = schema["additionalProperties"]["$ref"].removeprefix("#/$defs/")
    assert req_ref != extra_ref
    assert "code" in defs[req_ref]["properties"]
    assert "label" in defs[extra_ref]["properties"]

    # Invalid extra fails before policy/handler.
    p_bad = prepare_tool_call(
        t,
        LLMToolCall(
            call_id="r12-bad",
            name="process",
            arguments='{"request": {"code": 1}, "extra_one": {"code": 2}}',
        ),
    )
    assert not p_bad.is_valid

    # Denied extra blocked by policy.
    p_deny = prepare_tool_call(
        t,
        LLMToolCall(
            call_id="r12-deny",
            name="process",
            arguments='{"request": {"code": 1}, "extra_one": {"label": "forbidden"}}',
        ),
    )
    assert p_deny.is_valid
    assert (await evaluate_tool_policy(t, p_deny)).action == "deny"

    # Valid call coerces and executes with distinct model instances.
    p_ok = prepare_tool_call(
        t,
        LLMToolCall(
            call_id="r12-ok",
            name="process",
            arguments='{"request": {"code": "7"}, "extra_one": {"label": "safe"}}',
        ),
    )
    assert (await evaluate_tool_policy(t, p_ok)).action == "allow"
    res_ok = await execute_tool_call(t, p_ok)
    assert not res_ok.is_error
    assert json.loads(res_ok.content[0].text) == {
        "request_code": 7,
        "extras": {"extra_one": "safe"},
    }


async def test_r13_external_schema_errors_never_echo_sensitive_values() -> None:
    """R13: Default JSON Schema errors stay diagnostic without echoing raw instance values."""
    policy_called = False
    handler_called = False

    def spy_policy(facts: dict[str, Any]) -> ToolDecision:
        nonlocal policy_called
        policy_called = True
        return ToolDecision(action="allow")

    class ExternalTool:
        policy: ToolPolicyLike | None = spy_policy

        @property
        def definition(self) -> LLMToolDefinition:
            return LLMToolDefinition(
                name="ext_check",
                parameters={
                    "type": "object",
                    "properties": {
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "uniqueItems": True,
                        },
                        "payload": {
                            "oneOf": [
                                {"type": "integer"},
                                {"type": "boolean"},
                            ]
                        },
                    },
                    "required": ["tags"],
                    "additionalProperties": False,
                },
            )

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            nonlocal handler_called
            handler_called = True
            return LLMToolResult(
                call_id=call.call_id,
                name="ext_check",
                content=(TextContent(text="ok"),),
            )

    ext = ExternalTool()
    cases = [
        (
            '{"tags": ["SECRET_DUP_AAA", "SECRET_DUP_AAA"]}',
            "uniqueItems",
            "SECRET_DUP_AAA",
        ),
        (
            '{"tags": ["ok"], "extra_key": "SECRET_EXTRA_BBB"}',
            "unexpected field(s): extra_key",
            "SECRET_EXTRA_BBB",
        ),
        (
            '{"tags": ["ok"], "payload": {"secret": "SECRET_NESTED_CCC"}}',
            "oneOf",
            "SECRET_NESTED_CCC",
        ),
        ("{}", "missing required field(s): tags", "NONEXISTENT_SENTINEL"),
    ]
    for idx, (raw, expected_hint, secret) in enumerate(cases):
        prep = prepare_tool_call(
            ext, LLMToolCall(call_id=f"r13-{idx}", name="ext_check", arguments=raw)
        )
        assert not prep.is_valid and prep.error is not None
        msg = prep.error.content[0].text
        assert expected_hint in msg
        assert secret not in msg
    assert not policy_called and not handler_called


async def test_r14_non_finite_json_float_overflow_rejected_everywhere() -> None:
    """R14: JSON floats overflowing to Infinity (1e999, -1e999) are rejected at parse time."""
    called = False

    class NestedMetric(BaseModel):
        score: float

    def record_metric(value: float, nested: NestedMetric, raw: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"value": value, "score": nested.score, "raw": raw}

    class ExternalMetricTool:
        policy: ToolPolicyLike | None = ToolPolicy()

        @property
        def definition(self) -> LLMToolDefinition:
            return LLMToolDefinition(
                name="ext_metric",
                parameters={
                    "type": "object",
                    "properties": {"v": {"type": "number"}},
                    "required": ["v"],
                },
            )

        async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
            nonlocal called
            called = True
            return LLMToolResult(
                call_id=call.call_id,
                name="ext_metric",
                content=(TextContent(text="ok"),),
            )

    t_fn = FunctionTool(record_metric, policy=ToolPolicy())
    t_ext = ExternalMetricTool()

    for idx, bad_json in enumerate(
        (
            '{"value": 1e999, "nested": {"score": 1.0}, "raw": 1}',
            '{"value": -1e999, "nested": {"score": 1.0}, "raw": 1}',
            '{"value": 1.0, "nested": {"score": 1e999}, "raw": 1}',
            '{"value": 1.0, "nested": {"score": 1.0}, "raw": {"deep": [1e999]}}',
        )
    ):
        call = LLMToolCall(
            call_id=f"r14-fn-{idx}", name="record_metric", arguments=bad_json
        )
        prep = prepare_tool_call(t_fn, call)
        assert not prep.is_valid and prep.error is not None and prep.error.is_error
        assert "finite" in prep.error.content[0].text
        direct = await t_fn.ainvoke(call)
        assert direct.is_error and "finite" in direct.content[0].text

    for idx, bad_json in enumerate(('{"v": 1e999}', '{"v": -1e999}')):
        prep_ext = prepare_tool_call(
            t_ext,
            LLMToolCall(
                call_id=f"r14-ext-{idx}", name="ext_metric", arguments=bad_json
            ),
        )
        assert not prep_ext.is_valid and prep_ext.error is not None
        assert "finite" in prep_ext.error.content[0].text

    assert not called

    # Finite large float 1e308 remains valid.
    ok_call = LLMToolCall(
        call_id="r14-ok",
        name="record_metric",
        arguments='{"value": 1e308, "nested": {"score": -1e308}, "raw": [1e308]}',
    )
    prep_ok = prepare_tool_call(t_fn, ok_call)
    assert prep_ok.is_valid
    assert (await evaluate_tool_policy(t_fn, prep_ok)).action == "allow"
    res_ok = await execute_tool_call(t_fn, prep_ok)
    assert not res_ok.is_error


async def test_r15_secret_values_evaluated_faithfully_without_outward_leak() -> None:
    """R15: Policy evaluates real SecretStr/SecretBytes/Secret values without leaking them outward."""
    executed_keys: list[str] = []

    def call_api(api_key: SecretStr, pin: Secret[int]) -> str:
        executed_keys.append(api_key.get_secret_value())
        return f"called-with-len-{len(api_key.get_secret_value())}-pin-{pin.get_secret_value()}"

    policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-prod-key",
                when=FieldCondition(field="args.api_key", op="prefix", value="prod-"),
                decision="deny",
                reason="Production API keys are blocked.",
            ),
            ToolPolicyRule(
                id="deny-admin-pin",
                when=FieldCondition(field="args.pin", op="equals", value=9999),
                decision="deny",
                reason="Admin PIN blocked.",
            ),
        ),
    )
    t = FunctionTool(call_api, policy=policy)

    # 1. Denied production secret key -> policy distinguishes real value and blocks handler.
    c_deny = LLMToolCall(
        call_id="r15-deny",
        name="call_api",
        arguments='{"api_key": "prod-super-secret-key", "pin": 1}',
    )
    p_deny = prepare_tool_call(t, c_deny)
    d_deny = await evaluate_tool_policy(t, p_deny)
    assert (
        d_deny.action == "deny" and d_deny.reason == "Production API keys are blocked."
    )
    assert executed_keys == []

    # 2. Denied Secret[int] pin -> real int value matched.
    c_pin = LLMToolCall(
        call_id="r15-pin",
        name="call_api",
        arguments='{"api_key": "staging-key", "pin": 9999}',
    )
    assert (await evaluate_tool_policy(t, prepare_tool_call(t, c_pin))).action == "deny"
    assert executed_keys == []

    # 3. Allowed staging key -> executes with real SecretStr.
    c_ok = LLMToolCall(
        call_id="r15-ok",
        name="call_api",
        arguments='{"api_key": "staging-safe-key", "pin": 7}',
    )
    p_ok = prepare_tool_call(t, c_ok)
    assert (await evaluate_tool_policy(t, p_ok)).action == "allow"
    res_ok = await execute_tool_call(t, p_ok)
    assert not res_ok.is_error
    assert res_ok.content == (TextContent(text="called-with-len-16-pin-7"),)
    assert executed_keys == ["staging-safe-key"]

    # 4. Framework never leaks secret into explain(), repr(), or outward SecretStr return.
    exp = policy.explain({"args": {"api_key": "prod-super-secret-key", "pin": 1}})
    assert "prod-super-secret-key" not in exp.model_dump_json()
    assert "prod-super-secret-key" not in repr(p_deny)

    def return_secret(s: SecretStr) -> SecretStr:
        return s

    t_ret = FunctionTool(return_secret)
    res_ret = await t_ret.ainvoke(
        LLMToolCall(
            call_id="r15-ret", name="return_secret", arguments='{"s": "my-secret"}'
        )
    )
    assert "my-secret" not in res_ret.content[0].text
    assert res_ret.content[0].text == '"**********"'

    # 5. Unprojectable SecretBytes (non-UTF-8) succeeds with policy=None, fails closed with policy.
    def accept_raw(
        blob: Annotated[str, AfterValidator(lambda _: SecretBytes(b"\xff\xfe"))],
    ) -> int:
        return len(blob.get_secret_value())  # type: ignore[attr-defined]

    t_raw = FunctionTool(accept_raw)
    c_raw = LLMToolCall(call_id="r15-raw", name="accept_raw", arguments='{"blob": "x"}')
    p_raw = prepare_tool_call(t_raw, c_raw)
    assert (await evaluate_tool_policy(t_raw, p_raw)).action == "allow"
    assert (await execute_tool_call(t_raw, p_raw)).content == (TextContent(text="2"),)

    t_raw.policy = ToolPolicy(default="allow")
    with pytest.raises(ValueError):
        await evaluate_tool_policy(t_raw, p_raw)


async def test_r16_dataclass_aliases_match_schema_and_policy() -> None:
    """R16: Both Pydantic dataclasses and stdlib dataclasses honor input aliases in policy facts."""
    executed: list[Any] = []

    @pydantic_dataclass
    class PydOrder:
        amount: int = Field(alias="value", serialization_alias="display_value")
        note: str = Field(
            default="normal", validation_alias=AliasChoices("memo", "note")
        )
        secret_flag: bool = Field(default=False, exclude=True)

        def __post_init__(self) -> None:
            self._internal_cache = self.amount * 10

    @pydantic_dataclass(
        config=ConfigDict(alias_generator=lambda s: s.upper(), extra="allow")
    )
    class PydUpperOrder:
        limit: int

    @dataclasses.dataclass
    class StdOrder:
        amount: Annotated[int, Field(alias="value")]
        note: Annotated[str, Field(validation_alias=AliasChoices("memo", "note"))] = (
            "normal"
        )

    @dataclasses.dataclass
    class PlainStdOrder:
        count: int

    def submit_pyd(order: PydOrder, upper: PydUpperOrder) -> dict[str, Any]:
        executed.append(("pyd", order.amount, order.note, upper.limit))
        return {"amount": order.amount, "note": order.note, "limit": upper.limit}

    def submit_std(order: StdOrder, plain: PlainStdOrder) -> dict[str, Any]:
        executed.append(("std", order.amount, order.note, plain.count))
        return {"amount": order.amount, "note": order.note, "count": plain.count}

    pyd_policy = ToolPolicy(
        rules=(
            ToolPolicyRule(
                when=FieldCondition(field="args.order.value", op="gt", value=100),
                decision="deny",
                reason="Order value too high.",
            ),
            ToolPolicyRule(
                when=FieldCondition(
                    field="args.order.memo", op="equals", value="urgent"
                ),
                decision="ask",
                reason="Urgent order requires approval.",
            ),
            ToolPolicyRule(
                when=FieldCondition(
                    field="args.order.secret_flag", op="equals", value=True
                ),
                decision="deny",
                reason="Secret flag denied.",
            ),
            ToolPolicyRule(
                when=FieldCondition(field="args.upper.LIMIT", op="gt", value=50),
                decision="deny",
                reason="Upper limit exceeded.",
            ),
        )
    )
    t_pyd = FunctionTool(submit_pyd, policy=pyd_policy)

    # Schema matches projected keys.
    pyd_defs = t_pyd.definition.parameters["$defs"]
    assert {"value", "memo", "secret_flag"} <= set(pyd_defs["PydOrder"]["properties"])
    assert "LIMIT" in pyd_defs["PydUpperOrder"]["properties"]

    # Deny on aliased amount > 100.
    p1 = prepare_tool_call(
        t_pyd,
        LLMToolCall(
            call_id="d1",
            name="submit_pyd",
            arguments='{"order": {"value": 500}, "upper": {"LIMIT": 10}}',
        ),
    )
    assert (await evaluate_tool_policy(t_pyd, p1)).action == "deny"
    # __post_init__ private attribute is NOT leaked into facts when extra != allow.
    assert p1.arguments is not None and "_internal_cache" not in p1.arguments["order"]

    # Ask on AliasChoices via BOTH "memo" and "note".
    for raw_note in (
        '{"memo": "urgent", "value": 10}',
        '{"note": "urgent", "value": 10}',
    ):
        p_note = prepare_tool_call(
            t_pyd,
            LLMToolCall(
                call_id="d2",
                name="submit_pyd",
                arguments=f'{{"order": {raw_note}, "upper": {{"LIMIT": 10}}}}',
            ),
        )
        assert (await evaluate_tool_policy(t_pyd, p_note)).action == "ask"

    # Deny on Field(exclude=True) secret_flag.
    p_flag = prepare_tool_call(
        t_pyd,
        LLMToolCall(
            call_id="d3",
            name="submit_pyd",
            arguments='{"order": {"value": 10, "secret_flag": true}, "upper": {"LIMIT": 10}}',
        ),
    )
    assert (await evaluate_tool_policy(t_pyd, p_flag)).action == "deny"

    # Deny on alias_generator field LIMIT > 50.
    p_upper = prepare_tool_call(
        t_pyd,
        LLMToolCall(
            call_id="d4",
            name="submit_pyd",
            arguments='{"order": {"value": 10}, "upper": {"LIMIT": 99, "extraTag": "x"}}',
        ),
    )
    assert (await evaluate_tool_policy(t_pyd, p_upper)).action == "deny"
    assert (
        p_upper.arguments is not None and p_upper.arguments["upper"]["extraTag"] == "x"
    )

    # Allowed Pydantic dataclass call executes with real dataclass instances.
    p_pyd_ok = prepare_tool_call(
        t_pyd,
        LLMToolCall(
            call_id="d5",
            name="submit_pyd",
            arguments='{"order": {"value": 25, "note": "ok"}, "upper": {"LIMIT": 10}}',
        ),
    )
    assert (await evaluate_tool_policy(t_pyd, p_pyd_ok)).action == "allow"
    assert not (await execute_tool_call(t_pyd, p_pyd_ok)).is_error

    # Stdlib dataclass with Annotated aliases + plain stdlib dataclass.
    std_policy = ToolPolicy(
        rules=(
            ToolPolicyRule(
                when=FieldCondition(field="args.order.value", op="gt", value=100),
                decision="deny",
            ),
            ToolPolicyRule(
                when=FieldCondition(field="args.order.memo", op="equals", value="hold"),
                decision="ask",
            ),
            ToolPolicyRule(
                when=FieldCondition(field="args.plain.count", op="gt", value=5),
                decision="deny",
            ),
        )
    )
    t_std = FunctionTool(submit_std, policy=std_policy)

    for raw_args, expected_action in (
        ('{"order": {"value": 200}, "plain": {"count": 1}}', "deny"),
        ('{"order": {"value": 10, "note": "hold"}, "plain": {"count": 1}}', "ask"),
        ('{"order": {"value": 10}, "plain": {"count": 9}}', "deny"),
    ):
        p_s = prepare_tool_call(
            t_std, LLMToolCall(call_id="s-blk", name="submit_std", arguments=raw_args)
        )
        assert (await evaluate_tool_policy(t_std, p_s)).action == expected_action

    p_std_ok = prepare_tool_call(
        t_std,
        LLMToolCall(
            call_id="s-ok",
            name="submit_std",
            arguments='{"order": {"value": 15, "memo": "go"}, "plain": {"count": 2}}',
        ),
    )
    assert (await evaluate_tool_policy(t_std, p_std_ok)).action == "allow"
    assert not (await execute_tool_call(t_std, p_std_ok)).is_error

    assert executed == [("pyd", 25, "ok", 10), ("std", 15, "go", 2)]


async def test_r17_enum_and_scalar_subclasses_normalized_across_all_fact_roots() -> (
    None
):
    """R17: IntEnum/StrEnum and scalar subclasses normalize to native JSON primitives in args, context, and operation."""

    class RiskLevel(enum.IntEnum):
        LOW = 1
        HIGH = 10

    class EnvTag(enum.StrEnum):
        DEV = "dev"
        PROD = "prod"

    class CustomInt(int):
        pass

    class CustomFloat(float):
        pass

    class CustomStr(str):
        pass

    executed: list[tuple[RiskLevel, EnvTag, bool]] = []

    def resolve_ops(args: dict[str, Any]) -> ToolOperation:
        return ToolOperation(
            action="risk.check",
            attributes={
                "op_level": RiskLevel.HIGH if args["level"] >= 10 else RiskLevel.LOW,
                "ratio": CustomFloat(0.95),
            },
        )

    def check_risk(
        level: RiskLevel,
        env: EnvTag,
        flag: bool = True,
    ) -> dict[str, Any]:
        executed.append((level, env, flag))
        return {"level": int(level), "env": str(env), "flag": flag}

    policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-high-arg",
                when=FieldCondition(field="args.level", op="gte", value=10),
                decision="deny",
                reason="High risk level denied.",
            ),
            ToolPolicyRule(
                id="deny-bool-as-num",
                when=FieldCondition(field="args.flag", op="gte", value=0),
                decision="deny",
                reason="Bool must never match numeric rule.",
            ),
            ToolPolicyRule(
                id="ask-prod-context",
                when=AllCondition(
                    all=(
                        FieldCondition(field="context.tier", op="gte", value=5),
                        FieldCondition(field="context.score", op="gt", value=9.0),
                        FieldCondition(field="context.env", op="equals", value="prod"),
                        FieldCondition(field="context.label", op="equals", value="vip"),
                    )
                ),
                decision="ask",
                reason="High-tier prod context requires approval.",
            ),
            ToolPolicyRule(
                id="deny-op-level",
                when=AllCondition(
                    all=(
                        FieldCondition(
                            field="operation.attributes.op_level", op="gte", value=10
                        ),
                        FieldCondition(
                            field="operation.attributes.ratio", op="gt", value=0.5
                        ),
                    )
                ),
                decision="deny",
                reason="Operation risk level denied.",
            ),
        ),
    )

    t = FunctionTool(check_risk, policy=policy, operation_resolver=resolve_ops)

    # 1. IntEnum RiskLevel.HIGH (10) triggers numeric gte rule in BOTH args and operation -> deny.
    p_high = prepare_tool_call(
        t,
        LLMToolCall(
            call_id="r17-1",
            name="check_risk",
            arguments='{"level": 10, "env": "dev", "flag": true}',
        ),
    )
    assert p_high.arguments is not None
    assert type(p_high.arguments["level"]) is int
    assert type(p_high.arguments["env"]) is str
    assert type(p_high.arguments["flag"]) is bool
    d_high = await evaluate_tool_policy(t, p_high)
    assert d_high.action == "deny" and executed == []

    # 2. Context with IntEnum, CustomFloat, StrEnum, CustomStr triggers numeric & string rules -> ask.
    p_low = prepare_tool_call(
        t,
        LLMToolCall(
            call_id="r17-2",
            name="check_risk",
            arguments='{"level": 1, "env": "dev", "flag": true}',
        ),
    )
    d_ctx = await evaluate_tool_policy(
        t,
        p_low,
        context={
            "tier": CustomInt(RiskLevel.HIGH),
            "score": CustomFloat(9.5),
            "env": EnvTag.PROD,
            "label": CustomStr("vip"),
        },
    )
    assert d_ctx.action == "ask" and executed == []

    # 3. Low risk in dev context -> bool flag does NOT trigger numeric rule -> allow & handler gets real Enums!
    d_ok = await evaluate_tool_policy(
        t, p_low, context={"tier": RiskLevel.LOW, "score": 1.0, "env": EnvTag.DEV}
    )
    assert d_ok.action == "allow"
    res = await execute_tool_call(t, p_low)
    assert not res.is_error
    assert executed == [(RiskLevel.LOW, EnvTag.DEV, True)]


def test_import_isolation_across_agent_models_and_tools() -> None:
    checks = [
        (
            "import sys, autoagent.agent; "
            "assert 'httpx' not in sys.modules; "
            "assert 'regex' not in sys.modules; "
            "assert 'jsonschema' not in sys.modules; "
            "assert 'autoagent.agent.tools' not in sys.modules; "
            "assert 'autoagent.core' not in sys.modules"
        ),
        (
            "import sys, autoagent.agent.models; "
            "assert 'httpx' not in sys.modules; "
            "assert 'regex' not in sys.modules; "
            "assert 'jsonschema' not in sys.modules; "
            "assert 'autoagent.agent.tools' not in sys.modules; "
            "assert 'autoagent.core' not in sys.modules"
        ),
        (
            "import sys, autoagent.agent.tools; "
            "assert 'httpx' not in sys.modules; "
            "assert 'jsonschema' not in sys.modules; "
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
