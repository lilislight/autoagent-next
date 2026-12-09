"""OpenAI-compatible Chat Completions protocol adapter."""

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

_FINISH_REASON_MAP: dict[str, LLMFinishReason] = {
    "stop": "stop",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
    "length": "length",
    "content_filter": "content_filter",
}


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
                        "parameters": tool.parameters,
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

        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderProtocolError(
                "Chat Completions choice entry must be an object",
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

        native_pid = provider_id or self.protocol
        output: list[LLMOutputItem] = []

        for field_name in ("reasoning_content", "reasoning"):
            raw_reasoning = message.get(field_name)
            if isinstance(raw_reasoning, str) and raw_reasoning:
                output.append(
                    LLMReasoning(
                        text=raw_reasoning,
                        native=LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload={field_name: raw_reasoning},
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
                not message.get("tool_calls")
                and not message.get("refusal")
                and not message.get("audio")
            )
        ):
            content_parts.append(TextContent(text=raw_content, annotations=annotations))

        raw_audio = message.get("audio")
        if isinstance(raw_audio, dict) and isinstance(raw_audio.get("data"), str):
            content_parts.append(
                AudioContent(
                    source=DataSource(data=raw_audio["data"], mime_type="audio/wav"),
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
            output.append(LLMMessage(role="assistant", content=tuple(content_parts)))

        raw_tool_calls = message.get("tool_calls")
        if isinstance(raw_tool_calls, list):
            for tc in raw_tool_calls:
                if not isinstance(tc, dict):
                    raise ProviderProtocolError(
                        "Chat Completions tool_call entry must be an object",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                fn = tc.get("function")
                if (
                    not isinstance(fn, dict)
                    or not isinstance(tc.get("id"), str)
                    or not isinstance(fn.get("name"), str)
                ):
                    raise ProviderProtocolError(
                        "Chat Completions tool_call missing id or function.name",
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
                output.append(
                    LLMToolCall(
                        call_id=tc["id"],
                        name=fn["name"],
                        arguments=arguments,
                    )
                )

        raw_refusal = message.get("refusal")
        refusal = raw_refusal if isinstance(raw_refusal, str) and raw_refusal else None

        raw_finish = choice.get("finish_reason")
        finish_reason: LLMFinishReason = (
            _FINISH_REASON_MAP.get(raw_finish, "other")
            if isinstance(raw_finish, str)
            else "other"
        )

        usage = self._parse_usage(payload.get("usage"))
        metadata: dict[str, Any] = {}
        for key in ("system_fingerprint", "service_tier"):
            if payload.get(key) is not None:
                metadata[key] = payload[key]
        if request_id is not None:
            metadata["request_id"] = request_id

        return LLMResponse(
            model=(
                payload["model"]
                if isinstance(payload.get("model"), str) and payload["model"]
                else request.model
            ),
            output=tuple(output),
            finish_reason=finish_reason,
            refusal=refusal,
            usage=usage,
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
        native_pid = provider_id or self.protocol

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
        refusal_parts: list[str] = []
        audio_id: str | None = None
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
            if not isinstance(choices, list) or not choices:
                continue

            choice = choices[0]
            if not isinstance(choice, dict):
                raise ProviderProtocolError(
                    "Chat Completions SSE choice must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )

            if isinstance(choice.get("finish_reason"), str):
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

            refusal_delta = delta.get("refusal")
            if isinstance(refusal_delta, str) and refusal_delta:
                refusal_parts.append(refusal_delta)

            audio_delta = delta.get("audio")
            if isinstance(audio_delta, dict):
                if isinstance(audio_delta.get("id"), str):
                    audio_id = audio_delta["id"]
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
            if isinstance(raw_tc_deltas, list):
                for tc_delta in raw_tc_deltas:
                    if not isinstance(tc_delta, dict):
                        continue
                    idx = int(tc_delta.get("index", 0))
                    acc = tool_calls.setdefault(
                        idx,
                        {"call_id": "", "name": "", "arguments": []},
                    )
                    if isinstance(tc_delta.get("id"), str) and tc_delta["id"]:
                        acc["call_id"] = tc_delta["id"]
                    fn_delta = tc_delta.get("function")
                    if isinstance(fn_delta, dict):
                        if isinstance(fn_delta.get("name"), str) and fn_delta["name"]:
                            acc["name"] += fn_delta["name"]
                        arg_delta = fn_delta.get("arguments")
                        if isinstance(arg_delta, str) and arg_delta:
                            acc["arguments"].append(arg_delta)
                            yield LLMStreamDelta(
                                item_key=f"tool_call_{idx}",
                                kind="tool_arguments",
                                delta=arg_delta,
                            )

        if not done_seen or finish_reason_raw is None:
            raise ProviderProtocolError(
                "Chat Completions stream ended without terminal finish_reason and [DONE]",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        output: list[LLMOutputItem] = []

        if reasoning_parts:
            reasoning_text = "".join(reasoning_parts)
            field_name = reasoning_field or "reasoning_content"
            rsn_item = LLMReasoning(
                text=reasoning_text,
                native=LLMNativeData(
                    provider_id=native_pid,
                    protocol=self.protocol,
                    payload={field_name: reasoning_text},
                ),
            )
            output.append(rsn_item)
            yield LLMStreamItem(item_key="reasoning_0", item=rsn_item)

        content_parts: list[LLMContent] = []
        if text_parts:
            content_parts.append(TextContent(text="".join(text_parts)))
        if audio_data_parts:
            audio_payload: dict[str, Any] = {"data": "".join(audio_data_parts)}
            if audio_id is not None:
                audio_payload["id"] = audio_id
            transcript = (
                "".join(audio_transcript_parts) if audio_transcript_parts else None
            )
            if transcript is not None:
                audio_payload["transcript"] = transcript
            content_parts.append(
                AudioContent(
                    source=DataSource(
                        data=audio_payload["data"],
                        mime_type="audio/wav",
                    ),
                    transcript=transcript,
                    native=LLMNativeData(
                        provider_id=native_pid,
                        protocol=self.protocol,
                        payload=audio_payload,
                    ),
                )
            )

        if content_parts:
            msg_item = LLMMessage(role="assistant", content=tuple(content_parts))
            output.append(msg_item)
            yield LLMStreamItem(item_key="message_0", item=msg_item)

        for idx in sorted(tool_calls):
            acc = tool_calls[idx]
            tc_item = LLMToolCall(
                call_id=acc["call_id"],
                name=acc["name"],
                arguments="".join(acc["arguments"]),
            )
            output.append(tc_item)
            yield LLMStreamItem(item_key=f"tool_call_{idx}", item=tc_item)

        finish_reason: LLMFinishReason = _FINISH_REASON_MAP.get(
            finish_reason_raw, "other"
        )
        refusal = "".join(refusal_parts) if refusal_parts else None

        response = LLMResponse(
            model=model,
            output=tuple(output),
            finish_reason=finish_reason,
            refusal=refusal,
            usage=usage,
            provider_response_id=response_id,
            provider_metadata=metadata,
        )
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

        def flush_assistant() -> None:
            nonlocal pending_assistant
            if pending_assistant is not None:
                messages.append(pending_assistant)
                pending_assistant = None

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
                if pending_assistant is None or "tool_calls" in pending_assistant:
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
                if pending_assistant is None or "tool_calls" in pending_assistant:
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
                        and part.native.protocol == self.protocol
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
                    joined = "".join(text_chunks)
                    existing = pending_assistant.get("content")
                    pending_assistant["content"] = (
                        f"{existing}{joined}" if isinstance(existing, str) else joined
                    )
                if audio_ref is not None:
                    pending_assistant["audio"] = audio_ref
            elif isinstance(item, LLMToolCall):
                if pending_assistant is None:
                    pending_assistant = {"role": "assistant", "content": None}
                tc_list = pending_assistant.setdefault("tool_calls", [])
                tc_list.append(
                    {
                        "id": item.call_id,
                        "type": "function",
                        "function": {
                            "name": item.name,
                            "arguments": item.arguments,
                        },
                    }
                )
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
                        "Chat Completions LLMProviderItem payload must be a message dict with 'role'",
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
                "schema": fmt.json_schema,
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
