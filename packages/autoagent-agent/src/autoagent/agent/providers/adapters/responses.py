"""Standard OpenAI Responses protocol adapter."""

import copy
import json
from collections.abc import AsyncIterator
from typing import Any

from pydantic import JsonValue

from autoagent.agent.models import (
    ImageContent,
    LLMItem,
    LLMMessage,
    LLMReasoning,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolResult,
    LLMUsage,
    TextContent,
)
from autoagent.agent.providers.errors import ProviderAPIError, ProviderProtocolError
from autoagent.agent.providers.http import HTTPRequestSpec
from autoagent.agent.providers.sse import SSEEvent

_PROTOCOL = "openai.responses"
_VALID_ROLES = frozenset({"system", "developer", "user", "assistant"})


def _resolve_model(raw_model: Any, request: LLMRequest) -> str:
    if isinstance(raw_model, str) and raw_model:
        return raw_model
    override = request.provider_options.get("model")
    if isinstance(override, str) and override:
        return override
    return request.model


def _optional_int(mapping: dict[str, Any], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderProtocolError(f"Usage field {key!r} must be an integer")
    return value


def _optional_index(mapping: dict[str, Any], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProviderProtocolError(
            f"Responses stream field {key!r} must be a non-negative integer"
        )
    return value


def _require_item_id(payload: dict[str, Any]) -> str:
    item_id = payload.get("item_id")
    if not isinstance(item_id, str) or not item_id:
        raise ProviderProtocolError("Responses stream delta missing valid 'item_id'")
    return item_id


def _require_str(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ProviderProtocolError(f"Responses stream event missing string {key!r}")
    return value


def _is_responses_native(native: Any) -> bool:
    return isinstance(native, dict) and native.get("protocol") == _PROTOCOL


def _parse_usage(raw: Any) -> LLMUsage | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProviderProtocolError("Responses usage must be an object")
    in_details = raw.get("input_tokens_details")
    out_details = raw.get("output_tokens_details")
    return LLMUsage(
        input_tokens=_optional_int(raw, "input_tokens"),
        output_tokens=_optional_int(raw, "output_tokens"),
        total_tokens=_optional_int(raw, "total_tokens"),
        reasoning_tokens=(
            _optional_int(out_details, "reasoning_tokens")
            if isinstance(out_details, dict)
            else None
        ),
        cache_read_tokens=(
            _optional_int(in_details, "cached_tokens")
            if isinstance(in_details, dict)
            else None
        ),
    )


def _encode_message(msg: LLMMessage) -> dict[str, JsonValue]:
    for part in msg.content:
        if isinstance(part, ImageContent):
            if msg.role != "user":
                raise ProviderProtocolError(
                    "Responses image input is only supported in user messages"
                )
        elif not isinstance(part, TextContent):
            raise ProviderProtocolError(
                f"Responses standard adapter does not support {part.type!r} content"
            )

    has_output_native = msg.role == "assistant" and (
        _is_responses_native(msg.native)
        or any(_is_responses_native(part.native) for part in msg.content)
    )
    if has_output_native:
        encoded: dict[str, JsonValue] = {"type": "message", "role": "assistant"}
        if isinstance(msg.native, dict):
            for key in ("id", "status", "phase"):
                val = msg.native.get(key)
                if isinstance(val, str) and val:
                    encoded[key] = val
        parts: list[JsonValue] = []
        for part in msg.content:
            assert isinstance(part, TextContent)
            if (
                _is_responses_native(part.native)
                and isinstance(part.native, dict)
                and part.native.get("type") == "refusal"
            ):
                parts.append({"type": "refusal", "refusal": part.text})
            else:
                annotations: list[JsonValue] = (
                    copy.deepcopy(part.native["annotations"])
                    if _is_responses_native(part.native)
                    and isinstance(part.native, dict)
                    and isinstance(part.native.get("annotations"), list)
                    else []
                )
                parts.append(
                    {
                        "type": "output_text",
                        "text": part.text,
                        "annotations": annotations,
                    }
                )
        encoded["content"] = parts
        return encoded

    if msg.role == "assistant":
        return {
            "type": "message",
            "role": "assistant",
            "content": "".join(
                part.text for part in msg.content if isinstance(part, TextContent)
            ),
        }

    content_blocks: list[JsonValue] = []
    for part in msg.content:
        if isinstance(part, TextContent):
            content_blocks.append({"type": "input_text", "text": part.text})
        elif isinstance(part, ImageContent):
            content_blocks.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{part.mime_type};base64,{part.data}",
                    "detail": "auto",
                }
            )
    return {"type": "message", "role": msg.role, "content": content_blocks}


def _encode_input(items: list[LLMItem]) -> list[JsonValue]:
    encoded: list[JsonValue] = []
    for item in items:
        if isinstance(item, LLMMessage):
            encoded.append(_encode_message(item))
        elif isinstance(item, LLMToolCall):
            fc: dict[str, JsonValue] = {
                "type": "function_call",
                "call_id": item.call_id,
                "name": item.name,
                "arguments": item.arguments,
            }
            if _is_responses_native(item.native) and isinstance(item.native, dict):
                for key in ("id", "status"):
                    val = item.native.get(key)
                    if isinstance(val, str) and val:
                        fc[key] = val
            encoded.append(fc)
        elif isinstance(item, LLMToolResult):
            has_image = False
            for part in item.content:
                if isinstance(part, ImageContent):
                    has_image = True
                elif not isinstance(part, TextContent):
                    raise ProviderProtocolError(
                        f"Responses tool results do not support {part.type!r} content"
                    )
            if not has_image:
                output_value: JsonValue = "".join(
                    part.text for part in item.content if isinstance(part, TextContent)
                )
            else:
                output_blocks: list[JsonValue] = []
                for part in item.content:
                    if isinstance(part, TextContent):
                        output_blocks.append({"type": "input_text", "text": part.text})
                    elif isinstance(part, ImageContent):
                        output_blocks.append(
                            {
                                "type": "input_image",
                                "image_url": f"data:{part.mime_type};base64,{part.data}",
                                "detail": "auto",
                            }
                        )
                output_value = output_blocks
            encoded.append(
                {
                    "type": "function_call_output",
                    "call_id": item.call_id,
                    "output": output_value,
                }
            )
        elif isinstance(item, LLMReasoning):
            if (
                _is_responses_native(item.native)
                and isinstance(item.native, dict)
                and isinstance(item.native.get("data"), dict)
            ):
                encoded.append(copy.deepcopy(item.native["data"]))
            else:
                raise ProviderProtocolError(
                    "Responses standard adapter requires native openai.responses reasoning data to encode LLMReasoning"
                )
    return encoded


def _decode_output_item(raw: Any) -> LLMItem:
    if not isinstance(raw, dict):
        raise ProviderProtocolError("Responses output item must be an object")
    item_type = raw.get("type")
    if item_type == "message":
        role = raw.get("role", "assistant")
        if role not in _VALID_ROLES:
            raise ProviderProtocolError(f"Unsupported Responses message role: {role!r}")
        raw_content = raw.get("content")
        if not isinstance(raw_content, list):
            raise ProviderProtocolError("Responses message item missing content list")
        parts: list[TextContent] = []
        for entry in raw_content:
            if not isinstance(entry, dict):
                raise ProviderProtocolError(
                    "Responses message content entry must be an object"
                )
            entry_type = entry.get("type")
            if entry_type == "output_text":
                text = entry.get("text")
                if not isinstance(text, str):
                    raise ProviderProtocolError(
                        "Responses output_text entry missing string 'text'"
                    )
                raw_annotations = entry.get("annotations")
                text_native: dict[str, JsonValue] | None = (
                    {
                        "protocol": _PROTOCOL,
                        "annotations": copy.deepcopy(raw_annotations),
                    }
                    if isinstance(raw_annotations, list) and raw_annotations
                    else None
                )
                parts.append(TextContent(text=text, native=text_native))
            elif entry_type == "refusal":
                refusal = entry.get("refusal")
                if not isinstance(refusal, str):
                    raise ProviderProtocolError(
                        "Responses refusal entry missing string 'refusal'"
                    )
                parts.append(
                    TextContent(
                        text=refusal,
                        native={"protocol": _PROTOCOL, "type": "refusal"},
                    )
                )
            else:
                raise ProviderProtocolError(
                    f"Responses standard adapter does not support message content type {entry_type!r}"
                )
        msg_native: dict[str, JsonValue] = {"protocol": _PROTOCOL}
        for key in ("id", "status", "phase"):
            val = raw.get(key)
            if isinstance(val, str) and val:
                msg_native[key] = val
        return LLMMessage(role=role, content=list(parts), native=msg_native)

    if item_type == "function_call":
        call_id = raw.get("call_id")
        name = raw.get("name")
        arguments = raw.get("arguments")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(name, str)
            or not name
            or not isinstance(arguments, str)
        ):
            raise ProviderProtocolError(
                "Responses function_call item missing valid 'call_id', 'name', or 'arguments'"
            )
        fc_native: dict[str, JsonValue] = {}
        for key in ("id", "status"):
            val = raw.get(key)
            if isinstance(val, str) and val:
                fc_native[key] = val
        if fc_native:
            fc_native["protocol"] = _PROTOCOL
        return LLMToolCall(
            call_id=call_id,
            name=name,
            arguments=arguments,
            native=fc_native or None,
        )

    if item_type == "reasoning":
        raw_summary = raw.get("summary")
        summary_parts: list[str] = []
        if isinstance(raw_summary, list):
            for entry in raw_summary:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("text"), str)
                    and entry["text"]
                ):
                    summary_parts.append(entry["text"])
        return LLMReasoning(
            text="\n".join(summary_parts) if summary_parts else None,
            native={"protocol": _PROTOCOL, "data": copy.deepcopy(raw)},
        )

    raise ProviderProtocolError(
        f"Responses standard adapter does not support output item type {item_type!r}"
    )


def _finish_reason(status: str, incomplete_details: Any, output: list[LLMItem]) -> str:
    if status == "completed":
        return (
            "tool_calls"
            if any(isinstance(item, LLMToolCall) for item in output)
            else "stop"
        )
    reason = (
        incomplete_details.get("reason")
        if isinstance(incomplete_details, dict)
        else None
    )
    if reason == "max_output_tokens":
        return "length"
    if reason == "content_filter":
        return "content_filter"
    if isinstance(reason, str) and reason:
        return reason
    return "incomplete"


class ResponsesAdapter:
    """Stateless adapter for the standard OpenAI Responses JSON/SSE subset."""

    def __init__(self, *, path: str = "responses") -> None:
        self._path = path

    def build_request(self, request: LLMRequest, *, stream: bool) -> HTTPRequestSpec:
        """Encode an LLMRequest into an OpenAI Responses HTTP POST specification."""
        overrides = request.provider_options
        body: dict[str, JsonValue] = {"model": request.model}

        if "input" not in overrides:
            body["input"] = _encode_input(request.input)

        if request.instructions is not None:
            body["instructions"] = request.instructions

        if request.tools and "tools" not in overrides:
            encoded_tools: list[JsonValue] = []
            for tool in request.tools:
                tool_obj: dict[str, JsonValue] = {
                    "type": "function",
                    "name": tool.name,
                    "parameters": tool.parameters,
                    "strict": False,
                }
                if tool.description is not None:
                    tool_obj["description"] = tool.description
                encoded_tools.append(tool_obj)
            body["tools"] = encoded_tools

        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.max_output_tokens is not None:
            body["max_output_tokens"] = request.max_output_tokens

        if request.output_schema is not None and "text" not in overrides:
            body["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "response",
                    "schema": request.output_schema,
                }
            }

        body.update(overrides)
        body["stream"] = stream

        headers = {"Accept": "text/event-stream"} if stream else {}
        return HTTPRequestSpec(
            method="POST",
            path=self._path,
            body=body,
            headers=headers,
        )

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse:
        """Decode a Responses JSON payload into LLMResponse."""
        status = payload.get("status")
        if not isinstance(status, str):
            raise ProviderProtocolError("Responses payload missing string 'status'")
        if status in {"failed", "cancelled"} or payload.get("error") is not None:
            raise ProviderAPIError(f"Provider response ended with status {status!r}")
        if status not in {"completed", "incomplete"}:
            raise ProviderProtocolError(
                f"Responses payload has non-terminal or unsupported status {status!r}"
            )

        raw_output = payload.get("output")
        if not isinstance(raw_output, list):
            raise ProviderProtocolError("Responses payload missing 'output' list")
        output = [_decode_output_item(raw_item) for raw_item in raw_output]

        incomplete_details = payload.get("incomplete_details")
        raw_usage = payload.get("usage")
        usage = _parse_usage(raw_usage)

        native: dict[str, JsonValue] = {"status": status}
        raw_id = payload.get("id")
        if isinstance(raw_id, str) and raw_id:
            native["id"] = raw_id
        if isinstance(incomplete_details, dict):
            native["incomplete_details"] = copy.deepcopy(incomplete_details)
        if isinstance(raw_usage, dict):
            native["usage"] = copy.deepcopy(raw_usage)

        return LLMResponse(
            model=_resolve_model(payload.get("model"), request),
            output=output,
            finish_reason=_finish_reason(status, incomplete_details, output),
            usage=usage,
            native=native,
        )

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]:
        """Parse Responses SSE events into LLMStreamChunk items and authoritative final response."""
        emitted_keys: set[str] = set()

        async for event in events:
            if event.event == "error":
                raise ProviderAPIError("Provider reported an error in stream")

            try:
                payload = json.loads(event.data)
            except ValueError:
                raise ProviderProtocolError(
                    "Invalid JSON in Responses SSE event"
                ) from None
            if not isinstance(payload, dict):
                raise ProviderProtocolError(
                    "Responses SSE event payload must be an object"
                )

            event_type = payload.get("type") or event.event
            if not isinstance(event_type, str) or not event_type:
                raise ProviderProtocolError("Responses SSE event missing string 'type'")

            if event_type in {"error", "response.failed", "response.cancelled"}:
                raise ProviderAPIError(f"Provider stream ended with {event_type!r}")

            if event_type in {"response.output_text.delta", "response.refusal.delta"}:
                delta = _require_str(payload, "delta")
                if delta:
                    yield LLMStreamDelta(
                        item_key=_require_item_id(payload),
                        kind="text",
                        delta=delta,
                        content_index=_optional_index(payload, "content_index"),
                    )
            elif event_type == "response.function_call_arguments.delta":
                delta = _require_str(payload, "delta")
                if delta:
                    yield LLMStreamDelta(
                        item_key=_require_item_id(payload),
                        kind="tool_arguments",
                        delta=delta,
                    )
            elif event_type == "response.reasoning_summary_text.delta":
                delta = _require_str(payload, "delta")
                if delta:
                    yield LLMStreamDelta(
                        item_key=_require_item_id(payload),
                        kind="reasoning",
                        delta=delta,
                        content_index=_optional_index(payload, "summary_index"),
                    )
            elif event_type == "response.reasoning_text.delta":
                delta = _require_str(payload, "delta")
                if delta:
                    yield LLMStreamDelta(
                        item_key=_require_item_id(payload),
                        kind="reasoning",
                        delta=delta,
                        content_index=_optional_index(payload, "content_index"),
                    )
            elif event_type == "response.output_item.done":
                raw_item = payload.get("item")
                decoded = _decode_output_item(raw_item)
                raw_id = raw_item.get("id") if isinstance(raw_item, dict) else None
                out_idx = _optional_index(payload, "output_index")
                item_key = (
                    raw_id
                    if isinstance(raw_id, str) and raw_id
                    else f"item_{out_idx if out_idx is not None else len(emitted_keys)}"
                )
                emitted_keys.add(item_key)
                yield LLMStreamItem(item_key=item_key, item=decoded)
            elif event_type in {"response.completed", "response.incomplete"}:
                raw_response = payload.get("response")
                if not isinstance(raw_response, dict):
                    raise ProviderProtocolError(
                        f"Responses {event_type!r} event missing 'response' object"
                    )
                final_response = self.parse_response(raw_response, request=request)
                raw_output = raw_response["output"]
                assert isinstance(raw_output, list)
                for idx, (raw_item, decoded_item) in enumerate(
                    zip(raw_output, final_response.output, strict=True)
                ):
                    raw_id = raw_item.get("id") if isinstance(raw_item, dict) else None
                    item_key = (
                        raw_id if isinstance(raw_id, str) and raw_id else f"item_{idx}"
                    )
                    if item_key not in emitted_keys:
                        emitted_keys.add(item_key)
                        yield LLMStreamItem(item_key=item_key, item=decoded_item)
                yield LLMStreamCompleted(response=final_response)
                return

        raise ProviderProtocolError(
            "Responses stream ended without terminal completed or incomplete event"
        )
