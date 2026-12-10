"""Text embedding request and response contracts."""

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.llm import LLMUsage
from autoagent.core import JsonValue


class EmbeddingRequest(Model):
    """Batch text embedding request."""

    model: str
    input: list[str]
    dimensions: int | None = None
    provider_options: dict[str, JsonValue] = Field(default_factory=dict)


class EmbeddingResponse(Model):
    """Batch text embedding response."""

    model: str
    vectors: list[list[float]]
    usage: LLMUsage | None = None
    native: dict[str, JsonValue] | None = None
