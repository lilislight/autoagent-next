"""Protocol-agnostic Server-Sent Events (SSE) parser."""

import codecs
from collections.abc import AsyncIterator
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """Single parsed Server-Sent Event without vendor payload interpretation."""

    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None


class SSEParser:
    """Incremental UTF-8 SSE parser handling arbitrary chunk and line boundaries."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._line_buf = ""
        self._pending_cr = False
        self._started = False
        self._event_type: str | None = None
        self._data_lines: list[str] = []
        self._last_event_id: str | None = None
        self._retry: int | None = None

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        """Feed raw bytes from the HTTP stream and return any completed SSE events."""
        if not chunk:
            return []
        text = self._decoder.decode(chunk, final=False)
        return self._feed_text(text)

    def finish(self) -> list[SSEEvent]:
        """Flush decoder state at EOF; incomplete trailing events are not dispatched."""
        text = self._decoder.decode(b"", final=True)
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
            if text.startswith("\ufeff"):
                text = text[1:]
                if not text:
                    return []

        events: list[SSEEvent] = []
        idx = 0
        length = len(text)

        if self._pending_cr:
            self._pending_cr = False
            if text[0] == "\n":
                idx = 1

        while idx < length:
            ch = text[idx]
            if ch == "\r":
                line = self._line_buf
                self._line_buf = ""
                dispatched = self._process_line(line)
                if dispatched is not None:
                    events.append(dispatched)
                if idx + 1 < length:
                    if text[idx + 1] == "\n":
                        idx += 2
                    else:
                        idx += 1
                else:
                    self._pending_cr = True
                    idx += 1
            elif ch == "\n":
                line = self._line_buf
                self._line_buf = ""
                dispatched = self._process_line(line)
                if dispatched is not None:
                    events.append(dispatched)
                idx += 1
            else:
                next_cr = text.find("\r", idx)
                next_lf = text.find("\n", idx)
                if next_cr == -1 and next_lf == -1:
                    self._line_buf += text[idx:]
                    break
                if next_cr == -1:
                    end = next_lf
                elif next_lf == -1:
                    end = next_cr
                else:
                    end = min(next_cr, next_lf)
                self._line_buf += text[idx:end]
                idx = end

        return events

    def _process_line(self, line: str) -> SSEEvent | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None

        if ":" in line:
            field_name, value = line.split(":", 1)
            value = value.removeprefix(" ")
        else:
            field_name, value = line, ""

        if field_name == "data":
            self._data_lines.append(value)
        elif field_name == "event":
            self._event_type = value
        elif field_name == "id":
            if "\x00" not in value:
                self._last_event_id = value
        elif field_name == "retry" and value.isdigit():
            self._retry = int(value)
        return None

    def _dispatch(self) -> SSEEvent | None:
        if not self._data_lines:
            self._event_type = None
            self._retry = None
            return None

        event = SSEEvent(
            data="\n".join(self._data_lines),
            event=self._event_type,
            id=self._last_event_id,
            retry=self._retry,
        )
        self._data_lines.clear()
        self._event_type = None
        self._retry = None
        return event


async def iter_sse_events(chunks: AsyncIterator[bytes]) -> AsyncIterator[SSEEvent]:
    """Parse an async byte stream into protocol-agnostic SSEEvent objects."""
    parser = SSEParser()
    async for chunk in chunks:
        for event in parser.feed(chunk):
            yield event
    for event in parser.finish():
        yield event
