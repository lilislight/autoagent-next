"""Vendor-neutral bounded model request, response, and usage contracts.

These models perform no SDK calls, media resolution, or Tool execution.
Endpoint and model capability checks belong to the selected Provider adapter.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter, model_validator

from ._base import FiniteFloat, Model, NonEmpty, StrictBool, StrictInt, StrictStr
from .content import (
    AudioContent,
    FileContent,
    ImageContent,
    LLMMediaContent,
    TextContent,
    VideoContent,
)
from .items import LLMItem, LLMMessage, LLMOutputItem, LLMReasoning, LLMToolCall


class LLMToolDefinition(Model):
    """Serializable function schema sent to a model, without an executable.

    name is kept non-empty and vendor-neutral here; provider-specific character
    set or length restrictions belong to each Provider adapter.
    """

    name: NonEmpty
    parameters: dict[str, JsonValue]
    description: StrictStr | None = None
    strict: StrictBool | None = None

    @model_validator(mode="after")
    def _object_parameters(self) -> LLMToolDefinition:
        if self.parameters.get("type") != "object":
            raise ValueError("Function parameters must declare an object JSON Schema.")
        return self


class LLMNamedToolChoice(Model):
    """Select one advertised function by name."""

    type: Literal["function"] = "function"
    name: NonEmpty


LLMToolChoice = Literal["auto", "none", "required"] | LLMNamedToolChoice


class LLMTextFormat(Model):
    type: Literal["text"] = "text"


class LLMJsonFormat(Model):
    type: Literal["json_object"] = "json_object"


class LLMJsonSchemaFormat(Model):
    """A portable output schema; Python annotations are compiled before use.

    Provider adapters validate the endpoint's supported JSON Schema subset.
    """

    type: Literal["json_schema"] = "json_schema"
    name: NonEmpty
    json_schema: dict[str, JsonValue]
    strict: StrictBool = True

    @model_validator(mode="after")
    def _object_schema(self) -> LLMJsonSchemaFormat:
        if self.json_schema.get("type") != "object":
            raise ValueError("Structured output must declare an object JSON Schema.")
        return self

    @classmethod
    def from_type(
        cls,
        annotation: object,
        *,
        name: str | None = None,
        strict: bool = True,
    ) -> LLMJsonSchemaFormat:
        """Compile a Python type without storing it in a model request."""
        schema = TypeAdapter(annotation).json_schema()
        resolved_name = name or getattr(annotation, "__name__", None) or "response"
        return cls(name=resolved_name, json_schema=schema, strict=strict)


LLMTextOutputFormat = Annotated[
    LLMTextFormat | LLMJsonFormat | LLMJsonSchemaFormat,
    Field(discriminator="type"),
]


class LLMReasoningOptions(Model):
    """Vendor-neutral reasoning controls supporting switch, effort, and budget."""

    enabled: StrictBool | None = None
    effort: NonEmpty | None = None
    budget_tokens: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _consistent_controls(self) -> LLMReasoningOptions:
        if self.enabled is False and (
            self.effort is not None or self.budget_tokens is not None
        ):
            raise ValueError(
                "Disabled reasoning cannot also specify effort or budget_tokens."
            )
        return self


class LLMAudioOutput(Model):
    """Vendor-neutral audio generation options validated by the target adapter."""

    voice: NonEmpty | dict[str, JsonValue]
    format: NonEmpty


class LLMImageOutput(Model):
    """Vendor-neutral image generation options validated by the target adapter."""

    size: NonEmpty | None = None
    quality: NonEmpty | None = None
    format: NonEmpty | None = None
    options: dict[str, JsonValue] = Field(default_factory=dict)


LLMOutputModality = Literal["text", "image", "audio"]


class LLMOutputOptions(Model):
    """Requested output modalities and per-modality generation options."""

    modalities: tuple[LLMOutputModality, ...] = ("text",)
    text_format: LLMTextOutputFormat = Field(default_factory=LLMTextFormat)
    audio: LLMAudioOutput | None = None
    image: LLMImageOutput | None = None

    @model_validator(mode="after")
    def _modality_options(self) -> LLMOutputOptions:
        if not self.modalities or len(set(self.modalities)) != len(self.modalities):
            raise ValueError("Output modalities must be nonempty and distinct.")
        if self.audio is not None and "audio" not in self.modalities:
            raise ValueError("Audio options require 'audio' in output modalities.")
        if self.image is not None and "image" not in self.modalities:
            raise ValueError("Image options require 'image' in output modalities.")
        return self


_RESERVED_OPTIONS = frozenset(
    {
        "model",
        "input",
        "messages",
        "contents",
        "instructions",
        "system",
        "system_instruction",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "max_output_tokens",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "stop",
        "stop_sequences",
        "modalities",
        "audio",
        "response_format",
        "text",
        "stream",
        "stream_options",
        "n",
        "extra_body",
        "api_key",
        "api_base",
        "base_url",
        "client",
        "timeout",
        "headers",
        "extra_headers",
        "num_retries",
        "max_retries",
        "fallbacks",
        "drop_params",
        "custom_llm_provider",
        "mock_response",
        "caching",
        "logger_fn",
    }
)


class LLMProviderOptions(Model):
    """Protocol-specific JSON options that cannot override normalized fields.

    These are API options, not credentials, SDK configuration, or Python objects.
    The adapter determines which options its endpoint and model can accept.
    """

    protocol: NonEmpty
    provider_id: NonEmpty | None = None
    values: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _reserved_fields(self) -> LLMProviderOptions:
        overlap = _RESERVED_OPTIONS.intersection(self.values)
        if overlap:
            raise ValueError(
                "Provider options cannot override normalized fields: "
                + ", ".join(sorted(overlap))
            )
        return self


class LLMRequest(Model):
    """One generation request with ordered input and per-call execution settings.

    model=None delegates model selection to an application resolver. Providers
    require a resolved model. instructions holds top-level system guidance;
    routing contains application hints only and is never encoded as API params.
    """

    model: NonEmpty | None = None
    instructions: StrictStr | tuple[TextContent, ...] | None = None
    input: tuple[LLMItem, ...] = Field(min_length=1)
    streaming: StrictBool = False
    routing: dict[str, JsonValue] = Field(default_factory=dict)
    reasoning: LLMReasoningOptions | None = None
    tools: tuple[LLMToolDefinition, ...] = ()
    tool_choice: LLMToolChoice | None = None
    parallel_tool_calls: StrictBool | None = None
    max_output_tokens: StrictInt | None = Field(default=None, gt=0)
    temperature: FiniteFloat | None = Field(default=None, ge=0, le=2)
    top_p: FiniteFloat | None = Field(default=None, ge=0, le=1)
    stop_sequences: tuple[NonEmpty, ...] | None = None
    output_options: LLMOutputOptions | None = None
    provider_options: LLMProviderOptions | None = None

    @model_validator(mode="after")
    def _validate_request(self) -> LLMRequest:
        if isinstance(self.instructions, tuple) and not self.instructions:
            raise ValueError("Structured instructions must be nonempty when provided.")
        if self.stop_sequences is not None and not self.stop_sequences:
            raise ValueError("stop_sequences must be nonempty when provided.")
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("Advertised Tool names must be unique.")
        if self.tool_choice == "required" and not self.tools:
            raise ValueError("Required Tool choice needs at least one advertised Tool.")
        if (
            isinstance(self.tool_choice, LLMNamedToolChoice)
            and self.tool_choice.name not in names
        ):
            raise ValueError("Named Tool choice must select an advertised Tool.")
        return self


class LLMUsage(Model):
    """Reported token counts; absent measurements remain None."""

    input_tokens: StrictInt | None = Field(default=None, ge=0)
    output_tokens: StrictInt | None = Field(default=None, ge=0)
    total_tokens: StrictInt | None = Field(default=None, ge=0)
    reasoning_tokens: StrictInt | None = Field(default=None, ge=0)
    cache_read_tokens: StrictInt | None = Field(default=None, ge=0)
    cache_write_tokens: StrictInt | None = Field(default=None, ge=0)
    native: dict[str, JsonValue] = Field(default_factory=dict)


LLMFinishReason = Literal["stop", "tool_calls", "length", "content_filter", "other"]


class LLMResponse(Model):
    """A terminal single-candidate response; output preserves the full item order.

    Request failures are raised by Providers. A truncated response can still
    contain output, with finish_reason='length'. Raw status/reason details may
    be retained in provider_metadata without changing the normalized reason.
    """

    model: NonEmpty
    output: tuple[LLMOutputItem, ...]
    finish_reason: LLMFinishReason
    usage: LLMUsage | None = None
    provider_response_id: NonEmpty | None = None
    provider_metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _assistant_output(self) -> LLMResponse:
        if any(
            isinstance(item, LLMMessage) and item.role != "assistant"
            for item in self.output
        ):
            raise ValueError("Model output messages must have the assistant role.")
        return self

    @property
    def text(self) -> str:
        """Concatenate visible assistant text, excluding reasoning and refusals."""
        return "".join(
            part.text
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if isinstance(part, TextContent)
        )

    @property
    def tool_calls(self) -> tuple[LLMToolCall, ...]:
        return tuple(item for item in self.output if isinstance(item, LLMToolCall))

    @property
    def reasoning(self) -> tuple[LLMReasoning, ...]:
        return tuple(item for item in self.output if isinstance(item, LLMReasoning))

    @property
    def media(self) -> tuple[LLMMediaContent, ...]:
        return tuple(
            part
            for item in self.output
            if isinstance(item, LLMMessage)
            for part in item.content
            if isinstance(part, (ImageContent, AudioContent, VideoContent, FileContent))
        )

    def parse(self, annotation: object, *, strict: bool = True) -> object:
        """Parse a complete response using a caller-owned Python annotation."""
        from .structured import parse_response

        return parse_response(self, annotation, strict=strict)

    def validate_output(self, text_format: LLMTextOutputFormat) -> JsonValue | None:
        """Validate generated JSON against a portable requested output format."""
        from .structured import validate_response

        return validate_response(self, text_format)


__all__ = [
    "LLMAudioOutput",
    "LLMFinishReason",
    "LLMImageOutput",
    "LLMJsonFormat",
    "LLMJsonSchemaFormat",
    "LLMNamedToolChoice",
    "LLMOutputModality",
    "LLMOutputOptions",
    "LLMProviderOptions",
    "LLMReasoningOptions",
    "LLMRequest",
    "LLMResponse",
    "LLMTextFormat",
    "LLMTextOutputFormat",
    "LLMToolChoice",
    "LLMToolDefinition",
    "LLMUsage",
]
