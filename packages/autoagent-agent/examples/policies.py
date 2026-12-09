"""Permission policy examples: declarative ToolPolicy, explain, sync/async callables, rebinding."""

from __future__ import annotations

import asyncio
from typing import Any

from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import (
    AllCondition,
    FieldCondition,
    FunctionTool,
    ToolDecision,
    ToolPolicy,
    ToolPolicyRule,
    evaluate_tool_policy,
    prepare_tool_call,
)


def deploy(service: str, env: str = "staging") -> str:
    """Deploy a service to an environment."""
    return f"deployed {service} to {env}"


async def main() -> None:
    # 1. Shared declarative policy using tool, args, and trusted context facts.
    shared_policy = ToolPolicy(
        default="ask",
        rules=(
            ToolPolicyRule(
                id="allow-staging",
                when=FieldCondition(field="args.env", op="equals", value="staging"),
                decision="allow",
                reason="Staging deployments are auto-allowed.",
            ),
            ToolPolicyRule(
                id="deny-prod-non-admin",
                when=AllCondition(
                    all=(
                        FieldCondition(field="args.env", op="equals", value="prod"),
                        FieldCondition(
                            field="context.role", op="not_equals", value="admin"
                        ),
                    )
                ),
                decision="deny",
                reason="Only admins may deploy to prod.",
            ),
            ToolPolicyRule(
                id="ask-prod-admin",
                when=AllCondition(
                    all=(
                        FieldCondition(field="args.env", op="equals", value="prod"),
                        FieldCondition(
                            field="context.role", op="equals", value="admin"
                        ),
                    )
                ),
                decision="ask",
                reason="Prod deployment requires confirmation.",
            ),
        ),
    )

    # JSON round-trip preserves exact semantics.
    reloaded = ToolPolicy.from_json(shared_policy.to_json())
    assert reloaded == shared_policy

    # Explain evaluates via the same path and reports matched rules + default_used.
    exp_prod = shared_policy.explain(
        {
            "tool": {"name": "deploy"},
            "args": {"env": "prod"},
            "context": {"role": "dev"},
        }
    )
    assert exp_prod.decision.action == "deny" and not exp_prod.default_used
    assert [r.id for r in exp_prod.matched_rules] == ["deny-prod-non-admin"]
    print("[explain-deny]", exp_prod.model_dump(mode="json"))

    exp_default = shared_policy.explain(
        {"tool": {"name": "deploy"}, "args": {"env": "qa"}, "context": {"role": "dev"}}
    )
    assert exp_default.decision.action == "ask" and exp_default.default_used
    print("[explain-default]", exp_default.model_dump(mode="json"))

    # 2. Share one policy across two independent Tool instances.
    tool_a = FunctionTool(deploy, policy=shared_policy)
    tool_b = FunctionTool(deploy, policy=shared_policy)

    call_prod = LLMToolCall(
        call_id="c1", name="deploy", arguments='{"service": "api", "env": "prod"}'
    )
    dec_a = await evaluate_tool_policy(
        tool_a, prepare_tool_call(tool_a, call_prod), context={"role": "dev"}
    )
    dec_b = await evaluate_tool_policy(
        tool_b, prepare_tool_call(tool_b, call_prod), context={"role": "admin"}
    )
    assert dec_a.action == "deny" and dec_b.action == "ask"
    print("[shared]", "tool_a=", dec_a.action, "tool_b=", dec_b.action)

    # 3. Direct sync and async callable policies; rebinding tool_a does NOT affect tool_b.
    def sync_callable_policy(facts: dict[str, Any]) -> ToolDecision:
        if facts["args"]["service"] == "billing":
            return ToolDecision(action="deny", reason="Billing service frozen.")
        return ToolDecision(action="allow")

    async def async_callable_policy(facts: dict[str, Any]) -> ToolDecision:
        await asyncio.sleep(0)
        return ToolDecision(
            action="ask",
            reason=f"Async audit for {facts['tool']['name']}:{facts['args']['service']}",
        )

    tool_a.policy = sync_callable_policy
    dec_sync = await evaluate_tool_policy(
        tool_a,
        prepare_tool_call(
            tool_a,
            LLMToolCall(
                call_id="c2",
                name="deploy",
                arguments='{"service": "billing", "env": "staging"}',
            ),
        ),
    )
    assert dec_sync.action == "deny"
    # tool_b still uses shared_policy untouched.
    dec_b_still = await evaluate_tool_policy(
        tool_b, prepare_tool_call(tool_b, call_prod), context={"role": "dev"}
    )
    assert dec_b_still.action == "deny"
    print("[sync-callable]", dec_sync.action, "->", dec_sync.reason)

    tool_a.policy = async_callable_policy
    dec_async = await evaluate_tool_policy(tool_a, prepare_tool_call(tool_a, call_prod))
    assert dec_async.action == "ask"
    print("[async-callable]", dec_async.action, "->", dec_async.reason)

    # 4. Unbinding policy defaults to allow.
    tool_a.policy = None
    dec_unbound = await evaluate_tool_policy(
        tool_a, prepare_tool_call(tool_a, call_prod)
    )
    assert dec_unbound.action == "allow"
    print("[unbound]", dec_unbound.action)


if __name__ == "__main__":
    asyncio.run(main())
