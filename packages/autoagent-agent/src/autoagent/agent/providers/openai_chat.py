"""OpenAI-compatible Chat Completions protocol adapter."""

import base64
import binascii
from collections.abc import AsyncIterator, Mapping
from typing import Any

from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    DataSource,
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
    encode_json_schema_format,
    encode_tool_function,
    extract_reasoning_effort,
    parse_llm_usage,
    parse_openai_error,
    parse_sse_json,
    resolve_response_model,
    stream_headers,
)
from autoagent.agent.providers.base import (
    HTTPRequestSpec,
    collect_provider_options,
    extract_request_id,
)
from autoagent.agent.providers.errors import (
    ProviderError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)
from autoagent.agent.providers.sse import SSEEvent

_AUDIO_MIME_TO_FORMAT = {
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

_AUDIO_FORMAT_TO_MIME = {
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

_STD_TC_KEYS = frozenset({"id", "type", "function"})
_STD_FN_KEYS = frozenset({"name", "arguments"})
_STD_AUDIO_KEYS = frozenset({"data", "transcript", "format", "mime_type"})
_GENERATION_DELTA_KEYS = (
    "content",
    "reasoning_content",
    "reasoning",
    "refusal",
    "audio",
    "tool_calls",
)


def _combine_base64_chunks(
    chunks: list[str],
    *,
    protocol: str,
    provider_id: str | None,
    request_id: str | None,
) -> str:
    """Combine streamed Base64 audio chunks without corrupting padded frames."""
    parts = [c.strip() for c in chunks if c.strip()]
    if len(parts) <= 1:
        return parts[0] if parts else ""

    decoded: list[bytes] = []
    for part in parts:
        try:
            decoded.append(base64.b64decode(part, validate=True))
        except (binascii.Error, ValueError):
            joined = "".join(parts)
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
    return base64.b64encode(b"".join(decoded)).decode("ascii")


def _resolve_audio_mime(
    raw_audio: Mapping[str, Any], effective_audio_config: Any
) -> str:
    if isinstance(raw_audio.get("mime_type"), str) and raw_audio["mime_type"]:
        return raw_audio["mime_type"]
    if isinstance(raw_audio.get("format"), str) and raw_audio["format"]:
        fmt = raw_audio["format"].lower()
        return _AUDIO_FORMAT_TO_MIME.get(fmt, f"audio/{fmt}")
    if isinstance(effective_audio_config, dict) and isinstance(
        effective_audio_config.get("format"), str
    ):
        fmt = effective_audio_config["format"].lower()
        if fmt:
            return _AUDIO_FORMAT_TO_MIME.get(fmt, f"audio/{fmt}")
    return "application/octet-stream"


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

    def _proto(
        self, msg: str, provider_id: str | None, request_id: str | None = None
    ) -> ProviderProtocolError:
        return ProviderProtocolError(
            msg, provider_id=provider_id, protocol=self.protocol, request_id=request_id
        )

    def _unsup(
        self, msg: str, provider_id: str | None, request_id: str | None = None
    ) -> ProviderUnsupportedError:
        return ProviderUnsupportedError(
            msg, provider_id=provider_id, protocol=self.protocol, request_id=request_id
        )

    def build_request(
        self, request: LLMRequest, *, stream: bool, provider_id: str | None = None
    ) -> HTTPRequestSpec:
        overrides = collect_provider_options(
            request.provider_options, protocol=self.protocol, provider_id=provider_id
        )
        body: dict[str, Any] = {
            "model": request.model,
            "messages": self._encode_messages(request, provider_id=provider_id),
        }
        if request.tools and "tools" not in overrides:
            body["tools"] = [
                {
                    "type": "function",
                    "function": encode_tool_function(
                        t, protocol=self.protocol, provider_id=provider_id
                    ),
                }
                for t in request.tools
            ]
        if request.tool_choice is not None:
            body["tool_choice"] = (
                {"type": "function", "function": {"name": request.tool_choice.name}}
                if isinstance(request.tool_choice, LLMNamedToolChoice)
                else request.tool_choice
            )
        for attr, key in (
            ("parallel_tool_calls", "parallel_tool_calls"),
            ("max_output_tokens", "max_completion_tokens"),
            ("temperature", "temperature"),
            ("top_p", "top_p"),
        ):
            val = getattr(request, attr)
            if val is not None:
                body[key] = val
        if request.stop_sequences:
            body["stop"] = list(request.stop_sequences)

        effort = extract_reasoning_effort(
            request.reasoning, protocol=self.protocol, provider_id=provider_id
        )
        if effort is not None:
            body["reasoning_effort"] = effort

        self._encode_output_options(
            body,
            request,
            provider_id=provider_id,
            skip_response_format="response_format" in overrides,
        )
        if stream and self._include_usage:
            body["stream_options"] = {"include_usage": True}

        body = {**body, **overrides, "stream": stream}
        return HTTPRequestSpec(
            method="POST",
            path=self._path,
            json_body=body,
            headers=stream_headers(self._headers, stream=stream),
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
        choice = self._single_choice(
            payload.get("choices"), False, provider_id, request_id
        )
        assert choice is not None
        message = choice.get("message")
        if not isinstance(message, dict):
            raise self._proto(
                "Chat Completions choice missing 'message' object",
                provider_id,
                request_id,
            )
        raw_finish = choice.get("finish_reason")
        if not isinstance(raw_finish, str) or not raw_finish:
            raise self._proto(
                "Chat Completions response missing terminal 'finish_reason'",
                provider_id,
                request_id,
            )

        overrides = collect_provider_options(
            request.provider_options, protocol=self.protocol, provider_id=provider_id
        )
        metadata = {
            k: payload[k]
            for k in ("system_fingerprint", "service_tier")
            if payload.get(k) is not None
        }
        if request_id is not None:
            metadata["request_id"] = request_id

        keyed_items = self._decode_message_items(
            message,
            effective_audio=overrides.get("audio", request.output_options.audio),
            provider_id=provider_id,
            request_id=request_id,
        )
        raw_refusal = message.get("refusal")
        return LLMResponse(
            model=resolve_response_model(
                payload.get("model"),
                request_model=request.model,
                overrides=overrides,
            ),
            output=tuple(item for _, item in keyed_items),
            finish_reason=_FINISH_REASON_MAP.get(raw_finish, "other"),
            refusal=(
                raw_refusal if isinstance(raw_refusal, str) and raw_refusal else None
            ),
            usage=self._parse_usage(payload.get("usage")),
            provider_response_id=(
                payload["id"] if isinstance(payload.get("id"), str) else None
            ),
            provider_metadata=metadata,
        )

    async def parse_stream(
        self,
        events: AsyncIterator[SSEEvent],
        *,
        request: LLMRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        request_id = extract_request_id(response_headers)
        overrides = collect_provider_options(
            request.provider_options, protocol=self.protocol, provider_id=provider_id
        )
        model = resolve_response_model(
            None, request_model=request.model, overrides=overrides
        )
        response_id: str | None = None
        metadata: dict[str, Any] = {"request_id": request_id} if request_id else {}
        finish_reason_raw: str | None = None
        done_seen = False
        usage: LLMUsage | None = None

        reasoning_parts: list[str] = []
        reasoning_field: str | None = None
        text_parts: list[str] = []
        annotations: list[dict[str, Any]] = []
        refusal_parts: list[str] = []
        audio_meta: dict[str, Any] = {}
        audio_data: list[str] = []
        audio_transcript: list[str] = []
        tc_entries: dict[int, dict[str, Any]] = {}
        tc_buffers: dict[int, list[str]] = {}

        async for event in events:
            raw_data = event.data.strip()
            if raw_data == "[DONE]":
                done_seen = True
                break

            chunk = parse_sse_json(
                raw_data,
                protocol=self.protocol,
                provider_id=provider_id,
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

            choice = self._single_choice(
                chunk.get("choices"), True, provider_id, request_id
            )
            if choice is None:
                continue

            # R16: capture whether a terminal finish_reason was already seen BEFORE
            # updating state for the current chunk, so repeated finish_reason chunks
            # carrying new generation deltas are rejected.
            already_finished = finish_reason_raw is not None
            raw_finish = choice.get("finish_reason")
            if raw_finish is not None:
                if not isinstance(raw_finish, str) or not raw_finish:
                    raise self._proto(
                        "Chat Completions SSE 'finish_reason' must be a non-empty string",
                        provider_id,
                        request_id,
                    )
                if already_finished and finish_reason_raw != raw_finish:
                    raise self._proto(
                        f"Conflicting finish_reason in stream: {raw_finish!r}",
                        provider_id,
                        request_id,
                    )
                finish_reason_raw = raw_finish

            delta = choice.get("delta")
            if not isinstance(delta, dict) or not delta:
                continue
            if already_finished and any(delta.get(k) for k in _GENERATION_DELTA_KEYS):
                raise self._proto(
                    "Chat Completions stream emitted generation deltas after finish_reason",
                    provider_id,
                    request_id,
                )

            for field_name in ("reasoning_content", "reasoning"):
                r_delta = delta.get(field_name)
                if isinstance(r_delta, str) and r_delta:
                    reasoning_field = reasoning_field or field_name
                    reasoning_parts.append(r_delta)
                    yield LLMStreamDelta(
                        item_key="reasoning_0", kind="reasoning", delta=r_delta
                    )
                    break

            c_delta = delta.get("content")
            if isinstance(c_delta, str) and c_delta:
                text_parts.append(c_delta)
                yield LLMStreamDelta(
                    item_key="message_0", kind="text", delta=c_delta, content_index=0
                )

            if isinstance(delta.get("annotations"), list):
                annotations.extend(
                    a for a in delta["annotations"] if isinstance(a, dict)
                )

            if isinstance(delta.get("refusal"), str) and delta["refusal"]:
                refusal_parts.append(delta["refusal"])

            audio_delta = delta.get("audio")
            if isinstance(audio_delta, dict):
                for key in ("id", "format", "mime_type"):
                    if isinstance(audio_delta.get(key), str):
                        audio_meta[key] = audio_delta[key]
                if isinstance(audio_delta.get("data"), str) and audio_delta["data"]:
                    audio_data.append(audio_delta["data"])
                    yield LLMStreamDelta(
                        item_key="message_0", kind="audio", delta=audio_delta["data"]
                    )
                if (
                    isinstance(audio_delta.get("transcript"), str)
                    and audio_delta["transcript"]
                ):
                    audio_transcript.append(audio_delta["transcript"])
                    yield LLMStreamDelta(
                        item_key="message_0",
                        kind="audio_transcript",
                        delta=audio_delta["transcript"],
                    )

            if delta.get("tool_calls") is not None:
                for stream_delta in self._accumulate_tool_calls(
                    delta["tool_calls"], tc_entries, tc_buffers, provider_id, request_id
                ):
                    yield stream_delta

        if not done_seen or finish_reason_raw is None:
            raise self._proto(
                "Chat Completions stream ended without terminal finish_reason and [DONE]",
                provider_id,
                request_id,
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
        if audio_data:
            message["audio"] = {
                **audio_meta,
                "data": _combine_base64_chunks(
                    audio_data,
                    protocol=self.protocol,
                    provider_id=provider_id,
                    request_id=request_id,
                ),
                **(
                    {"transcript": "".join(audio_transcript)}
                    if audio_transcript
                    else {}
                ),
            }

        sorted_tc_indices = sorted(tc_entries)
        if sorted_tc_indices:
            assembled_tcs: list[dict[str, Any]] = []
            for idx in sorted_tc_indices:
                entry = tc_entries[idx]
                entry.setdefault("type", "function")
                if idx in tc_buffers:
                    joined = "".join(tc_buffers[idx])
                    if entry["type"] == "function":
                        entry.setdefault("function", {"name": ""})["arguments"] = joined
                    elif entry["type"] == "custom" and isinstance(
                        entry.get("custom"), dict
                    ):
                        entry["custom"]["input"] = joined
                assembled_tcs.append(entry)
            message["tool_calls"] = assembled_tcs

        keyed_items = self._decode_message_items(
            message,
            effective_audio=overrides.get("audio", request.output_options.audio),
            tool_call_indices=sorted_tc_indices,
            provider_id=provider_id,
            request_id=request_id,
        )
        for item_key, item in keyed_items:
            yield LLMStreamItem(item_key=item_key, item=item)

        yield LLMStreamCompleted(
            response=LLMResponse(
                model=model,
                output=tuple(item for _, item in keyed_items),
                finish_reason=_FINISH_REASON_MAP.get(finish_reason_raw, "other"),
                refusal="".join(refusal_parts) if refusal_parts else None,
                usage=usage,
                provider_response_id=response_id,
                provider_metadata=metadata,
            )
        )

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

    def _single_choice(
        self,
        choices: Any,
        allow_empty: bool,
        provider_id: str | None,
        request_id: str | None,
    ) -> dict[str, Any] | None:
        if allow_empty and (choices is None or choices == []):
            return None
        if not isinstance(choices, list) or not choices:
            raise self._proto(
                "Chat Completions response missing non-empty 'choices'",
                provider_id,
                request_id,
            )
        if len(choices) > 1:
            raise self._unsup(
                "Chat Completions multi-candidate responses are not supported by "
                "the single LLMResponse contract",
                provider_id,
                request_id,
            )
        choice = choices[0]
        if not isinstance(choice, dict):
            raise self._proto(
                "Chat Completions choice entry must be an object",
                provider_id,
                request_id,
            )
        idx = choice.get("index", 0)
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise self._proto(
                "Chat Completions choice 'index' must be an integer",
                provider_id,
                request_id,
            )
        if idx != 0:
            raise self._unsup(
                f"Chat Completions candidate index {idx} is not supported; only index 0 is supported",
                provider_id,
                request_id,
            )
        return choice

    def _accumulate_tool_calls(
        self,
        raw_deltas: Any,
        tc_entries: dict[int, dict[str, Any]],
        tc_buffers: dict[int, list[str]],
        provider_id: str | None,
        request_id: str | None,
    ) -> list[LLMStreamDelta]:
        if not isinstance(raw_deltas, list):
            raise self._proto(
                "Chat Completions SSE delta 'tool_calls' must be a list",
                provider_id,
                request_id,
            )
        emitted: list[LLMStreamDelta] = []
        for tc in raw_deltas:
            if not isinstance(tc, dict):
                raise self._proto(
                    "Chat Completions SSE tool_call delta must be an object",
                    provider_id,
                    request_id,
                )
            idx = tc.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                raise self._proto(
                    "Chat Completions SSE tool_call delta missing valid integer 'index'",
                    provider_id,
                    request_id,
                )
            entry = tc_entries.setdefault(idx, {})

            tc_id = tc.get("id")
            if tc_id is not None:
                if not isinstance(tc_id, str):
                    raise self._proto(
                        "Chat Completions SSE tool_call 'id' must be a string",
                        provider_id,
                        request_id,
                    )
                if tc_id:
                    if entry.get("id") and entry["id"] != tc_id:
                        raise self._proto(
                            f"Conflicting tool_call id {tc_id!r} for index {idx}",
                            provider_id,
                            request_id,
                        )
                    entry["id"] = tc_id

            tc_type = tc.get("type")
            if tc_type is not None:
                if not isinstance(tc_type, str) or not tc_type:
                    raise self._proto(
                        "Chat Completions SSE tool_call 'type' must be a non-empty string",
                        provider_id,
                        request_id,
                    )
                if entry.get("type") is not None and entry["type"] != tc_type:
                    raise self._proto(
                        f"Conflicting tool_call type {tc_type!r} for index {idx}",
                        provider_id,
                        request_id,
                    )
                entry["type"] = tc_type

            fn = tc.get("function")
            if fn is not None:
                if not isinstance(fn, dict):
                    raise self._proto(
                        "Chat Completions SSE tool_call 'function' must be an object",
                        provider_id,
                        request_id,
                    )
                entry.setdefault("type", "function")
                fn_entry = entry.setdefault("function", {"name": "", "arguments": ""})
                for field in ("name", "arguments"):
                    val = fn.get(field)
                    if val is not None and not isinstance(val, str):
                        raise self._proto(
                            f"Chat Completions SSE tool_call function.{field} must be a string",
                            provider_id,
                            request_id,
                        )
                if fn.get("name"):
                    fn_entry["name"] += fn["name"]
                if fn.get("arguments"):
                    tc_buffers.setdefault(idx, []).append(fn["arguments"])
                    if entry["type"] == "function":
                        emitted.append(
                            LLMStreamDelta(
                                item_key=f"tool_call_{idx}",
                                kind="tool_arguments",
                                delta=fn["arguments"],
                            )
                        )
                for k, v in fn.items():
                    if k not in _STD_FN_KEYS and v is not None:
                        fn_entry[k] = v

            # R17: only accumulate custom.input incrementally; do not guess aggregation
            # for arbitrary unknown string fields.
            custom = tc.get("custom")
            if entry.get("type") == "custom" and isinstance(custom, dict):
                custom_entry = entry.setdefault("custom", {})
                for k, v in custom.items():
                    if k == "input" and isinstance(v, str):
                        tc_buffers.setdefault(idx, []).append(v)
                    elif v is not None:
                        custom_entry[k] = v

            for k, v in tc.items():
                if k in {"index", "id", "type", "function"} or v is None:
                    continue
                if (
                    k == "custom"
                    and entry.get("type") == "custom"
                    and isinstance(v, dict)
                ):
                    continue
                entry[k] = v
        return emitted

    def _decode_message_items(
        self,
        message: dict[str, Any],
        *,
        effective_audio: Any,
        provider_id: str | None,
        request_id: str | None,
        tool_call_indices: list[int] | None = None,
    ) -> list[tuple[str, LLMOutputItem]]:
        native_pid = provider_id if provider_id is not None else ""
        keyed_items: list[tuple[str, LLMOutputItem]] = []

        for field_name in ("reasoning_content", "reasoning"):
            raw_reasoning = message.get(field_name)
            if isinstance(raw_reasoning, str) and raw_reasoning:
                native = (
                    LLMNativeData(
                        provider_id=provider_id,
                        protocol=self.protocol,
                        payload={field_name: raw_reasoning},
                    )
                    if provider_id is not None
                    else None
                )
                keyed_items.append(
                    ("reasoning_0", LLMReasoning(text=raw_reasoning, native=native))
                )
                break

        content_parts: list[LLMContent] = []
        raw_content = message.get("content")
        raw_ann = message.get("annotations")
        annotations = (
            tuple(a for a in raw_ann if isinstance(a, dict))
            if isinstance(raw_ann, list)
            else ()
        )
        if isinstance(raw_content, str) and (
            raw_content
            or (
                not message.get("tool_calls")
                and not message.get("refusal")
                and not message.get("audio")
            )
        ):
            content_parts.append(TextContent(text=raw_content, annotations=annotations))

        raw_audio = message.get("audio")
        if isinstance(raw_audio, dict) and isinstance(raw_audio.get("data"), str):
            needs_audio_native = provider_id is not None or any(
                k not in _STD_AUDIO_KEYS for k in raw_audio
            )
            content_parts.append(
                AudioContent(
                    source=DataSource(
                        data=raw_audio["data"],
                        mime_type=_resolve_audio_mime(raw_audio, effective_audio),
                    ),
                    transcript=(
                        raw_audio["transcript"]
                        if isinstance(raw_audio.get("transcript"), str)
                        else None
                    ),
                    native=(
                        LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload=dict(raw_audio),
                        )
                        if needs_audio_native
                        else None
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

        raw_tcs = message.get("tool_calls")
        if raw_tcs is not None:
            if not isinstance(raw_tcs, list):
                raise self._proto(
                    "Chat Completions message 'tool_calls' must be a list",
                    provider_id,
                    request_id,
                )
            for pos, tc in enumerate(raw_tcs):
                key_idx = (
                    tool_call_indices[pos] if tool_call_indices is not None else pos
                )
                keyed_items.append(
                    (
                        f"tool_call_{key_idx}",
                        self._decode_tool_call(tc, native_pid, provider_id, request_id),
                    )
                )
        return keyed_items

    def _decode_tool_call(
        self,
        tc: Any,
        native_pid: str,
        provider_id: str | None,
        request_id: str | None,
    ) -> LLMOutputItem:
        if not isinstance(tc, dict):
            raise self._proto(
                "Chat Completions tool_call entry must be an object",
                provider_id,
                request_id,
            )
        tc_type = tc.get("type")
        if tc_type is None and "function" in tc:
            tc_type = "function"
        if not isinstance(tc_type, str) or not tc_type:
            raise self._proto(
                "Chat Completions tool_call missing valid 'type'",
                provider_id,
                request_id,
            )
        if tc_type != "function":
            return LLMProviderItem(
                provider_type=f"tool_call.{tc_type}",
                id=tc["id"] if isinstance(tc.get("id"), str) else None,
                native=LLMNativeData(
                    provider_id=native_pid,
                    protocol=self.protocol,
                    payload=dict(tc),
                ),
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
            raise self._proto(
                "Chat Completions tool_call missing non-empty id or function.name",
                provider_id,
                request_id,
            )
        arguments = fn.get("arguments", "")
        if not isinstance(arguments, str):
            raise self._proto(
                "Chat Completions tool_call function.arguments must be a string",
                provider_id,
                request_id,
            )
        has_extra = any(k not in _STD_TC_KEYS for k in tc) or any(
            k not in _STD_FN_KEYS for k in fn
        )
        return LLMToolCall(
            call_id=call_id,
            name=fn_name,
            arguments=arguments,
            native=(
                LLMNativeData(
                    provider_id=native_pid, protocol=self.protocol, payload=dict(tc)
                )
                if has_extra
                else None
            ),
        )

    def _encode_messages(
        self, request: LLMRequest, *, provider_id: str | None
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        inst = request.instructions
        if isinstance(inst, str):
            messages.append({"role": "system", "content": inst})
        elif inst:
            content: str | list[dict[str, Any]] = (
                inst[0].text
                if len(inst) == 1
                else [{"type": "text", "text": p.text} for p in inst]
            )
            messages.append({"role": "system", "content": content})

        pending: dict[str, Any] | None = None
        has_msg = False

        def flush() -> None:
            nonlocal pending, has_msg
            if pending is not None:
                messages.append(pending)
                pending = None
                has_msg = False

        for item in request.input:
            if isinstance(item, LLMMessage) and item.role != "assistant":
                flush()
                msg_content: str | list[dict[str, Any]] = (
                    item.content[0].text
                    if len(item.content) == 1
                    and isinstance(item.content[0], TextContent)
                    else [self._encode_part(p, provider_id) for p in item.content]
                )
                messages.append({"role": item.role, "content": msg_content})
            elif isinstance(item, LLMReasoning):
                field_name = "reasoning_content"
                text_val = item.text
                if item.native is not None:
                    check_native_compatibility(
                        item.native, protocol=self.protocol, provider_id=provider_id
                    )
                    # R15: preserve explicit native field mapping (`reasoning` vs `reasoning_content`).
                    if isinstance(item.native.payload, dict):
                        if (
                            "reasoning" in item.native.payload
                            and "reasoning_content" not in item.native.payload
                        ):
                            field_name = "reasoning"
                        if text_val is None and isinstance(
                            item.native.payload.get(field_name), str
                        ):
                            text_val = item.native.payload[field_name]
                if text_val is None and (
                    item.encrypted_content or item.signature or item.redacted
                ):
                    raise self._unsup(
                        "Chat Completions cannot replay encrypted, signed, or redacted "
                        "reasoning without plaintext text",
                        provider_id,
                    )
                if pending is None or has_msg or "tool_calls" in pending:
                    flush()
                    pending = {"role": "assistant", "content": None}
                if text_val is not None:
                    prev = pending.get(field_name)
                    pending[field_name] = f"{prev}{text_val}" if prev else text_val
            elif isinstance(item, LLMMessage):
                if pending is None or has_msg or "tool_calls" in pending:
                    flush()
                    pending = {"role": "assistant", "content": None}
                texts: list[str] = []
                for part in item.content:
                    if isinstance(part, TextContent):
                        texts.append(part.text)
                    elif (
                        isinstance(part, AudioContent)
                        and part.native is not None
                        and isinstance(part.native.payload, dict)
                        and isinstance(part.native.payload.get("id"), str)
                    ):
                        check_native_compatibility(
                            part.native, protocol=self.protocol, provider_id=provider_id
                        )
                        pending["audio"] = {"id": part.native.payload["id"]}
                    else:
                        raise self._unsup(
                            f"Chat Completions assistant message does not support {type(part).__name__}",
                            provider_id,
                        )
                if texts:
                    pending["content"] = "".join(texts)
                has_msg = True
            elif isinstance(item, LLMToolCall):
                if pending is None:
                    pending = {"role": "assistant", "content": None}
                tc_payload: dict[str, Any] = {}
                fn_obj: dict[str, Any] = {}
                if item.native is not None:
                    check_native_compatibility(
                        item.native, protocol=self.protocol, provider_id=provider_id
                    )
                    if isinstance(item.native.payload, dict):
                        tc_payload = dict(item.native.payload)
                        if isinstance(tc_payload.get("function"), dict):
                            fn_obj = dict(tc_payload["function"])
                fn_obj.update({"name": item.name, "arguments": item.arguments})
                tc_payload.update(
                    {"id": item.call_id, "type": "function", "function": fn_obj}
                )
                pending.setdefault("tool_calls", []).append(tc_payload)
            elif isinstance(item, LLMToolResult):
                flush()
                messages.append(self._encode_tool_result(item, provider_id))
            else:  # LLMProviderItem
                check_native_compatibility(
                    item.native, protocol=self.protocol, provider_id=provider_id
                )
                if item.provider_type.startswith("tool_call.") and isinstance(
                    item.native.payload, dict
                ):
                    if pending is None:
                        pending = {"role": "assistant", "content": None}
                    pending.setdefault("tool_calls", []).append(
                        dict(item.native.payload)
                    )
                elif (
                    isinstance(item.native.payload, dict)
                    and "role" in item.native.payload
                ):
                    flush()
                    messages.append(dict(item.native.payload))
                else:
                    raise self._unsup(
                        "Chat Completions LLMProviderItem must be a message dict with "
                        "'role' or a 'tool_call.*' item",
                        provider_id,
                    )

        flush()
        return messages

    def _encode_part(self, part: LLMContent, provider_id: str | None) -> dict[str, Any]:
        if isinstance(part, TextContent):
            return {"type": "text", "text": part.text}
        if isinstance(part, VideoContent):
            raise self._unsup(
                "Chat Completions does not support VideoContent", provider_id
            )
        src = part.source
        if isinstance(src, AssetSource):
            raise self._unsup(
                "Unresolved AssetSource is not supported; resolve before calling provider",
                provider_id,
            )
        if isinstance(part, ImageContent):
            if isinstance(src, URLSource):
                img: dict[str, Any] = {"url": src.url}
            elif isinstance(src, DataSource):
                img = {"url": f"data:{src.mime_type};base64,{src.data}"}
            else:
                raise self._unsup(
                    "Chat Completions image_url does not support ProviderSource",
                    provider_id,
                )
            if part.detail is not None:
                img["detail"] = part.detail
            return {"type": "image_url", "image_url": img}
        if isinstance(part, AudioContent):
            if not isinstance(src, DataSource):
                raise self._unsup(
                    "Chat Completions input_audio only supports DataSource", provider_id
                )
            fmt = _AUDIO_MIME_TO_FORMAT.get(src.mime_type.lower())
            if fmt is None:
                raise self._unsup(
                    f"Unsupported audio mime_type for Chat Completions: {src.mime_type!r}",
                    provider_id,
                )
            return {
                "type": "input_audio",
                "input_audio": {"data": src.data, "format": fmt},
            }
        # FileContent
        if isinstance(src, DataSource):
            file_obj: dict[str, Any] = {
                "file_data": f"data:{src.mime_type};base64,{src.data}"
            }
            if part.filename is not None:
                file_obj["filename"] = part.filename
            return {"type": "file", "file": file_obj}
        if isinstance(src, ProviderSource):
            check_provider_source(src, protocol=self.protocol, provider_id=provider_id)
            return {"type": "file", "file": {"file_id": src.file_id}}
        raise self._unsup(
            "Chat Completions file content does not support URLSource", provider_id
        )

    def _encode_tool_result(
        self, item: LLMToolResult, provider_id: str | None
    ) -> dict[str, Any]:
        if item.content:
            texts: list[str] = []
            for part in item.content:
                if not isinstance(part, TextContent):
                    raise self._unsup(
                        "Chat Completions tool messages only support text content",
                        provider_id,
                    )
                texts.append(part.text)
            content = "".join(texts)
        else:
            content = ""
        return {"role": "tool", "tool_call_id": item.call_id, "content": content}

    def _encode_output_options(
        self,
        body: dict[str, Any],
        request: LLMRequest,
        *,
        provider_id: str | None,
        skip_response_format: bool = False,
    ) -> None:
        opts = request.output_options
        if "image" in opts.modalities or opts.image is not None:
            raise self._unsup(
                "Chat Completions does not support image output modality", provider_id
            )
        if opts.modalities != ("text",):
            body["modalities"] = list(opts.modalities)
        if opts.audio is not None:
            body["audio"] = dict(opts.audio)

        if skip_response_format:
            return
        fmt = opts.text_format
        if isinstance(fmt, LLMJsonFormat):
            body["response_format"] = {"type": "json_object"}
        elif isinstance(fmt, LLMJsonSchemaFormat):
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": encode_json_schema_format(
                    fmt, protocol=self.protocol, provider_id=provider_id
                ),
            }

    @staticmethod
    def _parse_usage(raw: Any) -> LLMUsage | None:
        return parse_llm_usage(
            raw,
            input_key="prompt_tokens",
            output_key="completion_tokens",
            input_details_key="prompt_tokens_details",
            output_details_key="completion_tokens_details",
        )
