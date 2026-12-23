"""Functional permission policies and evaluator for LLM tool calls."""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, JsonValue

from autoagent.agent.models import LLMToolCall, LLMToolDefinition, Model

if TYPE_CHECKING:
    from autoagent.agent.tools.base import Tool

ToolAction = Literal["allow", "ask", "deny"]

_ACTION_PRIORITY: dict[ToolAction, int] = {
    "allow": 0,
    "ask": 1,
    "deny": 2,
}


class ToolDecision(Model):
    """Permission decision returned for a single tool call."""

    action: ToolAction
    reason: str | None = None


class ToolOperation(Model):
    """Business-level operation resolved from tool arguments and context."""

    action: str
    resource: str | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


@dataclass
class PolicyContext:
    """Ephemeral native input shared by policy functions during one evaluation."""

    tool: LLMToolDefinition
    args: dict[str, Any]
    operations: list[ToolOperation]
    context: Mapping[str, Any]


PolicyResult = ToolDecision | None
ToolPolicy = Callable[[PolicyContext], PolicyResult | Awaitable[PolicyResult]]
OperationResolver = Callable[
    [dict[str, Any], Mapping[str, Any]],
    list[ToolOperation] | Awaitable[list[ToolOperation]],
]


async def _resolve_awaitable[T](value: T | Awaitable[T]) -> T:
    if inspect.isawaitable(value):
        return await value
    return value


async def evaluate_tool_policy(
    tool: "Tool",
    call: LLMToolCall,
    *,
    context: Mapping[str, Any] | None = None,
    default_policy: ToolPolicy | None = None,
    parsed_args: dict[str, Any] | None = None,
) -> ToolDecision:
    """Evaluate bound policies (and optional default policy) for ``call`` on ``tool``."""
    if default_policy is None:
        default_policy = getattr(tool, "default_policy", None)
    policies = tool.policies
    if not policies and default_policy is None:
        return ToolDecision(action="allow")

    args = tool.parse_arguments(call) if parsed_args is None else parsed_args
    eval_context: Mapping[str, Any] = {} if context is None else context

    resolver = tool.operation_resolver
    if resolver is None:
        operations: list[ToolOperation] = []
    else:
        operations = await _resolve_awaitable(resolver(args, eval_context))

    policy_ctx = PolicyContext(
        tool=tool.definition,
        args=args,
        operations=operations,
        context=eval_context,
    )

    matched: list[ToolDecision] = []
    for policy in policies:
        decision = await _resolve_awaitable(policy(policy_ctx))
        if decision is not None:
            matched.append(decision)

    if matched:
        winning_action = max(
            (item.action for item in matched),
            key=_ACTION_PRIORITY.__getitem__,
        )
        reasons = [
            item.reason
            for item in matched
            if item.action == winning_action and item.reason
        ]
        return ToolDecision(
            action=winning_action,
            reason="; ".join(reasons) if reasons else None,
        )

    if default_policy is None:
        return ToolDecision(action="allow")

    fallback = await _resolve_awaitable(default_policy(policy_ctx))
    if fallback is None:
        raise ValueError("default_policy must return a ToolDecision, got None")
    return fallback
