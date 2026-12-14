"""Convert official MCP CallToolResult payloads into AutoAgent LLMToolResult."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMContent,
    LLMToolCall,
    LLMToolResult,
    TextContent,
    VideoContent,
)

if TYPE_CHECKING:
    from mcp.types import CallToolResult


_BASE64_RE = re.compile(r"[A-Za-z0-9+/]*={0,2}", re.ASCII)


def _validate_base64(value: str, label: str) -> str:
    if len(value) % 4 != 0 or _BASE64_RE.fullmatch(value) is None:
        raise ValueError(f"MCP {label} must be valid standard base64.")
    return value


def _raw_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json", by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    if isinstance(value, dict):
        return deepcopy(value)
    raise ValueError("Expected an MCP model or JSON object.")


def _block_native(
    block: dict[str, Any], *, exclude: frozenset[str]
) -> dict[str, JsonValue] | None:
    extra = {key: value for key, value in block.items() if key not in exclude}
    return extra or None


def _embedded_native(
    resource: dict[str, Any],
    block_extra: dict[str, JsonValue] | None,
    *,
    exclude_key: str | None = None,
) -> dict[str, JsonValue]:
    res_payload: dict[str, JsonValue] = (
        {key: value for key, value in resource.items() if key != exclude_key}
        if exclude_key is not None
        else dict(resource)
    )
    native: dict[str, JsonValue] = {"resource": res_payload}
    if block_extra:
        native.update(block_extra)
    return native


def _convert_resource(block: dict[str, Any]) -> LLMContent:
    resource = block.get("resource")
    if not isinstance(resource, dict):
        raise TypeError("MCP embedded resource block missing 'resource' object.")
    uri = resource.get("uri")
    if not isinstance(uri, str) or not uri:
        raise ValueError("MCP embedded resource missing valid 'uri'.")
    has_text = "text" in resource
    has_blob = "blob" in resource
    if has_text == has_blob:
        raise ValueError(
            "MCP embedded resource requires exactly one of 'text' or 'blob'."
        )

    raw_mime = resource.get("mimeType")
    if raw_mime is not None and not isinstance(raw_mime, str):
        raise ValueError("MCP embedded resource 'mimeType' must be a string.")

    block_extra = _block_native(block, exclude=frozenset({"type", "resource"}))

    if has_text:
        text = resource["text"]
        if not isinstance(text, str):
            raise ValueError("MCP text resource 'text' must be a string.")
        return TextContent(
            text=text,
            native=_embedded_native(resource, block_extra, exclude_key="text"),
        )

    blob = resource["blob"]
    if not isinstance(blob, str):
        raise TypeError("MCP blob resource 'blob' must be a base64 string.")
    _validate_base64(blob, "blob resource 'blob'")
    mime = raw_mime or "application/octet-stream"
    media_type = mime.split(";", 1)[0].strip().lower()

    if media_type.startswith(("image/", "audio/", "video/")):
        media_native = _embedded_native(resource, block_extra, exclude_key="blob")
        if media_type.startswith("image/"):
            return ImageContent(data=blob, mime_type=mime, native=media_native)
        if media_type.startswith("audio/"):
            return AudioContent(data=blob, mime_type=mime, native=media_native)
        return VideoContent(data=blob, mime_type=mime, native=media_native)

    # Other valid binary resource: describe without putting raw base64 into model text,
    # and preserve the full original resource payload in native so nothing is lost.
    return TextContent(
        text=(
            f"Embedded binary resource cannot be displayed directly "
            f"(uri={uri}, mimeType={mime})."
        ),
        native=_embedded_native(resource, block_extra),
    )


def _convert_resource_link(block: dict[str, Any]) -> TextContent:
    uri = block.get("uri")
    if not isinstance(uri, str) or not uri:
        raise ValueError("MCP resource_link block missing valid 'uri'.")
    parts = [f"Resource link: {uri}"]
    for key in ("name", "title", "mimeType", "description"):
        val = block.get(key)
        if isinstance(val, str) and val:
            parts.append(f"{key}={val}")
    return TextContent(text="; ".join(parts), native=dict(block))


def _convert_block(block: dict[str, Any]) -> LLMContent:
    kind = block.get("type")
    if kind == "text":
        text = block.get("text")
        if not isinstance(text, str):
            raise ValueError("MCP text content missing string 'text'.")
        return TextContent(
            text=text,
            native=_block_native(block, exclude=frozenset({"type", "text"})),
        )
    if kind in {"image", "audio"}:
        data = block.get("data")
        mime = block.get("mimeType")
        if not isinstance(data, str) or not isinstance(mime, str) or not mime:
            raise ValueError(f"MCP {kind} content missing valid 'data' or 'mimeType'.")
        _validate_base64(data, f"{kind} content 'data'")
        native = _block_native(block, exclude=frozenset({"type", "data", "mimeType"}))
        if kind == "image":
            return ImageContent(data=data, mime_type=mime, native=native)
        return AudioContent(data=data, mime_type=mime, native=native)
    if kind == "resource":
        return _convert_resource(block)
    if kind == "resource_link":
        return _convert_resource_link(block)
    raise ValueError(f"Unsupported MCP content block type: {kind!r}.")


def convert_content_block(value: Any) -> LLMContent:
    """Convert one MCP content block into an existing AutoAgent LLMContent part."""
    return _convert_block(_raw_dict(value))


def convert_call_tool_result(
    call: LLMToolCall, result: CallToolResult
) -> LLMToolResult:
    """Adapt an official SDK CallToolResult to LLMToolResult preserving structuredContent."""
    raw = _raw_dict(result)
    raw_content = raw.get("content")
    if raw_content is None:
        raw_blocks: list[Any] = []
    elif isinstance(raw_content, list):
        raw_blocks = raw_content
    else:
        raise ValueError("MCP CallToolResult 'content' must be a list.")

    content: list[LLMContent] = [
        _convert_block(block)
        if isinstance(block, dict)
        else convert_content_block(block)
        for block in raw_blocks
    ]
    is_error = bool(raw.get("isError", False))

    mcp_native: dict[str, JsonValue] = {}
    has_structured = "structuredContent" in raw
    if has_structured:
        mcp_native["structuredContent"] = raw["structuredContent"]
    for key, value in raw.items():
        if key not in {"content", "structuredContent", "isError", "resultType"}:
            mcp_native[key] = value

    if not content and has_structured:
        content.append(
            TextContent(
                text=json.dumps(
                    raw["structuredContent"], allow_nan=False, ensure_ascii=False
                )
            )
        )
    elif is_error and not content:
        content.append(TextContent(text="MCP tool returned an error without details."))

    return LLMToolResult(
        call_id=call.call_id,
        name=call.name,
        content=content,
        is_error=is_error,
        native={"mcp": mcp_native} if mcp_native else None,
    )
