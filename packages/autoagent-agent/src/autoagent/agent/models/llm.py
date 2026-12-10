"""LLM tool definitions, requests, token usage, and responses."""

from pydantic import Field, TypeAdapter

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import (
    AudioContent,
    ImageContent,
    TextContent,
    VideoContent,
)
from autoagent.agent.models.items import (
    LLMItem,
    LLMMessage,
    LLMReasoning,
    LLMToolCall,
)
from autoagent.core import JsonValue


class LLMToolDefinition(Model):
    """Declarative tool schema passed to a model."""

    name: str
    description: str | None = None
    parameters: dict[str, JsonValue]


class LLMRequest(Model):
    """Provider-neutral LLM invocation request."""

    model: str
    input: list[LLMItem]
    instructions: str | None = None
    tools: list[LLMToolDefinition] = Field(default_factory=list)
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None
    output_schema: dict[str, JsonValue] | None = None
    provider_options: dict[str, JsonValue] = Field(default_factory=dict)


class LLMUsage(Model):
    """Token usage reported by a provider."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None


class LLMResponse(Model):
    """Provider-neutral LLM invocation response."""

    model: str
    output: list[LLMItem]
    finish_reason: str | None = None
    usage: LLMUsage | None = None
    native: dict[str, JsonValue] | None = None

    @property
    def text(self) -> str:
        """Concatenate all TextContent parts across message items in order."""
        return "".join(
            part.text
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if isinstance(part, TextContent)
        )

    @property
    def tool_calls(self) -> list[LLMToolCall]:
        """Return all LLMToolCall items in output order."""
        return [item for item in self.output if isinstance(item, LLMToolCall)]

    @property
    def reasoning(self) -> list[LLMReasoning]:
        """Return all LLMReasoning items in output order."""
        return [item for item in self.output if isinstance(item, LLMReasoning)]

    @property
    def media(self) -> list[ImageContent | AudioContent | VideoContent]:
        """Return all non-text media parts across message items in order."""
        return [
            part
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if not isinstance(part, TextContent)
        ]

    def parse[T](self, target_type: type[T]) -> T:
        """Validate response text as JSON against ``target_type``."""
        return TypeAdapter(target_type).validate_json(self.text)
