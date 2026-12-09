"""End-to-end example: ToolSet -> prepare -> policy -> execute -> Provider encoding.

Demonstrates:
- Single-preparation reuse with counting validator and default_factory.
- Handling allow, ask, deny, and invalid arguments without running handler on non-allow.
- Dynamic policy replacement taking effect on the next evaluation.
- Encoding the resulting LLMToolResult into offline OpenAI Chat & Responses requests.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from pydantic import BeforeValidator, Field

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMToolCall,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers import (
    OpenAIChatCompletionsAdapter,
    OpenAIResponsesAdapter,
)
from autoagent.agent.tools import (
    FieldCondition,
    ToolDecision,
    ToolPolicy,
    ToolPolicyRule,
    ToolSet,
    evaluate_tool_policy,
    execute_tool_call,
    prepare_tool_call,
)


async def dispatch_authorized(
    tools: ToolSet,
    call: LLMToolCall,
    *,
    context: dict[str, str],
) -> tuple[ToolDecision | None, LLMToolResult | None]:
    """Run the standard prepare -> evaluate -> execute composition."""
    selected = tools[call.name]
    prepared = prepare_tool_call(selected, call)
    if prepared.error is not None:
        return None, prepared.error

    decision = await evaluate_tool_policy(selected, prepared, context=context)
    if decision.action == "deny":
        return decision, LLMToolResult(
            call_id=call.call_id,
            name=selected.definition.name,
            content=(
                TextContent(text=decision.reason or "Tool execution denied by policy."),
            ),
            is_error=True,
        )
    if decision.action == "ask":
        return decision, None

    result = await execute_tool_call(selected, prepared)
    return decision, result


async def main() -> None:
    validator_runs = 0
    factory_runs = 0
    handler_calls: list[dict[str, object]] = []

    def normalize_amount(value: object) -> int:
        nonlocal validator_runs
        validator_runs += 1
        return int(value)  # type: ignore[arg-type]

    def next_request_tag() -> str:
        nonlocal factory_runs
        factory_runs += 1
        return f"req-{factory_runs}"

    def transfer_credits(
        recipient: str,
        amount: Annotated[int, BeforeValidator(normalize_amount)],
        tag: str = Field(default_factory=next_request_tag),
    ) -> dict[str, object]:
        """Transfer credits to a recipient."""
        record: dict[str, object] = {
            "recipient": recipient,
            "amount": amount,
            "tag": tag,
        }
        handler_calls.append(record)
        return {"status": "transferred", **record}

    tools = ToolSet([transfer_credits])
    selected = tools["transfer_credits"]
    selected.policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-large",
                when=FieldCondition(field="args.amount", op="gt", value=1000),
                decision="deny",
                reason="Transfers over 1000 credits are blocked.",
            ),
            ToolPolicyRule(
                id="ask-medium",
                when=FieldCondition(field="args.amount", op="gt", value=100),
                decision="ask",
                reason="Transfers over 100 credits require confirmation.",
            ),
        ),
    )

    # 1. Invalid arguments -> stops before policy and handler.
    invalid_call = LLMToolCall(
        call_id="c-invalid",
        name="transfer_credits",
        arguments='{"recipient": "alice", "amount": "not-an-int"}',
    )
    decision, result = await dispatch_authorized(
        tools, invalid_call, context={"role": "member"}
    )
    assert decision is None and result is not None and result.is_error
    assert len(handler_calls) == 0
    print("[invalid]", result.content[0].text)

    # 2. Denied call -> prepared once, policy denies, handler NOT invoked.
    validator_runs = 0
    factory_runs = 0
    deny_call = LLMToolCall(
        call_id="c-deny",
        name="transfer_credits",
        arguments='{"recipient": "alice", "amount": "5000"}',
    )
    decision, result = await dispatch_authorized(
        tools, deny_call, context={"role": "member"}
    )
    assert decision is not None and decision.action == "deny"
    assert result is not None and result.is_error
    assert validator_runs == 1 and factory_runs == 1
    assert len(handler_calls) == 0
    print("[deny]", decision.action, "->", result.content[0].text)

    # 3. Ask call -> prepared once, policy asks, handler NOT invoked.
    ask_call = LLMToolCall(
        call_id="c-ask",
        name="transfer_credits",
        arguments='{"recipient": "alice", "amount": "250"}',
    )
    decision, result = await dispatch_authorized(
        tools, ask_call, context={"role": "member"}
    )
    assert decision is not None and decision.action == "ask"
    assert result is None
    assert validator_runs == 2 and factory_runs == 2
    assert len(handler_calls) == 0
    print("[ask]", decision.action, "->", decision.reason)

    # 4. Allowed call -> prepared ONCE and reused across policy and handler!
    allow_call = LLMToolCall(
        call_id="c-allow",
        name="transfer_credits",
        arguments='{"recipient": "alice", "amount": "50"}',
    )
    decision, result = await dispatch_authorized(
        tools, allow_call, context={"role": "member"}
    )
    assert decision is not None and decision.action == "allow"
    assert result is not None and not result.is_error
    assert validator_runs == 3 and factory_runs == 3
    assert handler_calls == [{"recipient": "alice", "amount": 50, "tag": "req-3"}]
    print("[allow]", result.content[0].text)

    # 5. Dynamic policy swap takes effect on the next evaluation.
    selected.policy = ToolPolicy(default="deny")
    decision_after, result_after = await dispatch_authorized(
        tools, allow_call, context={"role": "member"}
    )
    assert decision_after is not None and decision_after.action == "deny"
    assert result_after is not None and result_after.is_error
    assert len(handler_calls) == 1
    print("[swapped-policy]", decision_after.action)

    # 6. Feed ToolSet definitions + LLMToolResult into offline Provider adapters.
    follow_up = LLMRequest(
        model="gpt-5",
        input=(
            LLMMessage(
                role="user",
                content=(TextContent(text="Transfer 50 credits to alice."),),
            ),
            allow_call,
            result,
        ),
        tools=tools.definitions,
    )
    chat_spec = OpenAIChatCompletionsAdapter().build_request(follow_up, stream=False)
    responses_spec = OpenAIResponsesAdapter().build_request(follow_up, stream=False)
    assert chat_spec.json_body is not None
    assert responses_spec.json_body is not None
    assert chat_spec.json_body["messages"][-1]["role"] == "tool"
    assert chat_spec.json_body["messages"][-1]["tool_call_id"] == "c-allow"
    assert responses_spec.json_body["input"][-1]["type"] == "function_call_output"
    assert responses_spec.json_body["input"][-1]["call_id"] == "c-allow"
    print(
        "[provider-encoded] chat_tool_msg=",
        chat_spec.json_body["messages"][-1]["content"],
        "responses_output=",
        responses_spec.json_body["input"][-1]["output"],
    )


if __name__ == "__main__":
    asyncio.run(main())
