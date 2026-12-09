"""Tests for Embeddings, concurrency, resource lifecycle, errors, and import isolation."""

import asyncio
import contextlib
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from autoagent.agent.models import (
    EmbeddingItem,
    EmbeddingRequest,
    ImageContent,
    LLMMessage,
    LLMProviderOptions,
    LLMRequest,
    LLMStreamCompleted,
    LLMStreamDelta,
    TextContent,
    URLSource,
)
from autoagent.agent.providers import (
    EmbeddingProvider,
    HTTPEmbeddingProvider,
    HTTPLLMProvider,
    HTTPRequestSpec,
    OpenAIChatCompletionsAdapter,
    OpenAIEmbeddingsAdapter,
    ProviderAPIError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
    ProviderUnsupportedError,
)


async def test_embeddings_single_batch_float_base64_options_and_unsupported() -> None:
    captured: list[dict[str, Any]] = []

    responses = [
        httpx.Response(
            200,
            headers={"x-request-id": "emb-1"},
            json={
                "model": "text-embedding-3-small",
                "data": [{"index": 0, "embedding": [0.1, -0.2, 0.3]}],
                "usage": {"prompt_tokens": 5, "total_tokens": 5},
            },
        ),
        httpx.Response(
            200,
            headers={"x-request-id": "emb-2"},
            json={
                "model": "text-embedding-3-large",
                "data": [
                    {"index": 0, "embedding": "AAAA"},
                    {"index": 1, "embedding": "BBBB"},
                ],
                "usage": {"prompt_tokens": 11, "total_tokens": 11},
            },
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/embeddings"
        captured.append(json.loads(req.content))
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPEmbeddingProvider(
            OpenAIEmbeddingsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="emb-conn",
            client=client,
        )
        assert isinstance(provider, EmbeddingProvider)

        r1 = await provider.ainvoke(
            EmbeddingRequest(
                model="text-embedding-3-small",
                input="hello world",
                dimensions=3,
            )
        )
        r2 = await provider.ainvoke(
            EmbeddingRequest(
                model="text-embedding-3-large",
                input=("a", EmbeddingItem(content=(TextContent(text="b"),))),
                encoding_format="base64",
                user="u-1",
                provider_options=(
                    LLMProviderOptions(
                        protocol="openai.embeddings",
                        values={"extra_param": 1},
                    ),
                    LLMProviderOptions(
                        protocol="openai.embeddings",
                        provider_id="emb-conn",
                        values={"extra_param": 2},
                    ),
                ),
            )
        )

        # Multimodal EmbeddingItem must fail explicitly
        with pytest.raises(ProviderUnsupportedError):
            await provider.ainvoke(
                EmbeddingRequest(
                    model="text-embedding-3-small",
                    input=EmbeddingItem(
                        content=(
                            TextContent(text="img"),
                            ImageContent(
                                source=URLSource(url="https://example.com/x.png")
                            ),
                        )
                    ),
                )
            )

        # Unsupported task_type must fail explicitly
        with pytest.raises(ProviderUnsupportedError):
            await provider.ainvoke(
                EmbeddingRequest(
                    model="text-embedding-3-small",
                    input="hello",
                    task_type="RETRIEVAL_QUERY",
                )
            )

    assert captured[0] == {
        "model": "text-embedding-3-small",
        "input": "hello world",
        "dimensions": 3,
    }
    assert captured[1] == {
        "model": "text-embedding-3-large",
        "input": ["a", "b"],
        "encoding_format": "base64",
        "user": "u-1",
        "extra_param": 2,
    }

    assert r1.vectors[0].values == (0.1, -0.2, 0.3)
    assert r1.usage is not None
    assert r1.usage.input_tokens == 5
    assert r1.provider_metadata["request_id"] == "emb-1"

    assert r2.vectors[0].values == "AAAA"
    assert r2.vectors[1].values == "BBBB"


class _TrackingAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        delay: float = 0.0,
        fail_after: int | None = None,
    ) -> None:
        self._chunks = chunks
        self._delay = delay
        self._fail_after = fail_after
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._delay:
                await asyncio.sleep(self._delay)
            if self._fail_after is not None and idx == self._fail_after:
                raise httpx.ReadTimeout("stream read timed out")
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


async def test_concurrency_has_no_state_pollution() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        tag = body["messages"][0]["content"]
        if body["stream"]:
            chunks = [
                f'data: {{"id":"id-{tag}","model":"m","choices":[{{"index":0,"delta":{{"content":"{tag}-1"}},"finish_reason":null}}]}}\n\n'.encode(),
                f'data: {{"id":"id-{tag}","model":"m","choices":[{{"index":0,"delta":{{"content":"-{tag}-2"}},"finish_reason":null}}]}}\n\n'.encode(),
                f'data: {{"id":"id-{tag}","model":"m","choices":[{{"index":0,"delta":{{}},"finish_reason":"stop"}}]}}\n\n'.encode(),
                b"data: [DONE]\n\n",
            ]
            return httpx.Response(
                200,
                stream=_TrackingAsyncStream(chunks, delay=0.005),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "id": f"id-{tag}",
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": f"sync-{tag}"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )

        async def run_stream(tag: str) -> str:
            req = LLMRequest(
                model="m",
                input=(LLMMessage(role="user", content=(TextContent(text=tag),)),),
            )
            chunks = [c async for c in provider.astream(req)]
            assert isinstance(chunks[-1], LLMStreamCompleted)
            return chunks[-1].response.text

        async def run_invoke(tag: str) -> str:
            req = LLMRequest(
                model="m",
                input=(LLMMessage(role="user", content=(TextContent(text=tag),)),),
            )
            return (await provider.ainvoke(req)).text

        results = await asyncio.gather(
            run_stream("A"),
            run_stream("B"),
            run_stream("C"),
            run_invoke("D"),
            run_invoke("E"),
        )

    assert results == ["A-1-A-2", "B-1-B-2", "C-1-C-2", "sync-D", "sync-E"]


async def test_stream_resource_cleanup_on_success_error_early_close_and_cancel() -> (
    None
):
    streams: list[_TrackingAsyncStream] = []

    def handler(req: httpx.Request) -> httpx.Response:
        mode = json.loads(req.content)["messages"][0]["content"]
        if mode == "ok":
            stream = _TrackingAsyncStream(
                [
                    b'data: {"id":"1","model":"m","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n',
                    b'data: {"id":"1","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    b"data: [DONE]\n\n",
                ]
            )
        elif mode == "timeout":
            stream = _TrackingAsyncStream(
                [
                    b'data: {"id":"2","model":"m","choices":[{"index":0,"delta":{"content":"a"},"finish_reason":null}]}\n\n',
                    b"never-sent",
                ],
                fail_after=1,
            )
        elif mode == "early_close":
            stream = _TrackingAsyncStream(
                [
                    b'data: {"id":"3","model":"m","choices":[{"index":0,"delta":{"content":"first"},"finish_reason":null}]}\n\n',
                    b'data: {"id":"3","model":"m","choices":[{"index":0,"delta":{"content":"second"},"finish_reason":null}]}\n\n',
                ]
            )
        else:  # cancel
            stream = _TrackingAsyncStream(
                [
                    b'data: {"id":"4","model":"m","choices":[{"index":0,"delta":{"content":"slow"},"finish_reason":null}]}\n\n',
                    b'data: {"id":"4","model":"m","choices":[{"index":0,"delta":{"content":"later"},"finish_reason":null}]}\n\n',
                ],
                delay=5.0,
            )
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    def make_req(mode: str) -> LLMRequest:
        return LLMRequest(
            model="m",
            input=(LLMMessage(role="user", content=(TextContent(text=mode),)),),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )

        # 1. Normal completion closes stream
        _ = [c async for c in provider.astream(make_req("ok"))]
        assert streams[0].closed is True

        # 2. Mid-stream timeout closes stream and preserves cause
        with pytest.raises(ProviderTimeoutError) as timeout_err:
            _ = [c async for c in provider.astream(make_req("timeout"))]
        assert isinstance(timeout_err.value.__cause__, httpx.ReadTimeout)
        assert streams[1].closed is True

        # 3. Explicit early close releases stream
        async with contextlib.aclosing(
            provider.astream(make_req("early_close"))
        ) as gen:
            first = await anext(gen)
            assert isinstance(first, LLMStreamDelta)
        assert streams[2].closed is True

        # 4. Cancellation propagates CancelledError and still closes stream
        async def consume_slow() -> None:
            async for _ in provider.astream(make_req("cancel")):
                pass

        task = asyncio.create_task(consume_slow())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert streams[3].closed is True


async def test_client_ownership_owned_vs_borrowed() -> None:
    # Owned client is closed by provider.aclose() / context manager
    owned_provider = HTTPLLMProvider(
        OpenAIChatCompletionsAdapter(),
        base_url="https://api.example.com/v1",
    )
    assert owned_provider._client.is_closed is False
    async with owned_provider:
        assert owned_provider._client.is_closed is False
    assert owned_provider._client.is_closed is True

    # Borrowed client is NOT closed by provider.aclose() / context manager
    borrowed_client = httpx.AsyncClient(
        base_url="https://api.example.com/v1",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )
    try:
        async with HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            client=borrowed_client,
        ):
            pass
        assert borrowed_client.is_closed is False

        async with HTTPEmbeddingProvider(
            OpenAIEmbeddingsAdapter(),
            client=borrowed_client,
        ):
            pass
        assert borrowed_client.is_closed is False
    finally:
        await borrowed_client.aclose()
    assert borrowed_client.is_closed is True


async def test_error_classification_no_retries_credential_redaction_and_bug_propagation() -> (
    None
):
    call_count = 0
    secret_key = "sk-super-secret-token-12345"

    def make_provider(handler: Any) -> HTTPLLMProvider:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            api_key=secret_key,
            provider_id="conn-sec",
            client=client,
        )

    req = LLMRequest(
        model="m",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )

    # 1. Timeout -> ProviderTimeoutError, retryable=True, no implicit retry, no secret leak
    def timeout_handler(r: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        raise httpx.ReadTimeout(f"timed out with {secret_key}")

    p1 = make_provider(timeout_handler)
    assert secret_key not in repr(p1)
    with pytest.raises(ProviderTimeoutError) as t_err:
        await p1.ainvoke(req)
    assert call_count == 1
    assert t_err.value.retryable is True
    assert t_err.value.provider_id == "conn-sec"
    assert t_err.value.protocol == "openai.chat_completions"
    assert isinstance(t_err.value.__cause__, httpx.ReadTimeout)
    assert secret_key not in str(t_err.value)
    await p1._client.aclose()

    # 2. Network error -> ProviderNetworkError
    call_count = 0

    def net_handler(r: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        raise httpx.ConnectError("connection refused")

    p2 = make_provider(net_handler)
    with pytest.raises(ProviderNetworkError) as n_err:
        await p2.ainvoke(req)
    assert call_count == 1
    assert n_err.value.retryable is True
    assert isinstance(n_err.value.__cause__, httpx.ConnectError)
    await p2._client.aclose()

    # 3. HTTP 429 & 401 -> ProviderAPIError with status/request_id/retryable & redacted secret
    call_count = 0

    def http_err_handler(r: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                429,
                headers={"x-request-id": "req-429"},
                json={
                    "error": {
                        "message": f"Rate limit hit for {secret_key}",
                        "type": "rate_limit_error",
                        "code": "rate_limit_exceeded",
                    }
                },
            )
        return httpx.Response(
            401,
            headers={"x-request-id": "req-401"},
            json={"error": {"message": "Invalid auth", "type": "authentication_error"}},
        )

    p3 = make_provider(http_err_handler)
    with pytest.raises(ProviderAPIError) as e429:
        await p3.ainvoke(req)
    assert call_count == 1
    assert e429.value.status_code == 429
    assert e429.value.request_id == "req-429"
    assert e429.value.error_code == "rate_limit_exceeded"
    assert e429.value.retryable is True
    assert secret_key not in str(e429.value)

    with pytest.raises(ProviderAPIError) as e401:
        await p3.ainvoke(req)
    assert e401.value.status_code == 401
    assert e401.value.retryable is False
    await p3._client.aclose()

    # 4. Malformed JSON -> ProviderProtocolError
    p4 = make_provider(lambda _: httpx.Response(200, content=b"{not-json"))
    with pytest.raises(ProviderProtocolError) as p_err:
        await p4.ainvoke(req)
    assert isinstance(p_err.value.__cause__, ValueError)
    await p4._client.aclose()

    # 5. Unexpected programmer bug inside adapter must NOT be disguised as ProviderNetworkError
    class _BuggyAdapter:
        protocol = "buggy.protocol"

        def build_request(
            self,
            request: LLMRequest,
            *,
            stream: bool,
            provider_id: str | None = None,
        ) -> HTTPRequestSpec:
            return HTTPRequestSpec(method="POST", path="/bug", json_body={})

        def parse_response(self, payload: dict[str, Any], **kwargs: Any) -> Any:
            raise RuntimeError("adapter internal bug")

        def parse_stream(self, events: Any, **kwargs: Any) -> Any:
            raise RuntimeError("adapter internal bug")

        def parse_error(self, status_code: int, payload: Any, **kwargs: Any) -> Any:
            raise RuntimeError("adapter internal bug")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))
    ) as client:
        buggy_provider = HTTPLLMProvider(
            _BuggyAdapter(),
            base_url="https://api.example.com",
            client=client,
        )
        with pytest.raises(RuntimeError, match="adapter internal bug"):
            await buggy_provider.ainvoke(req)


def test_provider_import_isolation_and_no_core_runtime_dependency() -> None:
    script = """
import sys
import autoagent.agent as agent

assert agent.__all__ == ["__version__"]
assert "httpx" not in sys.modules
assert "autoagent.agent.providers" not in sys.modules
assert "autoagent.core" not in sys.modules

import autoagent.agent.models as models
assert "httpx" not in sys.modules
assert "autoagent.core" not in sys.modules

import autoagent.agent.providers as providers

forbidden = {"openai", "anthropic", "litellm", "google.genai", "autoagent.core"}
assert forbidden.isdisjoint(sys.modules), forbidden & set(sys.modules)
assert "HTTPLLMProvider" in providers.__all__
assert "OpenAIChatCompletionsAdapter" in providers.__all__
assert "OpenAIResponsesAdapter" in providers.__all__
assert "OpenAIEmbeddingsAdapter" in providers.__all__
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
