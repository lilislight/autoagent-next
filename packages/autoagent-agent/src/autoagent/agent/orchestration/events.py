"""Opt-in business events for the standard Agent nodes."""

from autoagent.agent.models import LLMStreamDelta, LLMStreamItem
from autoagent.core import UserEventContext, UserEvents, UserEventSpec


def _prepared(ctx: UserEventContext) -> UserEventSpec | None:
    prepared = ctx.value
    if prepared.compaction is not None:
        result = prepared.compaction
        data = {
            "level": result.level,
            "estimated_tokens_before": result.estimated_tokens_before,
            "estimated_tokens_after": result.estimated_tokens_after,
            "summary_usage": result.summary_usage,
        }
        if prepared.mailbox:
            data["mailbox"] = prepared.mailbox
        return UserEventSpec("agent.compaction", data)
    if prepared.mailbox:
        return UserEventSpec("agent.mailbox", prepared.mailbox)
    return None


def _chunk(ctx: UserEventContext) -> UserEventSpec | None:
    if isinstance(ctx.value, (LLMStreamDelta, LLMStreamItem)):
        return UserEventSpec("agent.response.delta", ctx.value)
    return None


START = UserEvents(
    node_output=lambda ctx: UserEventSpec("agent.input", ctx.value.items)
)
PREPARE = UserEvents(node_output=_prepared)
LLM = UserEvents(
    chunk=_chunk,
    node_output=lambda ctx: UserEventSpec("agent.response", ctx.value.response),
)
TOOLS = UserEvents(
    suspended=lambda ctx: UserEventSpec(
        "agent.approval.requested",
        {"suspension_id": ctx.suspension_id, "request": ctx.request},
    ),
    responded=lambda ctx: UserEventSpec(
        "agent.approval.resolved",
        {"suspension_id": ctx.suspension_id, "response": ctx.value},
    ),
    call_output=lambda ctx: UserEventSpec("agent.tool.result", ctx.value),
)
FINISH = UserEvents(node_output=lambda ctx: UserEventSpec("agent.completed", ctx.value))
