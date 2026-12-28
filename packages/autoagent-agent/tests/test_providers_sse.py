"""Unit tests for protocol-agnostic SSE byte stream parsing."""

from collections.abc import AsyncIterator

import pytest

from autoagent.agent.providers import ProviderProtocolError, SSEEvent, iter_sse_events


async def _byte_stream(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


async def test_iter_sse_events_utf8_chunk_boundaries_line_endings_and_eof() -> None:
    payload = (
        b"\xef\xbb\xbf"  # UTF-8 BOM
        b": keep-alive heartbeat\n"
        b"event: message\r\n"
        b"id: 42\r\n"
        b"retry: 3000\r\n"
        b"data: \xe4\xbd\xa0\xe5\xa5\xbd\xf0\x9f\x98\x80\r\n"
        b"data: line 2\r\n"
        b"\r\n"
        b"data:  leading space kept\r"
        b"data\r"
        b"\r"
        b'data: {"raw": true}\n\n'
        b"data: [DONE]\n\n"
        b"data: trailing-without-blank-line"
    )
    # Split 1 byte at a time to stress incremental UTF-8 and CRLF boundaries.
    chunks = [payload[i : i + 1] for i in range(len(payload))]

    events = [event async for event in iter_sse_events(_byte_stream(chunks))]

    assert events == [
        SSEEvent(data="你好😀\nline 2", event="message"),
        SSEEvent(data=" leading space kept\n", event=None),
        SSEEvent(data='{"raw": true}', event=None),
        SSEEvent(data="[DONE]", event=None),
    ]


@pytest.mark.parametrize(
    "bad_chunks",
    [
        [b"data: ", b"\xff\xfe", b"\n\n"],
        [b"data: ok\n\n", b"data: \xe4\xbd"],  # truncated UTF-8 at EOF
    ],
)
async def test_iter_sse_events_invalid_utf8_raises_protocol_error(
    bad_chunks: list[bytes],
) -> None:
    with pytest.raises(ProviderProtocolError, match="UTF-8"):
        _ = [event async for event in iter_sse_events(_byte_stream(bad_chunks))]
