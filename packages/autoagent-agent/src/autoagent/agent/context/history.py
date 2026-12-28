"""Atomic history boundaries and visible input estimates."""

import json
from collections.abc import Sequence
from hashlib import sha256
from math import ceil

from pydantic import JsonValue

from autoagent.agent.models import (
    LLMItem,
    LLMMessage,
    LLMReasoning,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    Model,
    TextContent,
)


class TokenAnchor(Model):
    """Cached token measurement anchored to one completed LLM request prefix."""

    fingerprint: str
    input_tokens: int
    item_count: int
    ephemeral_tokens: int = 0


def request_fingerprint(
    *,
    model: str,
    instructions: str | None,
    tools: Sequence[LLMToolDefinition],
    output_schema: dict[str, JsonValue] | None,
) -> str:
    """Hash only the stable prefix, before adding request-local injections."""
    prefix = {
        "model": model,
        "instructions": instructions,
        "tools": [tool.model_dump(mode="json") for tool in tools],
        "output_schema": output_schema,
    }
    encoded = json.dumps(
        prefix, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return sha256(encoded.encode("utf-8")).hexdigest()


def _visible_json(item: LLMItem) -> str:
    data = item.model_dump(exclude={"native", "content"}, exclude_none=True)
    if isinstance(item, (LLMMessage, LLMToolResult)):
        data["content"] = [
            part.model_dump(exclude={"native", "data"}) for part in item.content
        ]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def estimate_item_tokens(
    items: Sequence[LLMItem], *, chars_per_token: float = 4.0
) -> int:
    """Estimate visible JSON plus a fixed charge per media block."""
    if not chars_per_token > 0:
        raise ValueError("chars_per_token must be positive")
    chars = media = 0
    for item in items:
        chars += len(_visible_json(item))
        if isinstance(item, (LLMMessage, LLMToolResult)):
            media += sum(not isinstance(part, TextContent) for part in item.content)
    return ceil(chars / chars_per_token) + 1000 * media


def _units(history: Sequence[LLMItem], repair: str | None) -> list[list[LLMItem]]:
    units: list[list[LLMItem]] = []
    unit: list[LLMItem] = []
    pending: dict[str, LLMToolCall] = {}

    def close() -> None:
        nonlocal unit
        if pending and repair is None:
            raise ValueError(f"Unclosed tool calls: {list(pending)}")
        for call in pending.values():
            unit.append(
                LLMToolResult(
                    call_id=call.call_id,
                    name=call.name,
                    is_error=True,
                    content=[TextContent(text=repair)],
                )
            )
        pending.clear()
        if unit:
            units.append(unit)
            unit = []

    for item in history:
        if isinstance(item, LLMMessage) and item.role != "assistant":
            close()
            units.append([item])
            continue
        if isinstance(item, LLMToolResult):
            if pending.pop(item.call_id, None) is None:
                raise ValueError(f"Unmatched tool result: {item.call_id}")
            unit.append(item)
            if not pending:
                close()
            continue
        if unit and (
            isinstance(unit[-1], LLMToolResult)
            or (
                not pending
                and isinstance(item, LLMReasoning)
                and isinstance(unit[-1], LLMMessage)
            )
        ):
            close()
        if isinstance(item, LLMToolCall):
            if item.call_id in pending:
                raise ValueError(f"Duplicate pending tool call: {item.call_id}")
            pending[item.call_id] = item
        unit.append(item)
    close()
    return units


def segment_atomic_units(history: Sequence[LLMItem]) -> list[list[LLMItem]]:
    """Keep model output and its complete tool batch together."""
    return _units(history, None)


def validate_tool_history(history: Sequence[LLMItem]) -> None:
    """Reject missing, duplicate or unmatched tool outcomes."""
    segment_atomic_units(history)


def repair_dangling_tool_calls(
    history: Sequence[LLMItem],
    *,
    error_message: str = "[Interrupted: tool execution did not complete]",
) -> list[LLMItem]:
    """Insert missing results in call order, preserving completed items."""
    return [item for unit in _units(history, error_message) for item in unit]
