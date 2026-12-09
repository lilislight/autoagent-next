"""Unit tests for the protocol-agnostic SSE parser."""

from collections.abc import AsyncIterator

from autoagent.agent.providers import SSEEvent, SSEParser, iter_sse_events


async def _chunked(payload: bytes, size: int) -> AsyncIterator[bytes]:
    for idx in range(0, len(payload), size):
        yield payload[idx : idx + size]


async def test_sse_parser_handles_chunk_boundaries_utf8_comments_and_multiline_data() -> (
    None
):
    raw = (
        b"\xef\xbb\xbf"
        b": heartbeat comment\r\n"
        b"event: response.output_text.delta\r\n"
        b"id: evt-1\r\n"
        b"retry: 1500\r\n"
        b"data: line 1 \xe4\xb8\xad\xe6\x96\x87\r\n"
        b"data:  line 2 \xf0\x9f\x9a\x80\r\n"
        b"\r\n"
        b": another comment\n"
        b"\n"
        b"data: [DONE]\n\n"
    )

    # Feed 1 byte at a time to stress mid-UTF-8 and mid-CRLF chunk splitting.
    events = [event async for event in iter_sse_events(_chunked(raw, 1))]

    assert events == [
        SSEEvent(
            event="response.output_text.delta",
            data="line 1 中文\n line 2 🚀",
            id="evt-1",
            retry=1500,
        ),
        SSEEvent(
            event=None,
            data="[DONE]",
            id="evt-1",
            retry=None,
        ),
    ]


def test_sse_parser_handles_cr_endings_and_unterminated_trailing_event() -> None:
    parser = SSEParser()
    events = parser.feed(b"event: custom\rdata: part1\r\r")
    assert events == [SSEEvent(event="custom", data="part1")]

    # Unterminated event without blank line at EOF must not be dispatched.
    assert parser.feed(b"data: truncated") == []
    assert parser.finish() == []
