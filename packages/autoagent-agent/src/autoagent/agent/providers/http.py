"""Native HTTPX-backed LLM and Embedding providers."""

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, NoReturn, Protocol, Self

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
from autoagent.agent.providers.sse import SSEEvent, SSEParser

_AUTH_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "api-key", "x-auth-token"}
)


class _ErrorAdapter(Protocol):
    def parse_error(
        self,
        status_code: int,
        payload: Any,
        *,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> ProviderError: ...


class _JSONAdapter[ReqT, RespT](_ErrorAdapter, Protocol):
    def parse_response(
        self,
        payload: dict[str, Any],
        *,
        request: ReqT,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> RespT: ...


def _sanitize_url(url: str | None) -> str | None:
    if not url:
        return url
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return url
    return (
        str(parsed.copy_with(username="[REDACTED]", password=None))
        if parsed.userinfo
        else url
    )


def _collect_secrets(
    *,
    api_key: str | None,
    header_maps: tuple[Mapping[str, str], ...],
    urls: tuple[str | None, ...],
) -> tuple[str, ...]:
    secrets: list[str] = []

    def add(value: str | None) -> None:
        if value and value not in secrets:
            secrets.append(value)

    add(api_key)
    for header_map in header_maps:
        for name, value in header_map.items():
            if name.lower() in _AUTH_HEADERS and value:
                add(value)
                parts = value.split(None, 1)
                if len(parts) == 2 and parts[1]:
                    add(parts[1])

    for raw_url in urls:
        if not raw_url:
            continue
        try:
            parsed = httpx.URL(raw_url)
        except httpx.InvalidURL:
            continue
        add(parsed.password)
        if parsed.userinfo:
            add(parsed.userinfo.decode("utf-8", errors="ignore"))

    return tuple(sorted(secrets, key=len, reverse=True))


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def _redact_error(error: ProviderError, secrets: tuple[str, ...]) -> ProviderError:
    if not secrets:
        return error
    redacted = _redact(error.message, secrets)
    if redacted != error.message:
        error.message = redacted
        error.args = (redacted,)
    for attr in ("error_code", "error_type", "request_id"):
        val = getattr(error, attr)
        if val is not None:
            setattr(error, attr, _redact(val, secrets))
    return error


def _decode_error_body(raw_body: bytes) -> Any:
    if not raw_body:
        return None
    try:
        return json.loads(raw_body)
    except ValueError:
        return raw_body.decode("utf-8", errors="replace")


def _parse_base_url(raw: str) -> httpx.URL:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("base_url must be a non-empty http(s) URL")
    try:
        parsed = httpx.URL(cleaned)
    except httpx.InvalidURL as exc:
        raise ValueError(f"Invalid base_url: {exc}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        raise ValueError("base_url must include an http(s) scheme and host")
    return parsed


class _HTTPConnection:
    """Internal composition helper sharing HTTPX client lifecycle and error handling."""

    def __init__(
        self,
        *,
        protocol: str,
        base_url: str | None,
        api_key: str | None,
        provider_id: str | None,
        headers: Mapping[str, str] | None,
        timeout: httpx.Timeout | float | None,
        client: httpx.AsyncClient | None,
    ) -> None:
        if base_url is not None:
            parsed_base = _parse_base_url(base_url)
            self._base_url_obj: httpx.URL | None = parsed_base
            normalized_base: str | None = str(parsed_base)
        else:
            if client is None or not str(client.base_url).strip():
                raise ValueError(
                    "Either base_url or a client with base_url must be provided"
                )
            _parse_base_url(str(client.base_url))
            self._base_url_obj = None
            normalized_base = None
        self.protocol = protocol
        self.base_url = normalized_base
        self.api_key = api_key
        self.provider_id = provider_id
        self.headers = dict(headers) if headers is not None else {}
        self.timeout = timeout
        self._owns_client = client is None
        self.client = httpx.AsyncClient(timeout=timeout) if client is None else client

    def format_repr(self, class_name: str) -> str:
        return (
            f"{class_name}(protocol={self.protocol!r}, "
            f"provider_id={self.provider_id!r}, "
            f"base_url={_sanitize_url(self.base_url)!r})"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def secrets(
        self, extra_headers: Mapping[str, str] | None = None
    ) -> tuple[str, ...]:
        maps = (
            (self.headers, self.client.headers, extra_headers)
            if extra_headers
            else (self.headers, self.client.headers)
        )
        return _collect_secrets(
            api_key=self.api_key,
            header_maps=maps,
            urls=(self.base_url, str(self.client.base_url) or None),
        )

    def protocol_error(
        self,
        message: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> ProviderProtocolError:
        return ProviderProtocolError(
            message,
            provider_id=self.provider_id,
            protocol=self.protocol,
            status_code=status_code,
            request_id=request_id,
        )

    def raise_transport_error(
        self,
        exc: httpx.HTTPError,
        *,
        action: str,
        secrets: tuple[str, ...],
        request_id: str | None = None,
    ) -> NoReturn:
        raw_msg = str(exc)
        err_cls = (
            ProviderTimeoutError
            if isinstance(exc, httpx.TimeoutException)
            else ProviderNetworkError
        )
        error = err_cls(
            _redact(f"{action}: {raw_msg}", secrets),
            provider_id=self.provider_id,
            protocol=self.protocol,
            request_id=request_id,
        )
        cause = None if any(s in raw_msg for s in secrets) else exc
        raise error from cause

    def build_request(self, spec: HTTPRequestSpec) -> httpx.Request:
        target = httpx.URL(spec.path)
        if target.scheme in {"http", "https"} and target.host:
            url = target.copy_with(query=None)
            params = target.params
        else:
            base = (
                self._base_url_obj
                if self._base_url_obj is not None
                else self.client.base_url
            )
            base_raw_path = base.copy_with(query=None).raw_path
            rel_raw_path = target.copy_with(query=None).raw_path.lstrip(b"/")
            joined_raw_path = (
                base_raw_path.rstrip(b"/") + b"/" + rel_raw_path
                if rel_raw_path
                else base_raw_path
            )
            url = base.copy_with(raw_path=joined_raw_path, query=None)
            params = base.params.merge(target.params)
        if spec.query:
            params = params.merge(spec.query)

        headers = httpx.Headers({"Content-Type": "application/json"})
        for key, value in spec.headers.items():
            headers[key] = value
        for key, value in self.headers.items():
            headers[key] = value
        if (
            self.api_key is not None
            and "authorization" not in headers
            and "authorization" not in self.client.headers
        ):
            headers["Authorization"] = f"Bearer {self.api_key}"

        kwargs: dict[str, Any] = {
            "headers": headers,
            "params": params or None,
            "json": spec.json_body,
        }
        if self.timeout is not None:
            kwargs["timeout"] = self.timeout
        return self.client.build_request(spec.method, url, **kwargs)

    async def send(
        self, spec: HTTPRequestSpec, *, stream: bool, secrets: tuple[str, ...]
    ) -> httpx.Response:
        try:
            return await self.client.send(self.build_request(spec), stream=stream)
        except httpx.HTTPError as exc:
            self.raise_transport_error(
                exc,
                action="Streaming request failed" if stream else "Request failed",
                secrets=secrets,
            )

    async def raise_for_status(
        self,
        response: httpx.Response,
        *,
        adapter: _ErrorAdapter,
        secrets: tuple[str, ...],
        stream: bool = False,
    ) -> None:
        if response.status_code < 400:
            return
        if stream:
            try:
                raw_body = await response.aread()
            except httpx.HTTPError as exc:
                self.raise_transport_error(
                    exc,
                    action="Failed reading error response",
                    secrets=secrets,
                    request_id=extract_request_id(response.headers),
                )
        else:
            raw_body = response.content

        err = adapter.parse_error(
            response.status_code,
            _decode_error_body(raw_body),
            provider_id=self.provider_id,
            response_headers=response.headers,
        )
        raise _redact_error(err, secrets)

    async def send_json[ReqT, RespT](
        self,
        spec: HTTPRequestSpec,
        *,
        request: ReqT,
        adapter: _JSONAdapter[ReqT, RespT],
    ) -> RespT:
        secrets = self.secrets(spec.headers)
        response = await self.send(spec, stream=False, secrets=secrets)
        try:
            await self.raise_for_status(
                response, adapter=adapter, secrets=secrets, stream=False
            )
            request_id = extract_request_id(response.headers)
            try:
                payload = response.json()
            except ValueError as exc:
                raise self.protocol_error(
                    "Provider returned invalid JSON response",
                    status_code=response.status_code,
                    request_id=request_id,
                ) from exc

            if not isinstance(payload, dict):
                raise self.protocol_error(
                    "Provider response JSON root must be an object",
                    status_code=response.status_code,
                    request_id=request_id,
                )

            try:
                return adapter.parse_response(
                    payload,
                    request=request,
                    provider_id=self.provider_id,
                    response_headers=response.headers,
                )
            except ProviderError as exc:
                _redact_error(exc, secrets)
                raise
        finally:
            await response.aclose()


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
        self._adapter = adapter
        self._conn = _HTTPConnection(
            protocol=adapter.protocol,
            base_url=base_url,
            api_key=api_key,
            provider_id=provider_id,
            headers=headers,
            timeout=timeout,
            client=client,
        )

    @property
    def adapter(self) -> LLMAdapter:
        return self._adapter

    @property
    def protocol(self) -> str:
        return self._adapter.protocol

    @property
    def provider_id(self) -> str | None:
        return self._conn.provider_id

    @property
    def _client(self) -> httpx.AsyncClient:
        return self._conn.client

    def __repr__(self) -> str:
        return self._conn.format_repr(type(self).__name__)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying AsyncClient if owned by this provider."""
        await self._conn.aclose()

    async def ainvoke(self, request: LLMRequest) -> LLMResponse:
        """Execute a non-streaming LLM request regardless of ``request.streaming``."""
        spec = self._adapter.build_request(
            request, stream=False, provider_id=self._conn.provider_id
        )
        return await self._conn.send_json(spec, request=request, adapter=self._adapter)

    def astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """Execute a streaming LLM request regardless of ``request.streaming``."""
        return self._astream(request)

    async def _astream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        spec = self._adapter.build_request(
            request, stream=True, provider_id=self._conn.provider_id
        )
        secrets = self._conn.secrets(spec.headers)
        response = await self._conn.send(spec, stream=True, secrets=secrets)
        try:
            await self._conn.raise_for_status(
                response, adapter=self._adapter, secrets=secrets, stream=True
            )
            request_id = extract_request_id(response.headers)
            events = self._iter_sse(response, request_id=request_id, secrets=secrets)
            completed_seen = False
            try:
                async for chunk in self._adapter.parse_stream(
                    events,
                    request=request,
                    provider_id=self._conn.provider_id,
                    response_headers=response.headers,
                ):
                    if completed_seen:
                        raise self._conn.protocol_error(
                            "Stream emitted chunk after terminal completed event",
                            request_id=request_id,
                        )
                    if isinstance(chunk, LLMStreamCompleted):
                        completed_seen = True
                    yield chunk
            except ProviderError as exc:
                _redact_error(exc, secrets)
                raise

            if not completed_seen:
                raise self._conn.protocol_error(
                    "Stream ended without terminal completed response",
                    request_id=request_id,
                )
        finally:
            await response.aclose()

    async def _iter_sse(
        self,
        response: httpx.Response,
        *,
        request_id: str | None,
        secrets: tuple[str, ...],
    ) -> AsyncIterator[SSEEvent]:
        parser = SSEParser()
        try:
            async for chunk in response.aiter_bytes():
                for event in parser.feed(chunk):
                    yield event
            for event in parser.finish():
                yield event
        except httpx.HTTPError as exc:
            self._conn.raise_transport_error(
                exc, action="Stream read failed", secrets=secrets, request_id=request_id
            )
        except UnicodeDecodeError as exc:
            raise self._conn.protocol_error(
                "Invalid UTF-8 byte sequence in SSE stream", request_id=request_id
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
        self._adapter = adapter
        self._conn = _HTTPConnection(
            protocol=adapter.protocol,
            base_url=base_url,
            api_key=api_key,
            provider_id=provider_id,
            headers=headers,
            timeout=timeout,
            client=client,
        )

    @property
    def adapter(self) -> EmbeddingAdapter:
        return self._adapter

    @property
    def protocol(self) -> str:
        return self._adapter.protocol

    @property
    def provider_id(self) -> str | None:
        return self._conn.provider_id

    @property
    def _client(self) -> httpx.AsyncClient:
        return self._conn.client

    def __repr__(self) -> str:
        return self._conn.format_repr(type(self).__name__)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying AsyncClient if owned by this provider."""
        await self._conn.aclose()

    async def ainvoke(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Execute a non-streaming embedding request."""
        spec = self._adapter.build_request(request, provider_id=self._conn.provider_id)
        return await self._conn.send_json(spec, request=request, adapter=self._adapter)
