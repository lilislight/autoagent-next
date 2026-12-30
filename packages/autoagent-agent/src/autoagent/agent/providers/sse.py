"""Protocol-agnostic Server-Sent Events (SSE) parser."""

import codecs
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from autoagent.agent.providers.errors import ProviderProtocolError

_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")


@dataclass
class SSEEvent:
    """Single parsed Server-Sent Event without vendor payload interpretation."""

    data: str
    event: str | None = None


class _SSEParser:
    """Incremental UTF-8 SSE parser handling arbitrary chunk and line boundaries."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._line_buf = ""
        self._pending_cr = False
        self._started = False
        self._event_type: str | None = None
        self._data_lines: list[str] = []

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        if not chunk:
            return []
        try:
            text = self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError:
            raise ProviderProtocolError(
                "Invalid UTF-8 sequence in SSE stream"
            ) from None
        return self._feed_text(text)

    def finish(self) -> list[SSEEvent]:
        try:
            text = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            raise ProviderProtocolError(
                "Invalid UTF-8 sequence in SSE stream"
            ) from None
        events = self._feed_text(text) if text else []
        if self._line_buf:
            self._process_line(self._line_buf)
            self._line_buf = ""
        return events

    def _feed_text(self, text: str) -> list[SSEEvent]:
        if not text:
            return []
        if not self._started:
            self._started = True
            text = text.removeprefix("\ufeff")
            if not text:
                return []

        if self._pending_cr:
            self._pending_cr = False
            text = text.removeprefix("\n")
            if not text:
                return []

        events: list[SSEEvent] = []
        if text.endswith("\r"):
            self._pending_cr = True
        parts = _LINE_ENDING_RE.split(self._line_buf + text)
        self._line_buf = parts.pop()

        for line in parts:
            dispatched = self._process_line(line)
            if dispatched is not None:
                events.append(dispatched)
        return events

    def _process_line(self, line: str) -> SSEEvent | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None

        field_name, sep, value = line.partition(":")
        value = value.removeprefix(" ") if sep else ""

        if field_name == "data":
            self._data_lines.append(value)
        elif field_name == "event":
            self._event_type = value
        return None

    def _dispatch(self) -> SSEEvent | None:
        if not self._data_lines:
            self._event_type = None
            return None
        event = SSEEvent(
            data="\n".join(self._data_lines),
            event=self._event_type,
        )
        self._data_lines.clear()
        self._event_type = None
        return event


async def iter_sse_events(chunks: AsyncIterator[bytes]) -> AsyncIterator[SSEEvent]:
    """Parse an async byte stream into protocol-agnostic SSEEvent objects."""
    parser = _SSEParser()
    async for chunk in chunks:
        for event in parser.feed(chunk):
            yield event
    for event in parser.finish():
        yield event
