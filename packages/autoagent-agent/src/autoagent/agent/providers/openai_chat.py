"""OpenAI-compatible Chat Completions protocol adapter."""

import base64
import binascii
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    DataSource,
    FileContent,
    ImageContent,
    LLMContent,
    LLMFinishReason,
    LLMJsonFormat,
    LLMJsonSchemaFormat,
    LLMMessage,
    LLMNamedToolChoice,
    LLMNativeData,
    LLMOutputItem,
    LLMProviderItem,
    LLMReasoning,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMTextFormat,
    LLMToolCall,
    LLMToolResult,
    LLMUsage,
    ProviderSource,
    TextContent,
    URLSource,
    VideoContent,
)
from autoagent.agent.providers._openai_common import (
    check_native_compatibility,
    check_provider_source,
    parse_openai_error,
    prepare_strict_json_schema,
)
from autoagent.agent.providers.base import (
    HTTPRequestSpec,
    extract_request_id,
    merge_provider_options,
)
from autoagent.agent.providers.errors import (
    ProviderError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)
from autoagent.agent.providers.sse import SSEEvent

_AUDIO_MIME_TO_FORMAT: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/pcm": "pcm16",
    "audio/pcm16": "pcm16",
}

_AUDIO_FORMAT_TO_MIME: dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "opus": "audio/opus",
    "aac": "audio/aac",
    "pcm16": "audio/pcm",
    "pcm": "audio/pcm",
    "ogg": "audio/ogg",
    "webm": "audio/webm",
}

_FINISH_REASON_MAP: dict[str, LLMFinishReason] = {
    "stop": "stop",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
    "length": "length",
    "content_filter": "content_filter",
}

_STANDARD_TOOL_CALL_KEYS = frozenset({"id", "type", "function"})
_STANDARD_TOOL_FN_KEYS = frozenset({"name", "arguments"})


def _combine_base64_chunks(
    chunks: list[str],
    *,
    protocol: str,
    provider_id: str | None,
    request_id: str | None,
) -> str:
    """Combine streamed Base64 audio chunks without corrupting padded frames."""
    non_empty = [chunk.strip() for chunk in chunks if chunk.strip()]
    if not non_empty:
        return ""
    if len(non_empty) == 1:
        return non_empty[0]

    decoded_parts: list[bytes] = []
    all_independent = True
    for part in non_empty:
        try:
            decoded_parts.append(base64.b64decode(part, validate=True))
        except (binascii.Error, ValueError):
            all_independent = False
            break

    if all_independent:
        return base64.b64encode(b"".join(decoded_parts)).decode("ascii")

    joined = "".join(non_empty)
    try:
        base64.b64decode(joined, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProviderProtocolError(
            "Invalid Base64 audio data in Chat Completions stream",
            provider_id=provider_id,
            protocol=protocol,
            request_id=request_id,
        ) from exc
    return joined


class OpenAIChatCompletionsAdapter:
    """Stateless adapter for OpenAI-compatible Chat Completions APIs."""

    protocol: str = "openai.chat_completions"

    def __init__(
        self,
        *,
        path: str = "/chat/completions",
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
        include_usage: bool = True,
    ) -> None:
        self._path = path
        self._headers = dict(headers) if headers is not None else {}
        self._query = dict(query) if query is not None else {}
        self._include_usage = include_usage

    def build_request(
        self,
        request: LLMRequest,
        *,
        stream: bool,
        provider_id: str | None = None,
    ) -> HTTPRequestSpec:
        messages = self._encode_messages(request, provider_id=provider_id)
        body: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
        }

        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "parameters": (
                            prepare_strict_json_schema(tool.parameters)
                            if tool.strict is True
                            else tool.parameters
                        ),
                        **(
                            {"description": tool.description}
                            if tool.description is not None
                            else {}
                        ),
                        **({"strict": tool.strict} if tool.strict is not None else {}),
                    },
                }
                for tool in request.tools
            ]

        if request.tool_choice is not None:
            if isinstance(request.tool_choice, LLMNamedToolChoice):
                body["tool_choice"] = {
                    "type": "function",
                    "function": {"name": request.tool_choice.name},
                }
            else:
                body["tool_choice"] = request.tool_choice

        if request.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = request.parallel_tool_calls
        if request.max_output_tokens is not None:
            body["max_completion_tokens"] = request.max_output_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stop_sequences:
            body["stop"] = list(request.stop_sequences)

        if request.reasoning is not None:
            if request.reasoning.budget_tokens is not None:
                raise ProviderUnsupportedError(
                    "Chat Completions does not support reasoning.budget_tokens",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.enabled is False:
                raise ProviderUnsupportedError(
                    "Chat Completions does not support reasoning.enabled=False; "
                    "configure effort or provider_options explicitly",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.enabled is True and request.reasoning.effort is None:
                raise ProviderUnsupportedError(
                    "Chat Completions cannot express reasoning.enabled=True without "
                    "reasoning.effort",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.effort is not None:
                body["reasoning_effort"] = request.reasoning.effort

        self._encode_output_options(body, request, provider_id=provider_id)

        if stream and self._include_usage:
            body["stream_options"] = {"include_usage": True}

        body = merge_provider_options(
            body,
            request.provider_options,
            protocol=self.protocol,
            provider_id=provider_id,
        )
        body["stream"] = stream

        req_headers = dict(self._headers)
        if stream and not any(k.lower() == "accept" for k in req_headers):
            req_headers["Accept"] = "text/event-stream"

        return HTTPRequestSpec(
            method="POST",
            path=self._path,
            json_body=body,
            headers=req_headers,
            query=dict(self._query),
        )

    def parse_response(
        self,
        payload: dict[str, Any],
        *,
        request: LLMRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> LLMResponse:
        request_id = extract_request_id(response_headers)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderProtocolError(
                "Chat Completions response missing non-empty 'choices'",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        if len(choices) > 1:
            raise ProviderUnsupportedError(
                "Chat Completions multi-candidate responses are not supported by "
                "the single LLMResponse contract",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderProtocolError(
                "Chat Completions choice entry must be an object",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        choice_index = choice.get("index", 0)
        if isinstance(choice_index, bool) or not isinstance(choice_index, int):
            raise ProviderProtocolError(
                "Chat Completions choice 'index' must be an integer",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        if choice_index != 0:
            raise ProviderUnsupportedError(
                f"Chat Completions candidate index {choice_index} is not supported; "
                "only candidate index 0 is supported",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderProtocolError(
                "Chat Completions choice missing 'message' object",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        raw_finish = choice.get("finish_reason")
        if not isinstance(raw_finish, str) or not raw_finish:
            raise ProviderProtocolError(
                "Chat Completions response missing terminal 'finish_reason'",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        metadata: dict[str, Any] = {}
        for key in ("system_fingerprint", "service_tier"):
            if payload.get(key) is not None:
                metadata[key] = payload[key]
        if request_id is not None:
            metadata["request_id"] = request_id

        _, response = self._build_response_from_message(
            message=message,
            finish_reason_raw=raw_finish,
            model=(
                payload["model"]
                if isinstance(payload.get("model"), str) and payload["model"]
                else request.model
            ),
            response_id=(payload["id"] if isinstance(payload.get("id"), str) else None),
            usage=self._parse_usage(payload.get("usage")),
            metadata=metadata,
            request=request,
            provider_id=provider_id,
            request_id=request_id,
            allow_empty_content_string=True,
        )
        return response

    async def parse_stream(
        self,
        events: AsyncIterator[SSEEvent],
        *,
        request: LLMRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        request_id = extract_request_id(response_headers)

        model: str = request.model
        response_id: str | None = None
        metadata: dict[str, Any] = {}
        if request_id is not None:
            metadata["request_id"] = request_id

        finish_reason_raw: str | None = None
        done_seen = False
        usage: LLMUsage | None = None

        reasoning_parts: list[str] = []
        reasoning_field: str | None = None
        text_parts: list[str] = []
        annotations: list[dict[str, Any]] = []
        refusal_parts: list[str] = []
        audio_id: str | None = None
        audio_format: str | None = None
        audio_data_parts: list[str] = []
        audio_transcript_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}

        async for event in events:
            raw_data = event.data.strip()
            if raw_data == "[DONE]":
                done_seen = True
                break

            try:
                chunk = json.loads(raw_data)
            except ValueError as exc:
                raise ProviderProtocolError(
                    "Invalid JSON in Chat Completions SSE event",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                ) from exc

            if not isinstance(chunk, dict):
                raise ProviderProtocolError(
                    "Chat Completions SSE event JSON must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )

            if "error" in chunk:
                raise parse_openai_error(
                    None,
                    chunk,
                    protocol=self.protocol,
                    provider_id=provider_id,
                    response_headers=response_headers,
                )

            if isinstance(chunk.get("model"), str) and chunk["model"]:
                model = chunk["model"]
            if isinstance(chunk.get("id"), str) and chunk["id"]:
                response_id = chunk["id"]
            for key in ("system_fingerprint", "service_tier"):
                if chunk.get(key) is not None:
                    metadata[key] = chunk[key]

            if isinstance(chunk.get("usage"), dict):
                usage = self._parse_usage(chunk["usage"])

            choices = chunk.get("choices")
            if choices is None or choices == []:
                continue
            if not isinstance(choices, list):
                raise ProviderProtocolError(
                    "Chat Completions SSE 'choices' must be a list",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            if len(choices) > 1:
                raise ProviderUnsupportedError(
                    "Chat Completions multi-candidate stream chunks are not supported "
                    "by the single LLMResponse contract",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )

            choice = choices[0]
            if not isinstance(choice, dict):
                raise ProviderProtocolError(
                    "Chat Completions SSE choice must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            choice_index = choice.get("index", 0)
            if isinstance(choice_index, bool) or not isinstance(choice_index, int):
                raise ProviderProtocolError(
                    "Chat Completions SSE choice 'index' must be an integer",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            if choice_index != 0:
                raise ProviderUnsupportedError(
                    f"Chat Completions stream candidate index {choice_index} is not "
                    "supported; only candidate index 0 is supported",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )

            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                finish_reason_raw = choice["finish_reason"]

            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue

            for field_name in ("reasoning_content", "reasoning"):
                r_delta = delta.get(field_name)
                if isinstance(r_delta, str) and r_delta:
                    reasoning_field = reasoning_field or field_name
                    reasoning_parts.append(r_delta)
                    yield LLMStreamDelta(
                        item_key="reasoning_0",
                        kind="reasoning",
                        delta=r_delta,
                    )
                    break

            c_delta = delta.get("content")
            if isinstance(c_delta, str) and c_delta:
                text_parts.append(c_delta)
                yield LLMStreamDelta(
                    item_key="message_0",
                    kind="text",
                    delta=c_delta,
                    content_index=0,
                )

            raw_annotations = delta.get("annotations")
            if isinstance(raw_annotations, list):
                for ann in raw_annotations:
                    if isinstance(ann, dict):
                        annotations.append(ann)

            refusal_delta = delta.get("refusal")
            if isinstance(refusal_delta, str) and refusal_delta:
                refusal_parts.append(refusal_delta)

            audio_delta = delta.get("audio")
            if isinstance(audio_delta, dict):
                if isinstance(audio_delta.get("id"), str):
                    audio_id = audio_delta["id"]
                if isinstance(audio_delta.get("format"), str):
                    audio_format = audio_delta["format"]
                if isinstance(audio_delta.get("data"), str) and audio_delta["data"]:
                    audio_data_parts.append(audio_delta["data"])
                    yield LLMStreamDelta(
                        item_key="message_0",
                        kind="audio",
                        delta=audio_delta["data"],
                    )
                if (
                    isinstance(audio_delta.get("transcript"), str)
                    and audio_delta["transcript"]
                ):
                    audio_transcript_parts.append(audio_delta["transcript"])
                    yield LLMStreamDelta(
                        item_key="message_0",
                        kind="audio_transcript",
                        delta=audio_delta["transcript"],
                    )

            raw_tc_deltas = delta.get("tool_calls")
            if raw_tc_deltas is not None:
                if not isinstance(raw_tc_deltas, list):
                    raise ProviderProtocolError(
                        "Chat Completions SSE delta 'tool_calls' must be a list",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                for tc_delta in raw_tc_deltas:
                    if not isinstance(tc_delta, dict):
                        raise ProviderProtocolError(
                            "Chat Completions SSE tool_call delta must be an object",
                            provider_id=provider_id,
                            protocol=self.protocol,
                            request_id=request_id,
                        )
                    raw_idx = tc_delta.get("index")
                    if (
                        isinstance(raw_idx, bool)
                        or not isinstance(raw_idx, int)
                        or raw_idx < 0
                    ):
                        raise ProviderProtocolError(
                            "Chat Completions SSE tool_call delta missing valid integer 'index'",
                            provider_id=provider_id,
                            protocol=self.protocol,
                            request_id=request_id,
                        )
                    acc = tool_calls.setdefault(
                        raw_idx,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": []},
                            "extra": {},
                            "fn_extra": {},
                        },
                    )
                    if "id" in tc_delta and tc_delta["id"] is not None:
                        if not isinstance(tc_delta["id"], str):
                            raise ProviderProtocolError(
                                "Chat Completions SSE tool_call 'id' must be a string",
                                provider_id=provider_id,
                                protocol=self.protocol,
                                request_id=request_id,
                            )
                        if tc_delta["id"]:
                            acc["id"] = tc_delta["id"]
                    for k, v in tc_delta.items():
                        if k not in {"index", "id", "type", "function"}:
                            acc["extra"][k] = v

                    fn_delta = tc_delta.get("function")
                    if fn_delta is not None:
                        if not isinstance(fn_delta, dict):
                            raise ProviderProtocolError(
                                "Chat Completions SSE tool_call 'function' must be an object",
                                provider_id=provider_id,
                                protocol=self.protocol,
                                request_id=request_id,
                            )
                        if "name" in fn_delta and fn_delta["name"] is not None:
                            if not isinstance(fn_delta["name"], str):
                                raise ProviderProtocolError(
                                    "Chat Completions SSE tool_call function.name must be a string",
                                    provider_id=provider_id,
                                    protocol=self.protocol,
                                    request_id=request_id,
                                )
                            if fn_delta["name"]:
                                acc["function"]["name"] += fn_delta["name"]
                        if (
                            "arguments" in fn_delta
                            and fn_delta["arguments"] is not None
                        ):
                            if not isinstance(fn_delta["arguments"], str):
                                raise ProviderProtocolError(
                                    "Chat Completions SSE tool_call function.arguments must be a string",
                                    provider_id=provider_id,
                                    protocol=self.protocol,
                                    request_id=request_id,
                                )
                            if fn_delta["arguments"]:
                                acc["function"]["arguments"].append(
                                    fn_delta["arguments"]
                                )
                                yield LLMStreamDelta(
                                    item_key=f"tool_call_{raw_idx}",
                                    kind="tool_arguments",
                                    delta=fn_delta["arguments"],
                                )
                        for k, v in fn_delta.items():
                            if k not in _STANDARD_TOOL_FN_KEYS:
                                acc["fn_extra"][k] = v

        if not done_seen or finish_reason_raw is None:
            raise ProviderProtocolError(
                "Chat Completions stream ended without terminal finish_reason and [DONE]",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        message: dict[str, Any] = {"role": "assistant"}
        if reasoning_parts:
            message[reasoning_field or "reasoning_content"] = "".join(reasoning_parts)
        if text_parts:
            message["content"] = "".join(text_parts)
        if annotations:
            message["annotations"] = annotations
        if refusal_parts:
            message["refusal"] = "".join(refusal_parts)
        if audio_data_parts:
            combined_audio = _combine_base64_chunks(
                audio_data_parts,
                protocol=self.protocol,
                provider_id=provider_id,
                request_id=request_id,
            )
            audio_payload: dict[str, Any] = {"data": combined_audio}
            if audio_id is not None:
                audio_payload["id"] = audio_id
            if audio_format is not None:
                audio_payload["format"] = audio_format
            if audio_transcript_parts:
                audio_payload["transcript"] = "".join(audio_transcript_parts)
            message["audio"] = audio_payload
        if tool_calls:
            assembled_tcs: list[dict[str, Any]] = []
            for idx in sorted(tool_calls):
                acc = tool_calls[idx]
                fn_obj: dict[str, Any] = {
                    **acc["fn_extra"],
                    "name": acc["function"]["name"],
                    "arguments": "".join(acc["function"]["arguments"]),
                }
                assembled_tcs.append(
                    {
                        **acc["extra"],
                        "id": acc["id"],
                        "type": acc["type"],
                        "function": fn_obj,
                    }
                )
            message["tool_calls"] = assembled_tcs

        keyed_items, response = self._build_response_from_message(
            message=message,
            finish_reason_raw=finish_reason_raw,
            model=model,
            response_id=response_id,
            usage=usage,
            metadata=metadata,
            request=request,
            provider_id=provider_id,
            request_id=request_id,
            allow_empty_content_string=False,
        )
        for item_key, item in keyed_items:
            yield LLMStreamItem(item_key=item_key, item=item)
        yield LLMStreamCompleted(response=response)

    def parse_error(
        self,
        status_code: int,
        payload: Any,
        *,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> ProviderError:
        return parse_openai_error(
            status_code,
            payload,
            protocol=self.protocol,
            provider_id=provider_id,
            response_headers=response_headers,
        )

    def _build_response_from_message(
        self,
        *,
        message: dict[str, Any],
        finish_reason_raw: str,
        model: str,
        response_id: str | None,
        usage: LLMUsage | None,
        metadata: dict[str, Any],
        request: LLMRequest,
        provider_id: str | None,
        request_id: str | None,
        allow_empty_content_string: bool,
    ) -> tuple[list[tuple[str, LLMOutputItem]], LLMResponse]:
        native_pid = provider_id if provider_id is not None else ""
        keyed_items: list[tuple[str, LLMOutputItem]] = []

        for field_name in ("reasoning_content", "reasoning"):
            raw_reasoning = message.get(field_name)
            if isinstance(raw_reasoning, str) and raw_reasoning:
                keyed_items.append(
                    (
                        "reasoning_0",
                        LLMReasoning(
                            text=raw_reasoning,
                            native=LLMNativeData(
                                provider_id=native_pid,
                                protocol=self.protocol,
                                payload={field_name: raw_reasoning},
                            ),
                        ),
                    )
                )
                break

        content_parts: list[LLMContent] = []
        raw_content = message.get("content")
        raw_annotations = message.get("annotations")
        annotations = (
            tuple(a for a in raw_annotations if isinstance(a, dict))
            if isinstance(raw_annotations, list)
            else ()
        )
        if isinstance(raw_content, str) and (
            raw_content
            or (
                allow_empty_content_string
                and not message.get("tool_calls")
                and not message.get("refusal")
                and not message.get("audio")
            )
        ):
            content_parts.append(TextContent(text=raw_content, annotations=annotations))

        raw_audio = message.get("audio")
        if isinstance(raw_audio, dict) and isinstance(raw_audio.get("data"), str):
            audio_mime = self._resolve_audio_mime_type(
                request,
                provider_id=provider_id,
                raw_audio=raw_audio,
            )
            content_parts.append(
                AudioContent(
                    source=DataSource(data=raw_audio["data"], mime_type=audio_mime),
                    transcript=(
                        raw_audio["transcript"]
                        if isinstance(raw_audio.get("transcript"), str)
                        else None
                    ),
                    native=LLMNativeData(
                        provider_id=native_pid,
                        protocol=self.protocol,
                        payload=dict(raw_audio),
                    ),
                )
            )

        if content_parts:
            keyed_items.append(
                (
                    "message_0",
                    LLMMessage(role="assistant", content=tuple(content_parts)),
                )
            )

        raw_tool_calls = message.get("tool_calls")
        if raw_tool_calls is not None:
            if not isinstance(raw_tool_calls, list):
                raise ProviderProtocolError(
                    "Chat Completions message 'tool_calls' must be a list",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            for idx, tc in enumerate(raw_tool_calls):
                if not isinstance(tc, dict):
                    raise ProviderProtocolError(
                        "Chat Completions tool_call entry must be an object",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                fn = tc.get("function")
                call_id = tc.get("id")
                fn_name = fn.get("name") if isinstance(fn, dict) else None
                if (
                    not isinstance(fn, dict)
                    or not isinstance(call_id, str)
                    or not call_id
                    or not isinstance(fn_name, str)
                    or not fn_name
                ):
                    raise ProviderProtocolError(
                        "Chat Completions tool_call missing non-empty id or function.name",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                arguments = fn.get("arguments", "")
                if not isinstance(arguments, str):
                    raise ProviderProtocolError(
                        "Chat Completions tool_call function.arguments must be a string",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                has_extra = any(k not in _STANDARD_TOOL_CALL_KEYS for k in tc) or any(
                    k not in _STANDARD_TOOL_FN_KEYS for k in fn
                )
                tc_native = (
                    LLMNativeData(
                        provider_id=native_pid,
                        protocol=self.protocol,
                        payload=dict(tc),
                    )
                    if has_extra
                    else None
                )
                keyed_items.append(
                    (
                        f"tool_call_{idx}",
                        LLMToolCall(
                            call_id=call_id,
                            name=fn_name,
                            arguments=arguments,
                            native=tc_native,
                        ),
                    )
                )

        raw_refusal = message.get("refusal")
        refusal = raw_refusal if isinstance(raw_refusal, str) and raw_refusal else None
        finish_reason: LLMFinishReason = _FINISH_REASON_MAP.get(
            finish_reason_raw, "other"
        )

        response = LLMResponse(
            model=model,
            output=tuple(item for _, item in keyed_items),
            finish_reason=finish_reason,
            refusal=refusal,
            usage=usage,
            provider_response_id=response_id,
            provider_metadata=metadata,
        )
        return keyed_items, response

    def _resolve_audio_mime_type(
        self,
        request: LLMRequest,
        *,
        provider_id: str | None,
        raw_audio: Mapping[str, Any],
    ) -> str:
        raw_mime = raw_audio.get("mime_type")
        if isinstance(raw_mime, str) and raw_mime:
            return raw_mime

        raw_fmt = raw_audio.get("format")
        if isinstance(raw_fmt, str) and raw_fmt:
            return _AUDIO_FORMAT_TO_MIME.get(
                raw_fmt.lower(), f"audio/{raw_fmt.lower()}"
            )

        effective_audio: Any = (
            dict(request.output_options.audio)
            if request.output_options.audio is not None
            else None
        )
        for option in request.provider_options:
            if (
                option.protocol == self.protocol
                and option.provider_id is None
                and "audio" in option.values
            ):
                effective_audio = option.values["audio"]
        if provider_id is not None:
            for option in request.provider_options:
                if (
                    option.protocol == self.protocol
                    and option.provider_id == provider_id
                    and "audio" in option.values
                ):
                    effective_audio = option.values["audio"]

        if isinstance(effective_audio, dict):
            req_fmt = effective_audio.get("format")
            if isinstance(req_fmt, str) and req_fmt:
                return _AUDIO_FORMAT_TO_MIME.get(
                    req_fmt.lower(), f"audio/{req_fmt.lower()}"
                )

        return "audio/wav"

    def _encode_messages(
        self,
        request: LLMRequest,
        *,
        provider_id: str | None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []

        if request.instructions is not None:
            if isinstance(request.instructions, str):
                messages.append({"role": "system", "content": request.instructions})
            elif len(request.instructions) == 1:
                messages.append(
                    {"role": "system", "content": request.instructions[0].text}
                )
            elif request.instructions:
                messages.append(
                    {
                        "role": "system",
                        "content": [
                            {"type": "text", "text": part.text}
                            for part in request.instructions
                        ],
                    }
                )

        pending_assistant: dict[str, Any] | None = None
        assistant_has_message = False

        def flush_assistant() -> None:
            nonlocal pending_assistant, assistant_has_message
            if pending_assistant is not None:
                messages.append(pending_assistant)
                pending_assistant = None
                assistant_has_message = False

        for item in request.input:
            if isinstance(item, LLMMessage) and item.role != "assistant":
                flush_assistant()
                messages.append(
                    {
                        "role": item.role,
                        "content": self._encode_message_content(
                            item.content,
                            provider_id=provider_id,
                        ),
                    }
                )
            elif isinstance(item, LLMReasoning):
                if item.native is not None:
                    check_native_compatibility(
                        item.native,
                        protocol=self.protocol,
                        provider_id=provider_id,
                    )
                if item.text is None and (
                    item.encrypted_content is not None
                    or item.signature is not None
                    or item.redacted
                ):
                    raise ProviderUnsupportedError(
                        "Chat Completions cannot replay encrypted, signed, or "
                        "redacted reasoning without plaintext text",
                        provider_id=provider_id,
                        protocol=self.protocol,
                    )
                if (
                    pending_assistant is None
                    or assistant_has_message
                    or "tool_calls" in pending_assistant
                ):
                    flush_assistant()
                    pending_assistant = {"role": "assistant", "content": None}
                if item.text is not None:
                    field_name = "reasoning_content"
                    if (
                        item.native is not None
                        and isinstance(item.native.payload, dict)
                        and "reasoning" in item.native.payload
                        and "reasoning_content" not in item.native.payload
                    ):
                        field_name = "reasoning"
                    existing = pending_assistant.get(field_name)
                    pending_assistant[field_name] = (
                        f"{existing}{item.text}" if existing else item.text
                    )
            elif isinstance(item, LLMMessage) and item.role == "assistant":
                if (
                    pending_assistant is None
                    or assistant_has_message
                    or "tool_calls" in pending_assistant
                ):
                    flush_assistant()
                    pending_assistant = {"role": "assistant", "content": None}
                text_chunks: list[str] = []
                audio_ref: dict[str, Any] | None = None
                for part in item.content:
                    if isinstance(part, TextContent):
                        text_chunks.append(part.text)
                    elif (
                        isinstance(part, AudioContent)
                        and part.native is not None
                        and isinstance(part.native.payload, dict)
                        and isinstance(part.native.payload.get("id"), str)
                    ):
                        check_native_compatibility(
                            part.native,
                            protocol=self.protocol,
                            provider_id=provider_id,
                        )
                        audio_ref = {"id": part.native.payload["id"]}
                    else:
                        raise ProviderUnsupportedError(
                            f"Chat Completions assistant message does not support "
                            f"{type(part).__name__}",
                            provider_id=provider_id,
                            protocol=self.protocol,
                        )
                if text_chunks:
                    pending_assistant["content"] = "".join(text_chunks)
                if audio_ref is not None:
                    pending_assistant["audio"] = audio_ref
                assistant_has_message = True
            elif isinstance(item, LLMToolCall):
                if pending_assistant is None:
                    pending_assistant = {"role": "assistant", "content": None}
                tc_payload: dict[str, Any] = {}
                fn_extra: dict[str, Any] = {}
                if item.native is not None:
                    check_native_compatibility(
                        item.native,
                        protocol=self.protocol,
                        provider_id=provider_id,
                    )
                    if isinstance(item.native.payload, dict):
                        tc_payload = dict(item.native.payload)
                        native_fn = tc_payload.get("function")
                        if isinstance(native_fn, dict):
                            fn_extra = dict(native_fn)
                fn_extra["name"] = item.name
                fn_extra["arguments"] = item.arguments
                tc_payload["id"] = item.call_id
                tc_payload["type"] = "function"
                tc_payload["function"] = fn_extra
                tc_list = pending_assistant.setdefault("tool_calls", [])
                tc_list.append(tc_payload)
            elif isinstance(item, LLMToolResult):
                flush_assistant()
                messages.append(self._encode_tool_result(item, provider_id=provider_id))
            elif isinstance(item, LLMProviderItem):
                flush_assistant()
                check_native_compatibility(
                    item.native,
                    protocol=self.protocol,
                    provider_id=provider_id,
                )
                if (
                    not isinstance(item.native.payload, dict)
                    or "role" not in item.native.payload
                ):
                    raise ProviderUnsupportedError(
                        "Chat Completions LLMProviderItem payload must be a message "
                        "dict with 'role'",
                        provider_id=provider_id,
                        protocol=self.protocol,
                    )
                messages.append(dict(item.native.payload))

        flush_assistant()
        return messages

    def _encode_message_content(
        self,
        parts: tuple[LLMContent, ...],
        *,
        provider_id: str | None,
    ) -> str | list[dict[str, Any]]:
        if len(parts) == 1 and isinstance(parts[0], TextContent):
            return parts[0].text
        return [
            self._encode_content_part(part, provider_id=provider_id) for part in parts
        ]

    def _encode_content_part(
        self,
        part: LLMContent,
        *,
        provider_id: str | None,
    ) -> dict[str, Any]:
        if isinstance(part, TextContent):
            return {"type": "text", "text": part.text}
        if isinstance(part, ImageContent):
            src = part.source
            if isinstance(src, AssetSource):
                raise ProviderUnsupportedError(
                    "Unresolved AssetSource is not supported; resolve before calling provider",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if isinstance(src, URLSource):
                image_url: dict[str, Any] = {"url": src.url}
            elif isinstance(src, DataSource):
                image_url = {"url": f"data:{src.mime_type};base64,{src.data}"}
            else:
                raise ProviderUnsupportedError(
                    "Chat Completions image_url does not support ProviderSource",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if part.detail is not None:
                image_url["detail"] = part.detail
            return {"type": "image_url", "image_url": image_url}
        if isinstance(part, AudioContent):
            src = part.source
            if isinstance(src, AssetSource):
                raise ProviderUnsupportedError(
                    "Unresolved AssetSource is not supported; resolve before calling provider",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if not isinstance(src, DataSource):
                raise ProviderUnsupportedError(
                    "Chat Completions input_audio only supports DataSource",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            audio_format = _AUDIO_MIME_TO_FORMAT.get(src.mime_type.lower())
            if audio_format is None:
                raise ProviderUnsupportedError(
                    f"Unsupported audio mime_type for Chat Completions: {src.mime_type!r}",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            return {
                "type": "input_audio",
                "input_audio": {"data": src.data, "format": audio_format},
            }
        if isinstance(part, FileContent):
            src = part.source
            if isinstance(src, AssetSource):
                raise ProviderUnsupportedError(
                    "Unresolved AssetSource is not supported; resolve before calling provider",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if isinstance(src, DataSource):
                file_obj: dict[str, Any] = {
                    "file_data": f"data:{src.mime_type};base64,{src.data}"
                }
                if part.filename is not None:
                    file_obj["filename"] = part.filename
                return {"type": "file", "file": file_obj}
            if isinstance(src, ProviderSource):
                check_provider_source(
                    src, protocol=self.protocol, provider_id=provider_id
                )
                return {"type": "file", "file": {"file_id": src.file_id}}
            raise ProviderUnsupportedError(
                "Chat Completions file content does not support URLSource",
                provider_id=provider_id,
                protocol=self.protocol,
            )
        if isinstance(part, VideoContent):
            raise ProviderUnsupportedError(
                "Chat Completions does not support VideoContent",
                provider_id=provider_id,
                protocol=self.protocol,
            )
        raise ProviderUnsupportedError(
            f"Unsupported content part: {type(part).__name__}",
            provider_id=provider_id,
            protocol=self.protocol,
        )

    def _encode_tool_result(
        self,
        item: LLMToolResult,
        *,
        provider_id: str | None,
    ) -> dict[str, Any]:
        if item.content:
            text_parts: list[str] = []
            for part in item.content:
                if not isinstance(part, TextContent):
                    raise ProviderUnsupportedError(
                        "Chat Completions tool messages only support text content",
                        provider_id=provider_id,
                        protocol=self.protocol,
                    )
                text_parts.append(part.text)
            content = "".join(text_parts)
        elif item.structured_content is not None:
            content = json.dumps(item.structured_content, ensure_ascii=False)
        else:
            content = ""
        return {
            "role": "tool",
            "tool_call_id": item.call_id,
            "content": content,
        }

    def _encode_output_options(
        self,
        body: dict[str, Any],
        request: LLMRequest,
        *,
        provider_id: str | None,
    ) -> None:
        opts = request.output_options
        if "image" in opts.modalities or opts.image is not None:
            raise ProviderUnsupportedError(
                "Chat Completions does not support image output modality",
                provider_id=provider_id,
                protocol=self.protocol,
            )
        if opts.modalities != ("text",):
            body["modalities"] = list(opts.modalities)
        if opts.audio is not None:
            body["audio"] = dict(opts.audio)

        fmt = opts.text_format
        if isinstance(fmt, LLMTextFormat):
            return
        if isinstance(fmt, LLMJsonFormat):
            body["response_format"] = {"type": "json_object"}
            return
        if isinstance(fmt, LLMJsonSchemaFormat):
            schema_obj: dict[str, Any] = {
                "name": fmt.name,
                "schema": (
                    prepare_strict_json_schema(fmt.json_schema)
                    if fmt.strict is True
                    else fmt.json_schema
                ),
                "strict": fmt.strict,
            }
            if fmt.description is not None:
                schema_obj["description"] = fmt.description
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": schema_obj,
            }

    @staticmethod
    def _parse_usage(raw: Any) -> LLMUsage | None:
        if not isinstance(raw, dict):
            return None
        completion_details = raw.get("completion_tokens_details")
        prompt_details = raw.get("prompt_tokens_details")
        reasoning_tokens = (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, dict)
            else None
        )
        cache_read_tokens = (
            prompt_details.get("cached_tokens")
            if isinstance(prompt_details, dict)
            else None
        )
        return LLMUsage(
            input_tokens=raw.get("prompt_tokens"),
            output_tokens=raw.get("completion_tokens"),
            total_tokens=raw.get("total_tokens"),
            reasoning_tokens=reasoning_tokens,
            cache_read_tokens=cache_read_tokens,
            native=dict(raw),
        )
