"""Run offline history repair, pruning, summarization and steering."""

import asyncio
from collections.abc import AsyncIterator

from autoagent.agent.context import (
    CompactionContext,
    DefaultContextCompactor,
    InjectionContext,
    InjectionResult,
    InMemoryMailbox,
    format_mailbox_message,
    repair_dangling_tool_calls,
    run_context_injectors,
    validate_tool_history,
)
from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMToolCall,
    LLMToolResult,
    TextContent,
)


class OfflineSummary:
    async def ainvoke(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(
            model=request.model,
            output=[
                LLMMessage(
                    role="assistant",
                    content=[
                        TextContent(
                            text="Read the log. The follow-up check was interrupted."
                        )
                    ],
                )
            ],
        )

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        raise NotImplementedError

    async def aclose(self) -> None:
        pass


async def main() -> None:
    history = repair_dangling_tool_calls(
        [
            LLMMessage(
                role="user",
                content=[TextContent(text="Read the log and check the build.")],
            ),
            LLMToolCall(name="read", call_id="1", arguments="{}"),
            LLMToolResult(call_id="1", content=[TextContent(text="log line\n" * 1000)]),
            LLMToolCall(name="check", call_id="2", arguments="{}"),
        ]
    )
    validate_tool_history(history)
    print("Repaired:", history[-1])
    provider = OfflineSummary()
    first = DefaultContextCompactor(
        context_window=None, compact_at_tokens=1000, protect_recent_units=1
    )
    pruned = await first.compact(CompactionContext(history, "offline", provider))
    print(pruned.level, pruned.estimated_tokens_before, pruned.estimated_tokens_after)

    mailbox = InMemoryMailbox()
    await mailbox.put_text("Focus on warnings.")
    pending = await mailbox.peek()
    candidate = [*pruned.history, *(format_mailbox_message(m) for m in pending)]
    injected = await run_context_injectors(
        [lambda ctx: InjectionResult(f"Step {ctx.step}")],
        InjectionContext(candidate, 2, {}),
    )
    second = DefaultContextCompactor(context_window=None, compact_at_tokens=100)
    outcome = await second.compact(
        CompactionContext(
            candidate,
            "offline",
            provider,
            protected_tail_items=len(pending),
            ephemeral_tokens=2,
        )
    )
    request = LLMRequest(
        model="offline",
        input=[*outcome.history, *injected.items],
        instructions=injected.instructions,
    )
    await mailbox.drain(limit=len(pending))
    print(outcome.level, request.instructions, request.input)


if __name__ == "__main__":
    asyncio.run(main())
