"""Native HTTPX-backed LLM and Embedding providers."""

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, Self

import httpx

from autoagent.agent.models import (
    EmbeddingRequest,
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
)
from autoagent.agent.providers.base import (
    EmbeddingAdapter,
    HTTPRequestSpec,
    LLMAdapter,
    extract_request_id,
)
from autoagent.agent.providers.errors import (
    ProviderError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from autoagent.agent.providers.sse import iter_sse_events

_AUTH_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)


def _resolve_url(base_url: str | None, client: httpx.AsyncClient, path: str) -> str:
    if path.startswith(("http://", "https://")):
        return path
    effective_base = base_url if base_url is not None else str(client.base_url)
    if not effective_base:
        raise ValueError("Either base_url or a client with base_url must be provided")
    return f"{effective_base.rstrip('/')}/{path.lstrip('/')}"


def _sanitize_url(url: str | None) -> str | None:
    if not url:
        return url
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return url
    if not parsed.userinfo:
        return url
    sanitized = parsed.copy_with(username="[REDACTED]", password=None)
    return str(sanitized)


def _collect_secrets(
    *,
    api_key: str | None,
    connection_headers: Mapping[str, str],
    client: httpx.AsyncClient,
    base_url: str | None,
) -> tuple[str, ...]:
    secrets: list[str] = []

    def add(value: str | None) -> None:
        if value and value not in secrets:
            secrets.append(value)

    add(api_key)

    for header_map in (connection_headers, client.headers):
        for name, value in header_map.items():
            if name.lower() in _AUTH_HEADER_NAMES and value:
                add(value)
                parts = value.split(None, 1)
                if len(parts) == 2 and parts[1]:
                    add(parts[1])

    for raw_url in (base_url, str(client.base_url) if str(client.base_url) else None):
        if not raw_url:
            continue
        try:
            parsed = httpx.URL(raw_url)
        except httpx.InvalidURL:
            continue
        if parsed.password:
            add(parsed.password)
        if parsed.userinfo:
            add(parsed.userinfo.decode("utf-8", errors="ignore"))

    # Replace longer secrets first so partial tokens do not leave fragments behind.
    return tuple(sorted(secrets, key=len, reverse=True))


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _redact_error(error: ProviderError, secrets: tuple[str, ...]) -> ProviderError:
    if not secrets:
        return error
    redacted_msg = _redact(error.message, secrets)
    if redacted_msg != error.message:
        error.message = redacted_msg
        error.args = (redacted_msg,)
    if error.error_code is not None:
        error.error_code = _redact(error.error_code, secrets)
    if error.error_type is not None:
        error.error_type = _redact(error.error_type, secrets)
    if error.request_id is not None:
        error.request_id = _redact(error.request_id, secrets)
    return error


def _decode_error_body(raw_body: bytes) -> Any:
    if not raw_body:
        return None
    try:
        return json.loads(raw_body)
    except ValueError:
        return raw_body.decode("utf-8", errors="replace")


def _build_http_request(
    *,
    client: httpx.AsyncClient,
    spec: HTTPRequestSpec,
    base_url: str | None,
    api_key: str | None,
    connection_headers: Mapping[str, str],
    timeout: httpx.Timeout | float | None,
) -> httpx.Request:
    url = _resolve_url(base_url, client, spec.path)
    headers = httpx.Headers({"Content-Type": "application/json"})
    for key, value in spec.headers.items():
        headers[key] = value
    for key, value in connection_headers.items():
        headers[key] = value

    if (
        api_key is not None
        and "authorization" not in headers
        and "authorization" not in client.headers
    ):
        headers["Authorization"] = f"Bearer {api_key}"

    request_kwargs: dict[str, Any] = {
        "headers": headers,
        "params": spec.query or None,
        "json": spec.json_body,
    }
    if timeout is not None:
        request_kwargs["timeout"] = timeout

    return client.build_request(spec.method, url, **request_kwargs)


def _validate_base_url(base_url: str | None, client: httpx.AsyncClient | None) -> None:
    if base_url is not None:
        return
    if client is not None and str(client.base_url):
        return
    raise ValueError("Either base_url or a client with base_url must be provided")


class HTTPLLMProvider:
    """HTTPX-based LLMProvider combining an AsyncClient with a stateless LLMAdapter."""

    def __init__(
        self,
        adapter: LLMAdapter,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        provider_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: httpx.Timeout | float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        _validate_base_url(base_url, client)
        self._adapter = adapter
        self._base_url = base_url
        self._api_key = api_key
        self._provider_id = provider_id
        self._headers = dict(headers) if headers is not None else {}
        self._timeout = timeout
        if client is None:
            self._client = httpx.AsyncClient(timeout=timeout)
            self._owns_client = True
        else:
            self._client = client
            self._owns_client = False

    @property
    def adapter(self) -> LLMAdapter:
        return self._adapter

    @property
    def protocol(self) -> str:
        return self._adapter.protocol

    @property
    def provider_id(self) -> str | None:
        return self._provider_id

    def _secrets(self) -> tuple[str, ...]:
        return _collect_secrets(
            api_key=self._api_key,
            connection_headers=self._headers,
            client=self._client,
            base_url=self._base_url,
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}("
            f"protocol={self._adapter.protocol!r}, "
            f"provider_id={self._provider_id!r}, "
            f"base_url={_sanitize_url(self._base_url)!r})"
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying AsyncClient if owned by this provider."""
        if self._owns_client:
            await self._client.aclose()

    async def ainvoke(self, request: LLMRequest) -> LLMResponse:
        """Execute a non-streaming LLM request regardless of ``request.streaming``."""
        spec = self._adapter.build_request(
            request,
            stream=False,
            provider_id=self._provider_id,
        )
        http_request = _build_http_request(
            client=self._client,
            spec=spec,
            base_url=self._base_url,
            api_key=self._api_key,
            connection_headers=self._headers,
            timeout=self._timeout,
        )
        try:
            response = await self._client.send(http_request)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                _redact(f"Request timed out: {exc}", self._secrets()),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(
                _redact(f"Network error during provider call: {exc}", self._secrets()),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc

        try:
            if response.status_code >= 400:
                payload = _decode_error_body(response.content)
                raise _redact_error(
                    self._adapter.parse_error(
                        response.status_code,
                        payload,
                        provider_id=self._provider_id,
                        response_headers=response.headers,
                    ),
                    self._secrets(),
                )

            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderProtocolError(
                    "Provider returned invalid JSON response",
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    status_code=response.status_code,
                    request_id=extract_request_id(response.headers),
                ) from exc

            if not isinstance(payload, dict):
                raise ProviderProtocolError(
                    "Provider response JSON root must be an object",
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    status_code=response.status_code,
                    request_id=extract_request_id(response.headers),
                )

            try:
                return self._adapter.parse_response(
                    payload,
                    request=request,
                    provider_id=self._provider_id,
                    response_headers=response.headers,
                )
            except ProviderError as exc:
                _redact_error(exc, self._secrets())
                raise
        finally:
            await response.aclose()

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """Execute a streaming LLM request regardless of ``request.streaming``."""
        return self._astream(request)

    async def _astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        spec = self._adapter.build_request(
            request,
            stream=True,
            provider_id=self._provider_id,
        )
        http_request = _build_http_request(
            client=self._client,
            spec=spec,
            base_url=self._base_url,
            api_key=self._api_key,
            connection_headers=self._headers,
            timeout=self._timeout,
        )
        try:
            response = await self._client.send(http_request, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                _redact(f"Streaming request timed out: {exc}", self._secrets()),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(
                _redact(
                    f"Network error starting provider stream: {exc}", self._secrets()
                ),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc

        try:
            if response.status_code >= 400:
                try:
                    raw_body = await response.aread()
                except httpx.TimeoutException as exc:
                    raise ProviderTimeoutError(
                        _redact(
                            f"Timed out reading error response: {exc}",
                            self._secrets(),
                        ),
                        provider_id=self._provider_id,
                        protocol=self._adapter.protocol,
                        request_id=extract_request_id(response.headers),
                    ) from exc
                except httpx.HTTPError as exc:
                    raise ProviderNetworkError(
                        _redact(
                            f"Network error reading error response: {exc}",
                            self._secrets(),
                        ),
                        provider_id=self._provider_id,
                        protocol=self._adapter.protocol,
                        request_id=extract_request_id(response.headers),
                    ) from exc

                payload = _decode_error_body(raw_body)
                raise _redact_error(
                    self._adapter.parse_error(
                        response.status_code,
                        payload,
                        provider_id=self._provider_id,
                        response_headers=response.headers,
                    ),
                    self._secrets(),
                )

            request_id = extract_request_id(response.headers)
            events = self._iter_sse(response, request_id=request_id)
            completed_seen = False

            try:
                async for chunk in self._adapter.parse_stream(
                    events,
                    request=request,
                    provider_id=self._provider_id,
                    response_headers=response.headers,
                ):
                    if completed_seen:
                        raise ProviderProtocolError(
                            "Stream emitted chunk after terminal completed event",
                            provider_id=self._provider_id,
                            protocol=self._adapter.protocol,
                            request_id=request_id,
                        )
                    if isinstance(chunk, LLMStreamCompleted):
                        completed_seen = True
                    yield chunk
            except ProviderError as exc:
                _redact_error(exc, self._secrets())
                raise

            if not completed_seen:
                raise ProviderProtocolError(
                    "Stream ended without terminal completed response",
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    request_id=request_id,
                )
        finally:
            await response.aclose()

    async def _iter_sse(
        self,
        response: httpx.Response,
        *,
        request_id: str | None,
    ) -> AsyncIterator[Any]:
        async def _raw_bytes() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    _redact(f"Stream read timed out: {exc}", self._secrets()),
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    request_id=request_id,
                ) from exc
            except httpx.HTTPError as exc:
                raise ProviderNetworkError(
                    _redact(
                        f"Network error during stream read: {exc}", self._secrets()
                    ),
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    request_id=request_id,
                ) from exc

        try:
            async for event in iter_sse_events(_raw_bytes()):
                yield event
        except UnicodeDecodeError as exc:
            raise ProviderProtocolError(
                "Invalid UTF-8 byte sequence in SSE stream",
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
                request_id=request_id,
            ) from exc


class HTTPEmbeddingProvider:
    """HTTPX-based EmbeddingProvider combining an AsyncClient with an EmbeddingAdapter."""

    def __init__(
        self,
        adapter: EmbeddingAdapter,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        provider_id: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: httpx.Timeout | float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        _validate_base_url(base_url, client)
        self._adapter = adapter
        self._base_url = base_url
        self._api_key = api_key
        self._provider_id = provider_id
        self._headers = dict(headers) if headers is not None else {}
        self._timeout = timeout
        if client is None:
            self._client = httpx.AsyncClient(timeout=timeout)
            self._owns_client = True
        else:
            self._client = client
            self._owns_client = False

    @property
    def adapter(self) -> EmbeddingAdapter:
        return self._adapter

    @property
    def protocol(self) -> str:
        return self._adapter.protocol

    @property
    def provider_id(self) -> str | None:
        return self._provider_id

    def _secrets(self) -> tuple[str, ...]:
        return _collect_secrets(
            api_key=self._api_key,
            connection_headers=self._headers,
            client=self._client,
            base_url=self._base_url,
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}("
            f"protocol={self._adapter.protocol!r}, "
            f"provider_id={self._provider_id!r}, "
            f"base_url={_sanitize_url(self._base_url)!r})"
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying AsyncClient if owned by this provider."""
        if self._owns_client:
            await self._client.aclose()

    async def ainvoke(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Execute a non-streaming embedding request."""
        spec = self._adapter.build_request(
            request,
            provider_id=self._provider_id,
        )
        http_request = _build_http_request(
            client=self._client,
            spec=spec,
            base_url=self._base_url,
            api_key=self._api_key,
            connection_headers=self._headers,
            timeout=self._timeout,
        )
        try:
            response = await self._client.send(http_request)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                _redact(f"Embedding request timed out: {exc}", self._secrets()),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderNetworkError(
                _redact(f"Network error during embedding call: {exc}", self._secrets()),
                provider_id=self._provider_id,
                protocol=self._adapter.protocol,
            ) from exc

        try:
            if response.status_code >= 400:
                payload = _decode_error_body(response.content)
                raise _redact_error(
                    self._adapter.parse_error(
                        response.status_code,
                        payload,
                        provider_id=self._provider_id,
                        response_headers=response.headers,
                    ),
                    self._secrets(),
                )

            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderProtocolError(
                    "Embedding provider returned invalid JSON response",
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    status_code=response.status_code,
                    request_id=extract_request_id(response.headers),
                ) from exc

            if not isinstance(payload, dict):
                raise ProviderProtocolError(
                    "Embedding response JSON root must be an object",
                    provider_id=self._provider_id,
                    protocol=self._adapter.protocol,
                    status_code=response.status_code,
                    request_id=extract_request_id(response.headers),
                )

            try:
                return self._adapter.parse_response(
                    payload,
                    request=request,
                    provider_id=self._provider_id,
                    response_headers=response.headers,
                )
            except ProviderError as exc:
                _redact_error(exc, self._secrets())
                raise
        finally:
            await response.aclose()
