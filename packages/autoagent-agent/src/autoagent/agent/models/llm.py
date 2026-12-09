"""LLM request, response, options, and lightweight structured output parsing."""

from typing import Annotated, Any, Literal, Self

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import LLMMediaContent, TextContent
from autoagent.agent.models.items import (
    LLMItem,
    LLMMessage,
    LLMOutputItem,
    LLMReasoning,
    LLMToolCall,
)


class LLMToolDefinition(Model):
    """Schema-based tool declaration passed to an LLM."""

    name: str
    parameters: dict[str, Any]
    description: str | None = None
    strict: bool | None = None


class LLMNamedToolChoice(Model):
    """Explicit selection of a single named tool."""

    type: Literal["tool"] = "tool"
    name: str


type LLMToolChoice = Literal["auto", "none", "required"] | LLMNamedToolChoice


class LLMReasoningOptions(Model):
    """Provider-neutral reasoning controls."""

    enabled: bool | None = None
    effort: str | None = None
    budget_tokens: int | None = None


class LLMTextFormat(Model):
    """Unconstrained plain text output format."""

    type: Literal["text"] = "text"


class LLMJsonFormat(Model):
    """JSON object output format."""

    type: Literal["json_object"] = "json_object"


class LLMJsonSchemaFormat(Model):
    """JSON Schema constrained output format."""

    type: Literal["json_schema"] = "json_schema"
    name: str
    json_schema: dict[str, Any]
    description: str | None = None
    strict: bool = True

    @classmethod
    def from_type(
        cls,
        annotation: Any,
        name: str | None = None,
        *,
        description: str | None = None,
        strict: bool = True,
    ) -> Self:
        """Build a JSON Schema format from a Python type or Pydantic model."""
        schema = TypeAdapter(annotation).json_schema()
        resolved_name = (
            name
            or getattr(annotation, "__name__", None)
            or schema.get("title")
            or "output"
        )
        return cls(
            name=resolved_name,
            json_schema=schema,
            description=description,
            strict=strict,
        )


type LLMTextOutputFormat = Annotated[
    LLMTextFormat | LLMJsonFormat | LLMJsonSchemaFormat,
    Field(discriminator="type"),
]

type LLMModality = Literal["text", "image", "audio"]


class LLMOutputOptions(Model):
    """Desired output modalities and formatting options."""

    modalities: tuple[LLMModality, ...] = ("text",)
    text_format: LLMTextOutputFormat = Field(default_factory=LLMTextFormat)
    audio: dict[str, Any] | None = None
    image: dict[str, Any] | None = None


class LLMProviderOptions(Model):
    """Protocol-specific passthrough options."""

    protocol: str
    provider_id: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)


class LLMRequest(Model):
    """Vendor-neutral LLM invocation request."""

    model: str
    input: Annotated[tuple[LLMItem, ...], Field(min_length=1)]
    instructions: str | tuple[TextContent, ...] | None = None
    streaming: bool = False
    routing: dict[str, Any] = Field(default_factory=dict)
    reasoning: LLMReasoningOptions | None = None
    tools: tuple[LLMToolDefinition, ...] = ()
    tool_choice: LLMToolChoice | None = None
    parallel_tool_calls: bool | None = None
    max_output_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop_sequences: tuple[str, ...] = ()
    output_options: LLMOutputOptions = Field(default_factory=LLMOutputOptions)
    provider_options: tuple[LLMProviderOptions, ...] = ()

    @field_validator("tools")
    @classmethod
    def _validate_unique_tool_names(
        cls,
        tools: tuple[LLMToolDefinition, ...],
    ) -> tuple[LLMToolDefinition, ...]:
        names = [tool.name for tool in tools]
        if len(names) != len(set(names)):
            raise ValueError("LLMRequest tools must have unique names")
        return tools


class LLMUsage(Model):
    """Token usage statistics returned by an LLM call."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    native: dict[str, Any] | None = None


type LLMFinishReason = Literal[
    "stop",
    "tool_calls",
    "length",
    "content_filter",
    "other",
]


class LLMStructuredOutputError(ValueError):
    """Raised when an LLM response cannot be parsed into the requested target type."""


class LLMResponse(Model):
    """Authoritative response from an LLM invocation."""

    model: str
    output: tuple[LLMOutputItem, ...] = ()
    finish_reason: LLMFinishReason
    refusal: str | None = None
    usage: LLMUsage | None = None
    provider_response_id: str | None = None
    provider_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("output")
    @classmethod
    def _validate_assistant_messages(
        cls,
        output: tuple[LLMOutputItem, ...],
    ) -> tuple[LLMOutputItem, ...]:
        for item in output:
            if isinstance(item, LLMMessage) and item.role != "assistant":
                raise ValueError(
                    "LLMResponse output messages must have role 'assistant'"
                )
        return output

    @property
    def text(self) -> str:
        """Concatenated text content from assistant messages in output."""
        return "".join(
            part.text
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if isinstance(part, TextContent)
        )

    @property
    def tool_calls(self) -> tuple[LLMToolCall, ...]:
        """All tool call items in output order."""
        return tuple(item for item in self.output if isinstance(item, LLMToolCall))

    @property
    def reasoning(self) -> tuple[LLMReasoning, ...]:
        """All reasoning items in output order."""
        return tuple(item for item in self.output if isinstance(item, LLMReasoning))

    @property
    def media(self) -> tuple[LLMMediaContent, ...]:
        """All non-text media content blocks from assistant messages in output order."""
        return tuple(
            part
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if isinstance(part, LLMMediaContent)
        )

    def parse[T](self, target_type: type[T]) -> T:
        """Parse response text as JSON and validate it against ``target_type``."""
        if self.refusal is not None:
            raise LLMStructuredOutputError(f"Model refused response: {self.refusal}")
        text = self.text
        if not text.strip():
            raise LLMStructuredOutputError("Response contains no text to parse")
        try:
            return TypeAdapter(target_type).validate_json(text)
        except ValidationError as exc:
            raise LLMStructuredOutputError(
                f"Failed to parse structured output: {exc}"
            ) from exc
