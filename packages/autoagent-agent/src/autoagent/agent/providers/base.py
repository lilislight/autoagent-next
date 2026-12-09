"""Provider interfaces, protocol adapter contracts, and shared request helpers."""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from autoagent.agent.models import (
    EmbeddingRequest,
    EmbeddingResponse,
    LLMProviderOptions,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
)
from autoagent.agent.providers.errors import ProviderError
from autoagent.agent.providers.sse import SSEEvent


@dataclass(frozen=True, slots=True)
class HTTPRequestSpec:
    """Protocol-encoded HTTP request description returned by an Adapter."""

    method: str
    path: str
    json_body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    query: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class LLMProvider(Protocol):
    """Uniform async interface for invoking or streaming an LLM connection."""

    async def ainvoke(self, request: LLMRequest) -> LLMResponse: ...

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Uniform async interface for invoking an Embedding connection."""

    async def ainvoke(self, request: EmbeddingRequest) -> EmbeddingResponse: ...

    async def aclose(self) -> None: ...


class LLMAdapter(Protocol):
    """Stateless protocol adapter mapping unified LLM contracts to HTTP/SSE."""

    protocol: str

    def build_request(
        self,
        request: LLMRequest,
        *,
        stream: bool,
        provider_id: str | None = None,
    ) -> HTTPRequestSpec: ...

    def parse_response(
        self,
        payload: dict[str, Any],
        *,
        request: LLMRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> LLMResponse: ...

    def parse_stream(
        self,
        events: AsyncIterator[SSEEvent],
        *,
        request: LLMRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[LLMStreamChunk]: ...

    def parse_error(
        self,
        status_code: int,
        payload: Any,
        *,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> ProviderError: ...


class EmbeddingAdapter(Protocol):
    """Stateless protocol adapter mapping unified Embedding contracts to HTTP."""

    protocol: str

    def build_request(
        self,
        request: EmbeddingRequest,
        *,
        provider_id: str | None = None,
    ) -> HTTPRequestSpec: ...

    def parse_response(
        self,
        payload: dict[str, Any],
        *,
        request: EmbeddingRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> EmbeddingResponse: ...

    def parse_error(
        self,
        status_code: int,
        payload: Any,
        *,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> ProviderError: ...


def collect_provider_options(
    provider_options: tuple[LLMProviderOptions, ...],
    *,
    protocol: str,
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Collect shallow-merged option overrides matching ``protocol`` and ``provider_id``."""
    overrides: dict[str, Any] = {}
    for target_pid in (None, provider_id) if provider_id is not None else (None,):
        for option in provider_options:
            if option.protocol == protocol and option.provider_id == target_pid:
                overrides.update(option.values)
    return overrides


def merge_provider_options(
    body: dict[str, Any],
    provider_options: tuple[LLMProviderOptions, ...],
    *,
    protocol: str,
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Return a shallow-merged JSON body applying generic then connection-specific options."""
    return {
        **body,
        **collect_provider_options(
            provider_options,
            protocol=protocol,
            provider_id=provider_id,
        ),
    }


def extract_request_id(headers: Mapping[str, str] | None) -> str | None:
    """Extract a provider request identifier from HTTP response headers."""
    if not headers:
        return None
    for key, value in headers.items():
        if key.lower() in {"x-request-id", "openai-request-id", "request-id"}:
            return value
    return None


def is_retryable_status(status_code: int | None) -> bool:
    """Return a conservative retryability hint for an HTTP status code."""
    if status_code is None:
        return False
    return status_code in {408, 409, 429} or 500 <= status_code < 600
