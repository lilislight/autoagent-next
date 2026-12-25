"""Opt-in business events for the standard Agent nodes."""

from autoagent.agent.models import LLMStreamDelta, LLMStreamItem
from autoagent.core import UserEventContext, UserEvents, UserEventSpec


def _prepared(ctx: UserEventContext) -> UserEventSpec | None:
    prepared = ctx.value
    compaction = prepared["compaction"]
    mailbox = prepared["mailbox"]
    if compaction is not None:
        data = dict(compaction)
        if mailbox:
            data["mailbox"] = mailbox
        return UserEventSpec("agent.compaction", data)
    if mailbox:
        return UserEventSpec("agent.mailbox", mailbox)
    return None


def _chunk(ctx: UserEventContext) -> UserEventSpec | None:
    if isinstance(ctx.value, (LLMStreamDelta, LLMStreamItem)):
        return UserEventSpec("agent.response.delta", ctx.value)
    return None


START = UserEvents(
    node_output=lambda ctx: UserEventSpec("agent.input", ctx.value["items"])
)
PREPARE = UserEvents(node_output=_prepared)
LLM = UserEvents(
    chunk=_chunk,
    node_output=lambda ctx: UserEventSpec("agent.response", ctx.value["response"]),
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
