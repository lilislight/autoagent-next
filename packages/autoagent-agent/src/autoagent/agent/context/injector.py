"""Per-request context additions."""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any

from autoagent.agent.models import LLMItem


@dataclass
class InjectionContext:
    """Read-only view passed to context injectors when preparing a request."""

    history: Sequence[LLMItem]
    step: int
    context: Mapping[str, Any]


@dataclass
class InjectionResult:
    """Ephemeral additions for the current LLMRequest only; never persisted into history."""

    instructions: str | None = None
    items: list[LLMItem] = field(default_factory=list)


ContextInjector = Callable[
    [InjectionContext],
    InjectionResult | None | Awaitable[InjectionResult | None],
]


async def run_context_injectors(
    injectors: Iterable[ContextInjector], ctx: InjectionContext
) -> InjectionResult:
    """Combine additions in declaration order without updating history."""
    instructions = []
    items = []
    for inject in injectors:
        result = inject(ctx)
        if isawaitable(result):
            result = await result
        if result is not None:
            if result.instructions:
                instructions.append(result.instructions)
            items.extend(result.items)
    return InjectionResult("\n\n".join(instructions) or None, items)
