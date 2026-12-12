"""Standard OpenAI Chat Completions protocol adapter."""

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


def _parse_usage(raw: Any) -> LLMUsage | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProviderProtocolError("Chat Completions usage must be an object")
    prompt_details = raw.get("prompt_tokens_details")
    completion_details = raw.get("completion_tokens_details")
    return LLMUsage(
        input_tokens=_optional_int(raw, "prompt_tokens"),
        output_tokens=_optional_int(raw, "completion_tokens"),
        total_tokens=_optional_int(raw, "total_tokens"),
        reasoning_tokens=(
            _optional_int(completion_details, "reasoning_tokens")
            if isinstance(completion_details, dict)
            else None
        ),
        cache_read_tokens=(
            _optional_int(prompt_details, "cached_tokens")
            if isinstance(prompt_details, dict)
            else None
        ),
    )


def _decode_tool_call(raw: Any) -> LLMToolCall:
    if not isinstance(raw, dict):
        raise ProviderProtocolError(
            "Chat Completions tool_call entry must be an object"
        )
    tc_type = raw.get("type", "function")
    if tc_type != "function":
        raise ProviderProtocolError(
            f"Chat Completions adapter only supports function tool calls, got {tc_type!r}"
        )
    call_id = raw.get("id")
    fn = raw.get("function")
    if not isinstance(call_id, str) or not call_id or not isinstance(fn, dict):
        raise ProviderProtocolError(
            "Chat Completions function tool_call missing valid 'id' or 'function'"
        )
    name = fn.get("name")
    arguments = fn.get("arguments", "")
    if not isinstance(name, str) or not name or not isinstance(arguments, str):
        raise ProviderProtocolError(
            "Chat Completions function tool_call missing valid 'name' or 'arguments'"
        )
    return LLMToolCall(call_id=call_id, name=name, arguments=arguments)


def _build_response(
    *,
    raw_model: Any,
    request: LLMRequest,
    content_text: str | None,
    refusal: str | None,
    raw_tool_calls: list[Any],
    finish_reason: str | None,
    raw_usage: Any,
    response_id: str | None,
) -> LLMResponse:
    output: list[LLMItem] = []
    msg_parts: list[TextContent] = []
    if content_text:
        msg_parts.append(TextContent(text=content_text))
    if refusal:
        msg_parts.append(TextContent(text=refusal))
    if msg_parts:
        output.append(LLMMessage(role="assistant", content=list(msg_parts)))
    for raw_tc in raw_tool_calls:
        output.append(_decode_tool_call(raw_tc))

    usage = _parse_usage(raw_usage)
    native: dict[str, JsonValue] = {}
    if response_id is not None:
        native["id"] = response_id
    if isinstance(raw_usage, dict):
        native["usage"] = dict(raw_usage)
    if refusal:
        native["refusal"] = refusal

    return LLMResponse(
        model=_resolve_model(raw_model, request),
        output=output,
        finish_reason=finish_reason,
        usage=usage,
        native=native or None,
    )


def _encode_message_content(msg: LLMMessage) -> str | list[JsonValue]:
    has_image = False
    for part in msg.content:
        if isinstance(part, ImageContent):
            if msg.role != "user":
                raise ProviderProtocolError(
                    "Chat Completions image input is only supported in user messages"
                )
            has_image = True
        elif not isinstance(part, TextContent):
            raise ProviderProtocolError(
                f"Chat Completions standard adapter does not support {part.type!r} content"
            )

    if not has_image:
        return "".join(
            part.text for part in msg.content if isinstance(part, TextContent)
        )

    blocks: list[JsonValue] = []
    for part in msg.content:
        if isinstance(part, TextContent):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ImageContent):
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{part.mime_type};base64,{part.data}"},
                }
            )
    return blocks


def _encode_messages(request: LLMRequest) -> list[JsonValue]:
    messages: list[JsonValue] = []
    if request.instructions is not None:
        messages.append({"role": "system", "content": request.instructions})

    pending_assistant: dict[str, JsonValue] | None = None

    def flush_assistant() -> None:
        nonlocal pending_assistant
        if pending_assistant is not None:
            messages.append(pending_assistant)
            pending_assistant = None

    for item in request.input:
        if isinstance(item, LLMReasoning):
            raise ProviderProtocolError(
                "Chat Completions standard adapter does not support LLMReasoning input"
            )
        if isinstance(item, LLMToolCall):
            tc_obj: dict[str, JsonValue] = {
                "id": item.call_id,
                "type": "function",
                "function": {"name": item.name, "arguments": item.arguments},
            }
            if pending_assistant is None:
                pending_assistant = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [tc_obj],
                }
            else:
                existing = pending_assistant.get("tool_calls")
                if isinstance(existing, list):
                    existing.append(tc_obj)
                else:
                    pending_assistant["tool_calls"] = [tc_obj]
            continue

        flush_assistant()

        if isinstance(item, LLMToolResult):
            texts: list[str] = []
            unsupported_types: list[str] = []
            for part in item.content:
                if isinstance(part, TextContent):
                    texts.append(part.text)
                elif part.type not in unsupported_types:
                    unsupported_types.append(part.type)
            content_str = "".join(texts)
            if unsupported_types:
                if len(unsupported_types) == 1:
                    kind = unsupported_types[0]
                    note = (
                        f"[Error: {kind.capitalize()} tool results are not supported by "
                        f"the Chat Completions protocol. The {kind} could not be "
                        "delivered to the model.]"
                    )
                else:
                    kinds = ", ".join(unsupported_types)
                    note = (
                        f"[Error: Non-text tool results ({kinds}) are not supported by "
                        f"the Chat Completions protocol. The {kinds} content could not "
                        "be delivered to the model.]"
                    )
                if not content_str:
                    content_str = note
                elif content_str.endswith("\n"):
                    content_str = f"{content_str}{note}"
                else:
                    content_str = f"{content_str}\n{note}"
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.call_id,
                    "content": content_str,
                }
            )
            continue

        encoded: dict[str, JsonValue] = {
            "role": item.role,
            "content": _encode_message_content(item),
        }
        if item.role == "assistant":
            pending_assistant = encoded
        else:
            messages.append(encoded)

    flush_assistant()
    return messages


class ChatCompletionsAdapter:
    """Stateless adapter for the standard OpenAI Chat Completions JSON/SSE subset."""

    def __init__(self, *, path: str = "chat/completions") -> None:
        self._path = path

    def build_request(self, request: LLMRequest, *, stream: bool) -> HTTPRequestSpec:
        """Encode an LLMRequest into a Chat Completions HTTP POST specification."""
        overrides = request.provider_options
        body: dict[str, JsonValue] = {"model": request.model}

        if "messages" not in overrides:
            body["messages"] = _encode_messages(request)

        if request.tools and "tools" not in overrides:
            encoded_tools: list[JsonValue] = []
            for tool in request.tools:
                fn: dict[str, JsonValue] = {
                    "name": tool.name,
                    "parameters": tool.parameters,
                }
                if tool.description is not None:
                    fn["description"] = tool.description
                encoded_tools.append({"type": "function", "function": fn})
            body["tools"] = encoded_tools

        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.max_output_tokens is not None:
            body["max_completion_tokens"] = request.max_output_tokens

        if request.output_schema is not None and "response_format" not in overrides:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "response",
                    "schema": request.output_schema,
                },
            }

        if stream and "stream_options" not in overrides:
            body["stream_options"] = {"include_usage": True}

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
        """Decode a non-streaming Chat Completions JSON response into LLMResponse."""
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderProtocolError("Chat Completions response missing choices")
        if len(choices) > 1:
            raise ProviderProtocolError(
                "Chat Completions standard adapter does not support multiple choices"
            )
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderProtocolError("Chat Completions choice must be an object")

        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderProtocolError("Chat Completions choice missing message")
        if message.get("audio") is not None:
            raise ProviderProtocolError(
                "Chat Completions standard adapter does not support audio output"
            )

        raw_content = message.get("content")
        if raw_content is not None and not isinstance(raw_content, str):
            raise ProviderProtocolError(
                "Chat Completions standard adapter only supports string message content"
            )
        raw_refusal = message.get("refusal")
        if raw_refusal is not None and not isinstance(raw_refusal, str):
            raise ProviderProtocolError("Chat Completions refusal must be a string")

        raw_tool_calls = message.get("tool_calls")
        if raw_tool_calls is None:
            tool_calls_list: list[Any] = []
        elif isinstance(raw_tool_calls, list):
            tool_calls_list = raw_tool_calls
        else:
            raise ProviderProtocolError("Chat Completions tool_calls must be a list")

        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise ProviderProtocolError(
                "Chat Completions finish_reason must be a string"
            )

        raw_id = payload.get("id")
        response_id = raw_id if isinstance(raw_id, str) and raw_id else None

        return _build_response(
            raw_model=payload.get("model"),
            request=request,
            content_text=raw_content,
            refusal=raw_refusal,
            raw_tool_calls=tool_calls_list,
            finish_reason=finish_reason,
            raw_usage=payload.get("usage"),
            response_id=response_id,
        )

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]:
        """Parse Chat Completions SSE events into LLMStreamChunk items and final response."""
        response_id: str | None = None
        model: str | None = None
        finish_reason: str | None = None
        raw_usage: dict[str, JsonValue] | None = None
        text_parts: list[str] = []
        refusal_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        done_seen = False

        async for event in events:
            if event.event == "error":
                raise ProviderAPIError("Provider reported an error in stream")

            raw_data = event.data.strip()
            if raw_data == "[DONE]":
                done_seen = True
                break

            try:
                payload = json.loads(raw_data)
            except ValueError:
                raise ProviderProtocolError(
                    "Invalid JSON in Chat Completions SSE event"
                ) from None
            if not isinstance(payload, dict):
                raise ProviderProtocolError(
                    "Chat Completions SSE event payload must be an object"
                )
            if payload.get("error") is not None:
                raise ProviderAPIError("Provider reported an error in stream")

            raw_id = payload.get("id")
            if isinstance(raw_id, str) and raw_id:
                response_id = raw_id
            raw_model = payload.get("model")
            if isinstance(raw_model, str) and raw_model:
                model = raw_model

            usage_val = payload.get("usage")
            if usage_val is not None:
                if not isinstance(usage_val, dict):
                    raise ProviderProtocolError(
                        "Chat Completions stream usage must be an object"
                    )
                raw_usage = usage_val

            choices = payload.get("choices")
            if choices is None or choices == []:
                continue
            if not isinstance(choices, list):
                raise ProviderProtocolError(
                    "Chat Completions stream choices must be a list"
                )
            if len(choices) > 1:
                raise ProviderProtocolError(
                    "Chat Completions standard adapter does not support multiple choices"
                )
            choice = choices[0]
            if not isinstance(choice, dict):
                raise ProviderProtocolError("Chat Completions choice must be an object")
            choice_index = choice.get("index", 0)
            if (
                isinstance(choice_index, bool)
                or not isinstance(choice_index, int)
                or choice_index < 0
            ):
                raise ProviderProtocolError(
                    "Chat Completions choice index must be a non-negative integer"
                )
            if choice_index != 0:
                raise ProviderProtocolError(
                    "Chat Completions standard adapter does not support multiple choices"
                )

            delta = choice.get("delta")
            if delta is not None:
                if not isinstance(delta, dict):
                    raise ProviderProtocolError(
                        "Chat Completions delta must be an object"
                    )
                if delta.get("audio") is not None:
                    raise ProviderProtocolError(
                        "Chat Completions standard adapter does not support audio output"
                    )

                content_delta = delta.get("content")
                if content_delta is not None:
                    if not isinstance(content_delta, str):
                        raise ProviderProtocolError(
                            "Chat Completions delta content must be a string"
                        )
                    if content_delta:
                        text_parts.append(content_delta)
                        yield LLMStreamDelta(
                            item_key="message",
                            kind="text",
                            delta=content_delta,
                            content_index=0,
                        )

                refusal_delta = delta.get("refusal")
                if refusal_delta is not None:
                    if not isinstance(refusal_delta, str):
                        raise ProviderProtocolError(
                            "Chat Completions delta refusal must be a string"
                        )
                    if refusal_delta:
                        refusal_parts.append(refusal_delta)
                        yield LLMStreamDelta(
                            item_key="message",
                            kind="text",
                            delta=refusal_delta,
                            content_index=1 if text_parts else 0,
                        )

                tc_deltas = delta.get("tool_calls")
                if tc_deltas is not None:
                    if not isinstance(tc_deltas, list):
                        raise ProviderProtocolError(
                            "Chat Completions delta tool_calls must be a list"
                        )
                    for tc_delta in tc_deltas:
                        if not isinstance(tc_delta, dict):
                            raise ProviderProtocolError(
                                "Chat Completions tool_call delta must be an object"
                            )
                        index = tc_delta.get("index")
                        if (
                            isinstance(index, bool)
                            or not isinstance(index, int)
                            or index < 0
                        ):
                            raise ProviderProtocolError(
                                "Chat Completions tool_call delta missing non-negative int index"
                            )
                        acc = tool_calls.setdefault(
                            index,
                            {"id": None, "type": None, "name": None, "arg_parts": []},
                        )
                        tc_type = tc_delta.get("type")
                        if tc_type is not None:
                            if tc_type != "function":
                                raise ProviderProtocolError(
                                    f"Chat Completions adapter only supports function tool calls, got {tc_type!r}"
                                )
                            acc["type"] = tc_type
                        tc_id = tc_delta.get("id")
                        if isinstance(tc_id, str) and tc_id:
                            acc["id"] = tc_id
                        fn = tc_delta.get("function")
                        if fn is not None:
                            if not isinstance(fn, dict):
                                raise ProviderProtocolError(
                                    "Chat Completions tool_call delta function must be an object"
                                )
                            fn_name = fn.get("name")
                            if (
                                isinstance(fn_name, str)
                                and fn_name
                                and acc["name"] is None
                            ):
                                acc["name"] = fn_name
                            fn_args = fn.get("arguments")
                            if fn_args is not None:
                                if not isinstance(fn_args, str):
                                    raise ProviderProtocolError(
                                        "Chat Completions tool_call delta arguments must be a string"
                                    )
                                if fn_args:
                                    acc["arg_parts"].append(fn_args)
                                    yield LLMStreamDelta(
                                        item_key=f"tool_call_{index}",
                                        kind="tool_arguments",
                                        delta=fn_args,
                                    )

            raw_finish = choice.get("finish_reason")
            if raw_finish is not None:
                if not isinstance(raw_finish, str):
                    raise ProviderProtocolError(
                        "Chat Completions finish_reason must be a string"
                    )
                finish_reason = raw_finish

        if not done_seen:
            raise ProviderProtocolError("Chat Completions stream ended before [DONE]")
        if finish_reason is None:
            raise ProviderProtocolError(
                "Chat Completions stream ended without finish_reason"
            )

        sorted_indices = sorted(tool_calls)
        raw_tool_calls = [
            {
                "id": tool_calls[idx]["id"],
                "type": tool_calls[idx]["type"] or "function",
                "function": {
                    "name": tool_calls[idx]["name"],
                    "arguments": "".join(tool_calls[idx]["arg_parts"]),
                },
            }
            for idx in sorted_indices
        ]
        response = _build_response(
            raw_model=model,
            request=request,
            content_text="".join(text_parts) if text_parts else None,
            refusal="".join(refusal_parts) if refusal_parts else None,
            raw_tool_calls=raw_tool_calls,
            finish_reason=finish_reason,
            raw_usage=raw_usage,
            response_id=response_id,
        )

        tc_idx_iter = iter(sorted_indices)
        for item in response.output:
            if isinstance(item, LLMMessage):
                yield LLMStreamItem(item_key="message", item=item)
            elif isinstance(item, LLMToolCall):
                yield LLMStreamItem(
                    item_key=f"tool_call_{next(tc_idx_iter)}", item=item
                )

        yield LLMStreamCompleted(response=response)
