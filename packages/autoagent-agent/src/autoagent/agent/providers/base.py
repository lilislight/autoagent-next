"""Protocol interface for provider-neutral async LLM execution."""

from collections.abc import AsyncIterator
from typing import Protocol

from autoagent.agent.models import LLMRequest, LLMResponse, LLMStreamChunk


class LLMProvider(Protocol):
    """Uniform async interface for invoking or streaming an LLM."""

    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...

    async def aclose(self) -> None: ...
