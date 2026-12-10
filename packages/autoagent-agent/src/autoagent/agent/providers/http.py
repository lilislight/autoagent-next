"""HTTPX-backed LLM provider and minimal HTTP protocol adapter contract."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Protocol, Self

import httpx

from autoagent.agent.models import LLMRequest, LLMResponse, LLMStreamChunk
from autoagent.agent.providers.errors import (
    ProviderAPIError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from autoagent.agent.providers.sse import SSEEvent, iter_sse_events
from autoagent.core import JsonValue

_REQUEST_ID_HEADERS = ("x-request-id", "openai-request-id", "request-id")


@dataclass
class HTTPRequestSpec:
    """HTTP request description produced by an LLMAdapter."""

    method: str
    path: str
    body: dict[str, JsonValue]
    headers: dict[str, str] = field(default_factory=dict)
    query: dict[str, JsonValue] = field(default_factory=dict)


class LLMAdapter(Protocol):
    """Minimal stateless protocol adapter for HTTP JSON and SSE LLM calls."""

    def build_request(
        self, request: LLMRequest, *, stream: bool
    ) -> HTTPRequestSpec: ...

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse: ...

    def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]: ...


def _extract_request_id(headers: httpx.Headers) -> str | None:
    for name in _REQUEST_ID_HEADERS:
        value = headers.get(name)
        if value:
            return value
    return None


def _http_status_error(response: httpx.Response) -> ProviderAPIError:
    return ProviderAPIError(
        f"Provider returned HTTP {response.status_code}",
        status_code=response.status_code,
        request_id=_extract_request_id(response.headers),
    )


async def _iter_response_bytes(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_bytes():
            yield chunk
    except httpx.TimeoutException:
        raise ProviderTimeoutError("Streaming request timed out") from None
    except httpx.HTTPError:
        raise ProviderNetworkError("Streaming request failed") from None


class HTTPLLMProvider:
    """Async LLMProvider composing an HTTPX AsyncClient with a protocol LLMAdapter."""

    def __init__(
        self,
        adapter: LLMAdapter,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._adapter = adapter
        if client is not None:
            self._client = client
            self._owns_client = False
            return

        client_headers = httpx.Headers(headers)
        if api_key is not None and "authorization" not in client_headers:
            client_headers["Authorization"] = f"Bearer {api_key}"

        kwargs: dict[str, Any] = {}
        if base_url is not None:
            kwargs["base_url"] = base_url
        if client_headers:
            kwargs["headers"] = client_headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        self._client = httpx.AsyncClient(**kwargs)
        self._owns_client = True

    def __repr__(self) -> str:
        return f"HTTPLLMProvider(adapter={type(self._adapter).__name__})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTPX client if owned by this provider."""
        if self._owns_client:
            await self._client.aclose()

    async def ainvoke(self, request: LLMRequest) -> LLMResponse:
        """Execute a single non-streaming HTTP JSON LLM request."""
        spec = self._adapter.build_request(request, stream=False)
        try:
            response = await self._client.request(
                spec.method,
                spec.path,
                json=spec.body,
                headers=spec.headers or None,
                params=spec.query or None,
            )
        except httpx.TimeoutException:
            raise ProviderTimeoutError("Request timed out") from None
        except httpx.HTTPError:
            raise ProviderNetworkError("HTTP request failed") from None

        if not response.is_success:
            raise _http_status_error(response)

        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            raise ProviderProtocolError("Response body is not valid JSON") from None

        if not isinstance(payload, dict):
            raise ProviderProtocolError("Response JSON body must be an object")

        return self._adapter.parse_response(payload, request=request)

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """Execute a streaming SSE LLM request and yield protocol-parsed chunks."""
        return self._astream(request)

    @asynccontextmanager
    async def _open_stream(
        self, spec: HTTPRequestSpec
    ) -> AsyncIterator[httpx.Response]:
        stream_cm = self._client.stream(
            spec.method,
            spec.path,
            json=spec.body,
            headers=spec.headers or None,
            params=spec.query or None,
        )
        try:
            response = await stream_cm.__aenter__()
        except httpx.TimeoutException:
            raise ProviderTimeoutError("Request timed out") from None
        except httpx.HTTPError:
            raise ProviderNetworkError("HTTP request failed") from None
        try:
            yield response
        finally:
            await stream_cm.__aexit__(None, None, None)

    async def _astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        spec = self._adapter.build_request(request, stream=True)
        async with self._open_stream(spec) as response:
            if not response.is_success:
                raise _http_status_error(response)
            events = iter_sse_events(_iter_response_bytes(response))
            try:
                chunks = self._adapter.parse_stream(events, request=request)
                try:
                    async for chunk in chunks:
                        yield chunk
                finally:
                    aclose = getattr(chunks, "aclose", None)
                    if aclose is not None:
                        await aclose()
            finally:
                await events.aclose()
