"""Bounded in-memory steering and inter-agent messages."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from time import time_ns
from typing import Protocol
from uuid import uuid4

from pydantic import Field

from autoagent.agent.models import LLMContent, LLMMessage, Model, TextContent


@dataclass(frozen=True, slots=True)
class MailboxLimits:
    """Per-mailbox capacity bounds aligned with V2 SignalLimits."""

    max_messages: int = 128
    max_message_bytes: int = 1_048_576
    max_mailbox_bytes: int = 8_388_608


class MailboxMessage(Model):
    """Unified message contract for user steering and inter-agent communication."""

    message_id: str = Field(default_factory=lambda: uuid4().hex)
    channel: str = "user"
    sender_id: str | None = None
    content: list[LLMContent]
    reply_requested: bool = False
    reply_to: str | None = None
    wait_timeout_seconds: float | None = None
    accepted_at_us: int = Field(default_factory=lambda: time_ns() // 1_000)
    accepted_sequence: int = 0


class Mailbox(Protocol):
    async def put(self, message: MailboxMessage) -> MailboxMessage: ...

    async def peek(
        self,
        *,
        channels: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[MailboxMessage]: ...

    async def drain(
        self,
        *,
        channels: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[MailboxMessage]: ...

    async def has_pending(
        self,
        *,
        channels: Sequence[str] | None = None,
    ) -> bool: ...


class InMemoryMailbox:
    """FIFO for a single event loop. Operations have no suspension points."""

    def __init__(self, limits: MailboxLimits = MailboxLimits()) -> None:
        self.limits = limits
        self._queue: list[tuple[MailboxMessage, int]] = []
        self._sequence = 0
        self._bytes = 0

    async def put(self, message: MailboxMessage) -> MailboxMessage:
        if not message.channel.strip() or not message.content:
            raise ValueError("Mailbox channel and content must be nonempty")
        if len(self._queue) >= self.limits.max_messages:
            raise ValueError("Mailbox message count exceeded")
        accepted = message.model_copy(
            update={"accepted_sequence": self._sequence + 1}, deep=True
        )
        size = len(accepted.model_dump_json().encode("utf-8"))
        if size > self.limits.max_message_bytes:
            raise ValueError("Message byte limit exceeded")
        if self._bytes + size > self.limits.max_mailbox_bytes:
            raise ValueError("Mailbox byte limit exceeded")
        self._queue.append((accepted, size))
        self._bytes += size
        self._sequence += 1
        return accepted.model_copy(deep=True)

    async def put_text(
        self,
        text: str,
        *,
        channel: str = "user",
        sender_id: str | None = None,
        reply_requested: bool = False,
        reply_to: str | None = None,
        wait_timeout_seconds: float | None = None,
    ) -> MailboxMessage:
        return await self.put(
            MailboxMessage(
                channel=channel,
                sender_id=sender_id,
                content=[TextContent(text=text)],
                reply_requested=reply_requested,
                reply_to=reply_to,
                wait_timeout_seconds=wait_timeout_seconds,
            )
        )

    def _select(
        self, channels: Sequence[str] | None, limit: int | None, *, consume: bool
    ) -> list[MailboxMessage]:
        selected = []
        remaining = []
        for message, size in self._queue:
            if (channels is None or message.channel in channels) and (
                limit is None or len(selected) < limit
            ):
                if consume:
                    self._bytes -= size
                    selected.append(message)
                else:
                    selected.append(message.model_copy(deep=True))
            elif consume:
                remaining.append((message, size))
        if consume:
            self._queue = remaining
        return selected

    async def peek(
        self, *, channels: Sequence[str] | None = None, limit: int | None = None
    ) -> list[MailboxMessage]:
        return self._select(channels, limit, consume=False)

    async def drain(
        self, *, channels: Sequence[str] | None = None, limit: int | None = None
    ) -> list[MailboxMessage]:
        return self._select(channels, limit, consume=True)

    async def has_pending(self, *, channels: Sequence[str] | None = None) -> bool:
        return any(
            channels is None or message.channel in channels
            for message, _ in self._queue
        )


def format_mailbox_message(message: MailboxMessage) -> LLMMessage:
    """Prepend routing metadata and retain all content blocks in order."""
    header: dict[str, object] = {
        "message_id": message.message_id,
        "from": message.sender_id or "user",
        "channel": message.channel,
    }
    if message.reply_requested:
        header["reply_requested"] = True
    if message.reply_to is not None:
        header["reply_to"] = message.reply_to
    if message.wait_timeout_seconds is not None:
        header["wait_timeout_seconds"] = message.wait_timeout_seconds
    prefix = TextContent(
        text="Incoming message " + json.dumps(header, ensure_ascii=False) + "\n"
    )
    return LLMMessage(role="user", content=[prefix, *message.content])
