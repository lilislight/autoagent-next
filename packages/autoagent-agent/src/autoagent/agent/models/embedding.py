"""Multimodal embedding request and response contracts."""

from typing import Annotated, Any

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import LLMContent
from autoagent.agent.models.llm import LLMProviderOptions


class EmbeddingItem(Model):
    """Single multimodal embedding input item."""

    content: Annotated[tuple[LLMContent, ...], Field(min_length=1)]


type EmbeddingInput = (
    str
    | EmbeddingItem
    | Annotated[tuple[str | EmbeddingItem, ...], Field(min_length=1)]
)


class EmbeddingRequest(Model):
    """Vendor-neutral embedding request."""

    model: str
    input: EmbeddingInput
    dimensions: int | None = None
    encoding_format: str | None = None
    task_type: str | None = None
    user: str | None = None
    provider_options: tuple[LLMProviderOptions, ...] = ()


class EmbeddingVector(Model):
    """Single embedding vector returned for an input index."""

    index: int
    values: tuple[float, ...] | str


class EmbeddingUsage(Model):
    """Token usage statistics for an embedding call."""

    input_tokens: int | None = None
    total_tokens: int | None = None
    native: dict[str, Any] | None = None


class EmbeddingResponse(Model):
    """Embedding response containing vectors and optional metadata."""

    model: str
    vectors: tuple[EmbeddingVector, ...]
    usage: EmbeddingUsage | None = None
    provider_metadata: dict[str, Any] = Field(default_factory=dict)
