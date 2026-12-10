"""Unit tests for HTTPLLMProvider, LLMAdapter composition, ownership, concurrency, and errors."""

import asyncio
import contextlib
import json
import subprocess
import sys
from collections.abc import AsyncIterator

import httpx
import pytest

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    TextContent,
)
from autoagent.agent.providers import (
    HTTPLLMProvider,
    HTTPRequestSpec,
    ProviderAPIError,
    ProviderError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
    SSEEvent,
)
from autoagent.core import JsonValue


class _TrackingStream(httpx.AsyncByteStream):
    """AsyncByteStream tracking close calls and supporting slow/cancelable yields."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self._chunks = chunks
        self._gate = gate
        self._started = started
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            yield chunk
            if idx == 0 and self._started is not None:
                self._started.set()
            if idx == 0 and self._gate is not None:
                await self._gate.wait()

    async def aclose(self) -> None:
        self.closed = True


class _DemoAdapter:
    """Minimal stateless test adapter using a simple JSON/SSE wire format."""

    def __init__(self, path: str = "demo/generate", header_tag: str = "demo") -> None:
        self.path = path
        self.header_tag = header_tag

    def build_request(self, request: LLMRequest, *, stream: bool) -> HTTPRequestSpec:
        first_text = ""
        if request.input and isinstance(request.input[0], LLMMessage):
            part = request.input[0].content[0]
            if isinstance(part, TextContent):
                first_text = part.text
        headers = {"X-Adapter": self.header_tag}
        if stream:
            headers["Accept"] = "text/event-stream"
        return HTTPRequestSpec(
            method="POST",
            path=self.path,
            body={"model": request.model, "prompt": first_text, "stream": stream},
            headers=headers,
            query={"mode": "stream" if stream else "sync"},
        )

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse:
        text = payload.get("text")
        if not isinstance(text, str):
            raise ProviderProtocolError("Missing text in response payload")
        model = payload.get("model")
        resolved_model = model if isinstance(model, str) else request.model
        return LLMResponse(
            model=resolved_model,
            output=[LLMMessage(role="assistant", content=[TextContent(text=text)])],
            finish_reason="stop",
            native={"adapter": self.header_tag},
        )

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]:
        pieces: list[str] = []
        completed = False
        async for event in events:
            if event.event == "error":
                raise ProviderAPIError("Remote stream error reported")
            data = json.loads(event.data)
            if event.event == "delta":
                pieces.append(data["delta"])
                yield LLMStreamDelta(
                    item_key="m0", kind="text", delta=data["delta"], content_index=0
                )
            elif event.event == "done":
                msg = LLMMessage(
                    role="assistant", content=[TextContent(text="".join(pieces))]
                )
                yield LLMStreamItem(item_key="m0", item=msg)
                yield LLMStreamCompleted(
                    response=LLMResponse(
                        model=data.get("model", request.model),
                        output=[msg],
                        finish_reason="stop",
                        native={"adapter": self.header_tag},
                    )
                )
                completed = True
        if not completed:
            raise ProviderProtocolError("Stream ended before terminal done event")


def _req(prompt: str, *, model: str = "model-a") -> LLMRequest:
    return LLMRequest(
        model=model,
        input=[LLMMessage(role="user", content=[TextContent(text=prompt)])],
    )


async def test_standard_ainvoke_request_details_and_multi_model() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"model": body["model"], "text": f"{body['model']}:{body['prompt']}"},
        )

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        headers={"Authorization": "Bearer test-token"},
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(_DemoAdapter(), client=client)
        r1 = await provider.ainvoke(_req("hi", model="model-a"))
        r2 = await provider.ainvoke(_req("bye", model="model-b"))

    assert r1.model == "model-a" and r1.text == "model-a:hi"
    assert r2.model == "model-b" and r2.text == "model-b:bye"
    assert len(captured) == 2
    assert captured[0].method == "POST"
    assert str(captured[0].url) == "https://api.example.com/v1/demo/generate?mode=sync"
    assert captured[0].headers["authorization"] == "Bearer test-token"
    assert captured[0].headers["x-adapter"] == "demo"
    assert json.loads(captured[0].content)["stream"] is False


async def test_streaming_astream_chunks_and_adapter_terminal_errors() -> None:
    streams: list[_TrackingStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["stream"] is True
        assert request.headers["accept"] == "text/event-stream"
        prompt = body["prompt"]
        if prompt == "ok":
            raw = (
                b'event: delta\ndata: {"delta": "Hel"}\n\n'
                b'event: delta\ndata: {"delta": "lo!"}\n\n'
                b'event: done\ndata: {"model": "model-a"}\n\n'
            )
            stream = _TrackingStream([raw[:17], raw[17:45], raw[45:]])
        elif prompt == "truncated":
            stream = _TrackingStream([b'event: delta\ndata: {"delta": "half"}\n\n'])
        else:
            stream = _TrackingStream(
                [b'event: error\ndata: {"code": "overloaded"}\n\n']
            )
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(_DemoAdapter(), client=client)

        chunks = [chunk async for chunk in provider.astream(_req("ok"))]
        assert isinstance(chunks[0], LLMStreamDelta) and chunks[0].delta == "Hel"
        assert isinstance(chunks[1], LLMStreamDelta) and chunks[1].delta == "lo!"
        assert isinstance(chunks[2], LLMStreamItem)
        assert isinstance(chunks[3], LLMStreamCompleted)
        assert chunks[3].response.text == "Hello!"

        with pytest.raises(ProviderProtocolError, match="terminal"):
            _ = [chunk async for chunk in provider.astream(_req("truncated"))]

        with pytest.raises(ProviderAPIError, match="Remote stream error"):
            _ = [chunk async for chunk in provider.astream(_req("remote-err"))]

    assert len(streams) == 3
    assert all(stream.closed for stream in streams)


async def test_shared_client_different_adapters_isolation_and_concurrency() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tag = request.headers["x-adapter"]
        assert request.headers["authorization"] == "Bearer shared-key"
        if body["stream"]:
            data = (
                f'event: delta\ndata: {{"delta": "{tag}:{body["prompt"]}"}}\n\n'
                f'event: done\ndata: {{"model": "{body["model"]}"}}\n\n'
            ).encode()
            return httpx.Response(200, stream=_TrackingStream([data[:12], data[12:]]))
        return httpx.Response(200, json={"text": f"{tag}:{body['prompt']}"})

    shared_adapter = _DemoAdapter(path="proto-a/chat", header_tag="proto-a")
    alt_adapter = _DemoAdapter(path="proto-b/responses", header_tag="proto-b")

    async with httpx.AsyncClient(
        base_url="https://gateway.example.com/v1/",
        headers={"Authorization": "Bearer shared-key"},
        transport=httpx.MockTransport(handler),
    ) as shared_client:
        p_a1 = HTTPLLMProvider(shared_adapter, client=shared_client)
        p_a2 = HTTPLLMProvider(shared_adapter, client=shared_client)
        p_b = HTTPLLMProvider(alt_adapter, client=shared_client)

        async def collect_stream(provider: HTTPLLMProvider, prompt: str) -> str:
            final = ""
            async for chunk in provider.astream(_req(prompt, model="m-stream")):
                if isinstance(chunk, LLMStreamCompleted):
                    final = chunk.response.text
            return final

        results = await asyncio.gather(
            p_a1.ainvoke(_req("one", model="m1")),
            p_a2.ainvoke(_req("two", model="m2")),
            p_b.ainvoke(_req("three", model="m3")),
            collect_stream(p_a1, "s1"),
            collect_stream(p_b, "s2"),
        )
        assert results[0].text == "proto-a:one"
        assert results[1].text == "proto-a:two"
        assert results[2].text == "proto-b:three"
        assert results[3] == "proto-a:s1"
        assert results[4] == "proto-b:s2"

        # Closing one borrowing provider must NOT close the shared client or break others.
        await p_a1.aclose()
        assert not shared_client.is_closed
        after_close = await p_b.ainvoke(_req("still-alive", model="m4"))
        assert after_close.text == "proto-b:still-alive"

    assert shared_client.is_closed


async def test_owned_client_lifecycle_headers_timeout_and_safe_repr() -> None:
    secret = "sk-super-secret-token"
    async with HTTPLLMProvider(
        _DemoAdapter(),
        base_url="https://user:pass@api.example.com/v1/",
        api_key=secret,
        headers={"X-Custom": "1"},
    ) as provider:
        assert provider._owns_client is True
        assert provider._client.headers["authorization"] == f"Bearer {secret}"
        assert provider._client.headers["x-custom"] == "1"
        assert provider._client.timeout == httpx.Timeout(5.0)
        rendered = repr(provider)
        assert secret not in rendered
        assert "pass" not in rendered

    assert provider._client.is_closed

    # Explicit Authorization header (any casing) takes precedence over api_key.
    custom = HTTPLLMProvider(
        _DemoAdapter(),
        base_url="https://api.example.com/v1/",
        api_key=secret,
        headers={"authorization": "Token explicit"},
        timeout=12.0,
    )
    try:
        assert custom._client.headers["authorization"] == "Token explicit"
        assert custom._client.timeout == httpx.Timeout(12.0)
    finally:
        await custom.aclose()
    assert custom._client.is_closed


async def test_stream_releases_response_on_cancel_and_early_close() -> None:
    gate = asyncio.Event()
    started = asyncio.Event()
    cancel_stream = _TrackingStream(
        [
            b'event: delta\ndata: {"delta": "first"}\n\n',
            b'event: done\ndata: {"model": "model-a"}\n\n',
        ],
        gate=gate,
        started=started,
    )
    early_stream = _TrackingStream(
        [
            b'event: delta\ndata: {"delta": "first"}\n\n',
            b'event: done\ndata: {"model": "model-a"}\n\n',
        ]
    )
    queue = iter([cancel_stream, early_stream])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=next(queue))

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(_DemoAdapter(), client=client)

        # 1. Task cancellation propagates CancelledError and closes response stream.
        async def consume_until_cancelled() -> None:
            async for _ in provider.astream(_req("cancel")):
                pass

        task = asyncio.create_task(consume_until_cancelled())
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancel_stream.closed is True

        # 2. Early exit with contextlib.aclosing releases response stream immediately.
        async with contextlib.aclosing(provider.astream(_req("early"))) as stream:
            first = await anext(stream)
            assert isinstance(first, LLMStreamDelta) and first.delta == "first"
        assert early_stream.closed is True


async def test_boundary_errors_secret_safety_and_adapter_bug_propagation() -> None:
    secret = "sk-never-leak-me"
    outcomes: list[httpx.Response | Exception] = [
        httpx.ConnectError(f"failed with {secret}"),
        httpx.ReadTimeout(f"timeout with {secret}"),
        httpx.Response(
            429,
            headers={"X-Request-Id": "req_429"},
            text=f"rate limit detail {secret}",
        ),
        httpx.Response(200, text="not-json"),
        httpx.Response(200, json=[1, 2, 3]),
        httpx.Response(200, stream=_TrackingStream([b"data: \xff\n\n"])),
        httpx.Response(200, json={"text": "ok"}),
    ]
    it = iter(outcomes)

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = next(it)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    class _BuggyAdapter(_DemoAdapter):
        def parse_response(
            self, payload: dict[str, JsonValue], *, request: LLMRequest
        ) -> LLMResponse:
            raise KeyError("programmer bug")

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        headers={"Authorization": f"Bearer {secret}"},
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(_DemoAdapter(), client=client)

        with pytest.raises(ProviderNetworkError) as net_err:
            await provider.ainvoke(_req("1"))
        assert secret not in str(net_err.value)
        assert net_err.value.__cause__ is None

        with pytest.raises(ProviderTimeoutError) as timeout_err:
            await provider.ainvoke(_req("2"))
        assert isinstance(timeout_err.value, ProviderNetworkError)
        assert secret not in str(timeout_err.value)

        with pytest.raises(ProviderAPIError) as api_err:
            await provider.ainvoke(_req("3"))
        assert api_err.value.status_code == 429
        assert api_err.value.request_id == "req_429"
        assert secret not in str(api_err.value)

        with pytest.raises(ProviderProtocolError):
            await provider.ainvoke(_req("4"))

        with pytest.raises(ProviderProtocolError):
            await provider.ainvoke(_req("5"))

        with pytest.raises(ProviderProtocolError):
            _ = [chunk async for chunk in provider.astream(_req("6"))]

        # Programmer bugs inside an adapter propagate naturally, never wrapped as ProviderError.
        buggy = HTTPLLMProvider(_BuggyAdapter(), client=client)
        with pytest.raises(KeyError, match="programmer bug") as bug_err:
            await buggy.ainvoke(_req("7"))
        assert not isinstance(bug_err.value, ProviderError)


def test_providers_import_isolation_and_public_exports() -> None:
    script = """
import sys
import autoagent.agent as agent

assert agent.__all__ == ["__version__"]
assert "httpx" not in sys.modules
assert "autoagent.agent.providers" not in sys.modules

import autoagent.agent.models as models
assert "httpx" not in sys.modules
assert "autoagent.agent.providers" not in sys.modules

import autoagent.agent.providers as providers

forbidden_sdks = {"openai", "anthropic", "google.genai", "litellm"}
assert forbidden_sdks.isdisjoint(sys.modules)
expected = {
    "HTTPLLMProvider",
    "HTTPRequestSpec",
    "LLMAdapter",
    "LLMProvider",
    "ProviderAPIError",
    "ProviderError",
    "ProviderNetworkError",
    "ProviderProtocolError",
    "ProviderTimeoutError",
    "SSEEvent",
    "iter_sse_events",
}
assert set(providers.__all__) == expected
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
