"""HTTPX-based LLM and Embedding providers and protocol adapters."""

from autoagent.agent.providers.base import (
    EmbeddingAdapter,
    EmbeddingProvider,
    HTTPRequestSpec,
    LLMAdapter,
    LLMProvider,
    merge_provider_options,
)
from autoagent.agent.providers.errors import (
    ProviderAPIError,
    ProviderError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
    ProviderUnsupportedError,
)
from autoagent.agent.providers.http import HTTPEmbeddingProvider, HTTPLLMProvider
from autoagent.agent.providers.openai_chat import OpenAIChatCompletionsAdapter
from autoagent.agent.providers.openai_embeddings import OpenAIEmbeddingsAdapter
from autoagent.agent.providers.openai_responses import OpenAIResponsesAdapter
from autoagent.agent.providers.sse import SSEEvent, SSEParser, iter_sse_events

__all__ = [
    "EmbeddingAdapter",
    "EmbeddingProvider",
    "HTTPEmbeddingProvider",
    "HTTPLLMProvider",
    "HTTPRequestSpec",
    "LLMAdapter",
    "LLMProvider",
    "OpenAIChatCompletionsAdapter",
    "OpenAIEmbeddingsAdapter",
    "OpenAIResponsesAdapter",
    "ProviderAPIError",
    "ProviderError",
    "ProviderNetworkError",
    "ProviderProtocolError",
    "ProviderTimeoutError",
    "ProviderUnsupportedError",
    "SSEEvent",
    "SSEParser",
    "iter_sse_events",
    "merge_provider_options",
]
