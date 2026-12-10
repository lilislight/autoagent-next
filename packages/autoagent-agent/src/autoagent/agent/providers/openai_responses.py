"""OpenAI Responses protocol adapter."""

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
    LLMStreamDeltaKind,
    LLMStreamItem,
    LLMToolCall,
    LLMToolResult,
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

_STD_FC_KEYS = frozenset({"id", "type", "call_id", "name", "arguments", "status"})
_STD_REASONING_KEYS = frozenset({"id", "type", "summary", "content", "status"})

_DELTA_EVENT_MAP: dict[str, tuple[LLMStreamDeltaKind, str | None]] = {
    "response.output_text.delta": ("text", "content_index"),
    "response.function_call_arguments.delta": ("tool_arguments", None),
    "response.reasoning_summary_text.delta": ("reasoning_summary", "summary_index"),
    "response.reasoning_text.delta": ("reasoning", "content_index"),
}


class OpenAIResponsesAdapter:
    """Stateless adapter for the OpenAI Responses API."""

    protocol: str = "openai.responses"

    def __init__(
        self,
        *,
        path: str = "/responses",
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> None:
        self._path = path
        self._headers = dict(headers) if headers is not None else {}
        self._query = dict(query) if query is not None else {}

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
            "input": self._encode_input(request, provider_id),
        }
        if isinstance(request.instructions, str):
            body["instructions"] = request.instructions
        elif request.instructions:
            body["instructions"] = "".join(p.text for p in request.instructions)
        if request.tools and "tools" not in overrides:
            body["tools"] = [
                {
                    "type": "function",
                    **encode_tool_function(
                        t, protocol=self.protocol, provider_id=provider_id
                    ),
                }
                for t in request.tools
            ]
        if request.tool_choice is not None:
            body["tool_choice"] = (
                {"type": "function", "name": request.tool_choice.name}
                if isinstance(request.tool_choice, LLMNamedToolChoice)
                else request.tool_choice
            )
        for attr in (
            "parallel_tool_calls",
            "max_output_tokens",
            "temperature",
            "top_p",
        ):
            val = getattr(request, attr)
            if val is not None:
                body[attr] = val
        if request.stop_sequences:
            raise self._unsup(
                "OpenAI Responses API does not support stop_sequences", provider_id
            )

        effort = extract_reasoning_effort(
            request.reasoning, protocol=self.protocol, provider_id=provider_id
        )
        if effort is not None:
            body["reasoning"] = {"effort": effort}

        self._encode_output_options(
            body, request, provider_id, skip_text="text" in overrides
        )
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
        status = payload.get("status")
        if not isinstance(status, str):
            raise self._proto(
                f"OpenAI Responses payload has missing or non-string status: {status!r}",
                provider_id,
                request_id,
            )
        if status == "failed":
            raise parse_openai_error(
                None,
                {"error": payload.get("error")},
                protocol=self.protocol,
                provider_id=provider_id,
                response_headers=response_headers,
            )
        if status in {"queued", "in_progress"}:
            raise self._unsup(
                f"OpenAI Responses returned non-terminal status {status!r}",
                provider_id,
                request_id,
            )
        if status not in {"completed", "incomplete"}:
            raise self._proto(
                f"OpenAI Responses payload has non-terminal or unsupported status: {status!r}",
                provider_id,
                request_id,
            )

        raw_output = payload.get("output")
        if not isinstance(raw_output, list):
            raise self._proto(
                "Responses payload missing 'output' list", provider_id, request_id
            )

        output_items: list[LLMOutputItem] = []
        refusal_parts: list[str] = []
        for raw_item in raw_output:
            if not isinstance(raw_item, dict):
                raise self._proto(
                    "Responses output item must be an object", provider_id, request_id
                )
            decoded, item_refusals = self._decode_item(
                raw_item, provider_id, request_id
            )
            if decoded is not None:
                output_items.append(decoded)
            refusal_parts.extend(item_refusals)

        metadata: dict[str, Any] = {"status": status}
        if isinstance(payload.get("incomplete_details"), dict):
            metadata["incomplete_details"] = dict(payload["incomplete_details"])
        if request_id is not None:
            metadata["request_id"] = request_id

        overrides = collect_provider_options(
            request.provider_options, protocol=self.protocol, provider_id=provider_id
        )
        return LLMResponse(
            model=resolve_response_model(
                payload.get("model"),
                request_model=request.model,
                overrides=overrides,
            ),
            output=tuple(output_items),
            finish_reason=self._finish_reason(
                status, payload.get("incomplete_details"), output_items
            ),
            refusal="".join(refusal_parts) if refusal_parts else None,
            usage=parse_llm_usage(
                payload.get("usage"),
                input_key="input_tokens",
                output_key="output_tokens",
                input_details_key="input_tokens_details",
                output_details_key="output_tokens_details",
            ),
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
        refusal_parts: list[str] = []

        async for event in events:
            raw_data = event.data.strip()
            if raw_data == "[DONE]":
                break
            payload = parse_sse_json(
                raw_data,
                protocol=self.protocol,
                provider_id=provider_id,
                request_id=request_id,
            )
            event_type = payload.get("type") or event.event
            if event_type == "error":
                raise parse_openai_error(
                    None,
                    payload,
                    protocol=self.protocol,
                    provider_id=provider_id,
                    response_headers=response_headers,
                )
            if event_type == "response.failed":
                resp_obj = payload.get("response")
                err_payload = (
                    {"error": resp_obj.get("error")}
                    if isinstance(resp_obj, dict) and resp_obj.get("error") is not None
                    else payload
                )
                raise parse_openai_error(
                    None,
                    err_payload,
                    protocol=self.protocol,
                    provider_id=provider_id,
                    response_headers=response_headers,
                )
            if event_type == "response.cancelled":
                raise self._proto(
                    "OpenAI Responses stream was cancelled", provider_id, request_id
                )

            if event_type == "response.refusal.delta":
                if isinstance(payload.get("delta"), str) and payload["delta"]:
                    refusal_parts.append(payload["delta"])
            elif event_type in _DELTA_EVENT_MAP:
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    kind, idx_key = _DELTA_EVENT_MAP[event_type]
                    raw_idx = payload.get(idx_key) if idx_key else None
                    yield LLMStreamDelta(
                        item_key=self._event_item_key(payload),
                        kind=kind,
                        delta=delta,
                        content_index=(
                            raw_idx
                            if isinstance(raw_idx, int)
                            and not isinstance(raw_idx, bool)
                            else None
                        ),
                    )
            elif event_type == "response.output_item.done":
                raw_item = payload.get("item")
                if isinstance(raw_item, dict):
                    decoded, item_refusals = self._decode_item(
                        raw_item, provider_id, request_id
                    )
                    if item_refusals and not refusal_parts:
                        refusal_parts.extend(item_refusals)
                    if decoded is not None:
                        item_key = (
                            raw_item["id"]
                            if isinstance(raw_item.get("id"), str)
                            else f"item_{payload.get('output_index', 0)}"
                        )
                        yield LLMStreamItem(item_key=item_key, item=decoded)
            elif event_type in {"response.completed", "response.incomplete"}:
                final_payload = payload.get("response")
                if not isinstance(final_payload, dict):
                    raise self._proto(
                        f"Responses {event_type!r} event missing 'response' object",
                        provider_id,
                        request_id,
                    )
                expected = (
                    "completed" if event_type == "response.completed" else "incomplete"
                )
                if final_payload.get("status") != expected:
                    raise self._proto(
                        f"Responses {event_type!r} event carried inconsistent status "
                        f"{final_payload.get('status')!r}",
                        provider_id,
                        request_id,
                    )
                response = self.parse_response(
                    final_payload,
                    request=request,
                    provider_id=provider_id,
                    response_headers=response_headers,
                )
                if response.refusal is None and refusal_parts:
                    response = response.model_copy(
                        update={"refusal": "".join(refusal_parts)}
                    )
                yield LLMStreamCompleted(response=response)
                return

        raise self._proto(
            "OpenAI Responses stream ended without terminal response event",
            provider_id,
            request_id,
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

    def _encode_input(
        self, request: LLMRequest, provider_id: str | None
    ) -> list[dict[str, Any]]:
        encoded: list[dict[str, Any]] = []
        for item in request.input:
            if isinstance(item, LLMMessage):
                parts = [
                    self._encode_msg_part(part, item.role, provider_id)
                    for part in item.content
                ]
                msg: dict[str, Any] = {
                    "type": "message",
                    "role": item.role,
                    "content": parts,
                }
                if item.id is not None:
                    msg["id"] = item.id
                encoded.append(msg)
            elif isinstance(item, LLMToolCall):
                tc: dict[str, Any] = {}
                if item.native is not None:
                    check_native_compatibility(
                        item.native, protocol=self.protocol, provider_id=provider_id
                    )
                    if isinstance(item.native.payload, dict):
                        tc = dict(item.native.payload)
                tc.update(
                    {
                        "type": "function_call",
                        "call_id": item.call_id,
                        "name": item.name,
                        "arguments": item.arguments,
                    }
                )
                if item.id is not None:
                    tc["id"] = item.id
                encoded.append(tc)
            elif isinstance(item, LLMToolResult):
                encoded.append(self._encode_tool_result(item, provider_id))
            elif isinstance(item, LLMReasoning):
                encoded.append(self._encode_reasoning(item, provider_id))
            elif isinstance(item, LLMProviderItem):
                check_native_compatibility(
                    item.native, protocol=self.protocol, provider_id=provider_id
                )
                if not isinstance(item.native.payload, dict):
                    raise self._unsup(
                        "Responses LLMProviderItem native payload must be a JSON object",
                        provider_id,
                    )
                encoded.append(dict(item.native.payload))
        return encoded

    def _encode_msg_part(
        self, part: LLMContent, role: str, provider_id: str | None
    ) -> dict[str, Any]:
        if role == "assistant":
            if isinstance(part, TextContent):
                obj: dict[str, Any] = {"type": "output_text", "text": part.text}
                if part.annotations:
                    obj["annotations"] = list(part.annotations)
                return obj
            raise self._unsup(
                f"Responses assistant message does not support {type(part).__name__}",
                provider_id,
            )
        return self._encode_input_part(part, provider_id)

    def _encode_input_part(
        self, part: LLMContent, provider_id: str | None
    ) -> dict[str, Any]:
        if isinstance(part, TextContent):
            return {"type": "input_text", "text": part.text}
        if isinstance(part, (AudioContent, VideoContent)):
            raise self._unsup(
                f"OpenAI Responses API does not support {type(part).__name__} input",
                provider_id,
            )
        src = part.source
        if isinstance(src, AssetSource):
            raise self._unsup(
                "Unresolved AssetSource is not supported; resolve before calling provider",
                provider_id,
            )
        if isinstance(part, ImageContent):
            img: dict[str, Any] = {"type": "input_image"}
            if isinstance(src, URLSource):
                img["image_url"] = src.url
            elif isinstance(src, DataSource):
                img["image_url"] = f"data:{src.mime_type};base64,{src.data}"
            else:  # ProviderSource
                check_provider_source(
                    src, protocol=self.protocol, provider_id=provider_id
                )
                img["file_id"] = src.file_id
            if part.detail is not None:
                img["detail"] = part.detail
            return img

        # FileContent
        fp: dict[str, Any] = {"type": "input_file"}
        if isinstance(src, URLSource):
            fp["file_url"] = src.url
        elif isinstance(src, DataSource):
            fp["file_data"] = f"data:{src.mime_type};base64,{src.data}"
            if part.filename is not None:
                fp["filename"] = part.filename
        else:  # ProviderSource
            check_provider_source(src, protocol=self.protocol, provider_id=provider_id)
            fp["file_id"] = src.file_id
        return fp

    def _encode_tool_result(
        self, item: LLMToolResult, provider_id: str | None
    ) -> dict[str, Any]:
        output: str | list[dict[str, Any]]
        if item.content:
            output = (
                item.content[0].text
                if len(item.content) == 1 and isinstance(item.content[0], TextContent)
                else [self._encode_input_part(p, provider_id) for p in item.content]
            )
        else:
            output = ""
        return {
            "type": "function_call_output",
            "call_id": item.call_id,
            "output": output,
        }

    def _encode_reasoning(
        self, item: LLMReasoning, provider_id: str | None
    ) -> dict[str, Any]:
        if item.native is not None:
            check_native_compatibility(
                item.native, protocol=self.protocol, provider_id=provider_id
            )
            if isinstance(item.native.payload, dict):
                return dict(item.native.payload)
        if item.encrypted_content is not None and provider_id is None:
            raise self._unsup(
                "Replaying encrypted_content requires an explicit provider_id on "
                "the provider connection",
                None,
            )
        if item.signature is not None:
            raise self._unsup(
                "OpenAI Responses reasoning does not support cross-provider signature replay",
                provider_id,
            )
        summary = [{"type": "summary_text", "text": t} for t in item.summary]
        obj: dict[str, Any] = {"type": "reasoning"}
        if summary:
            obj["summary"] = summary
            if item.text is not None:
                obj["content"] = [{"type": "reasoning_text", "text": item.text}]
        elif item.text is not None:
            obj["summary"] = [{"type": "summary_text", "text": item.text}]
        else:
            obj["summary"] = []
        if item.id is not None:
            obj["id"] = item.id
        if item.encrypted_content is not None:
            obj["encrypted_content"] = item.encrypted_content
        return obj

    def _encode_output_options(
        self,
        body: dict[str, Any],
        request: LLMRequest,
        provider_id: str | None,
        *,
        skip_text: bool = False,
    ) -> None:
        opts = request.output_options
        if (
            opts.modalities != ("text",)
            or opts.audio is not None
            or opts.image is not None
        ):
            raise self._unsup(
                "OpenAI Responses adapter only supports text output_options directly",
                provider_id,
            )
        if skip_text:
            return
        fmt = opts.text_format
        if isinstance(fmt, LLMJsonFormat):
            body["text"] = {"format": {"type": "json_object"}}
        elif isinstance(fmt, LLMJsonSchemaFormat):
            body["text"] = {
                "format": {
                    "type": "json_schema",
                    **encode_json_schema_format(
                        fmt, protocol=self.protocol, provider_id=provider_id
                    ),
                }
            }

    def _decode_item(
        self,
        raw: dict[str, Any],
        provider_id: str | None,
        request_id: str | None,
    ) -> tuple[LLMOutputItem | None, list[str]]:
        native_pid = provider_id if provider_id is not None else ""
        item_type = raw.get("type")
        item_id = raw["id"] if isinstance(raw.get("id"), str) else None

        if item_type == "message":
            raw_content = raw.get("content", [])
            if not isinstance(raw_content, list):
                raise self._proto(
                    "Responses message item 'content' must be a list",
                    provider_id,
                    request_id,
                )
            parts: list[LLMContent] = []
            refusals: list[str] = []
            has_unknown = False
            for part in raw_content:
                if not isinstance(part, dict):
                    raise self._proto(
                        "Responses message content entry must be an object",
                        provider_id,
                        request_id,
                    )
                part_type = part.get("type")
                if part_type == "output_text":
                    text = part.get("text", "")
                    raw_ann = part.get("annotations")
                    annotations = (
                        tuple(a for a in raw_ann if isinstance(a, dict))
                        if isinstance(raw_ann, list)
                        else ()
                    )
                    if isinstance(text, str):
                        parts.append(TextContent(text=text, annotations=annotations))
                elif part_type == "refusal":
                    if isinstance(part.get("refusal"), str) and part["refusal"]:
                        refusals.append(part["refusal"])
                else:
                    has_unknown = True

            if has_unknown:
                return (
                    LLMProviderItem(
                        provider_type="message",
                        id=item_id,
                        native=LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload=dict(raw),
                        ),
                    ),
                    refusals,
                )
            if not parts:
                return None, refusals
            return (
                LLMMessage(role="assistant", content=tuple(parts), id=item_id),
                refusals,
            )

        if item_type == "function_call":
            call_id, name, args = (
                raw.get("call_id"),
                raw.get("name"),
                raw.get("arguments", ""),
            )
            if (
                not isinstance(call_id, str)
                or not call_id
                or not isinstance(name, str)
                or not name
                or not isinstance(args, str)
            ):
                raise self._proto(
                    "Responses function_call missing valid call_id, name, or arguments",
                    provider_id,
                    request_id,
                )
            has_extra = any(k not in _STD_FC_KEYS for k in raw)
            return (
                LLMToolCall(
                    call_id=call_id,
                    name=name,
                    arguments=args,
                    id=item_id,
                    native=(
                        LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload=dict(raw),
                        )
                        if has_extra
                        else None
                    ),
                ),
                [],
            )

        if item_type == "reasoning":
            raw_summary = raw.get("summary", [])
            summary = (
                tuple(
                    e["text"]
                    for e in raw_summary
                    if isinstance(e, dict) and isinstance(e.get("text"), str)
                )
                if isinstance(raw_summary, list)
                else ()
            )
            raw_content = raw.get("content")
            chunks = (
                [
                    e["text"]
                    for e in raw_content
                    if isinstance(e, dict) and isinstance(e.get("text"), str)
                ]
                if isinstance(raw_content, list)
                else []
            )
            encrypted_content = (
                raw["encrypted_content"]
                if isinstance(raw.get("encrypted_content"), str)
                else None
            )
            has_non_std_summary = not isinstance(raw_summary, list) or any(
                not isinstance(e, dict)
                or e.get("type") != "summary_text"
                or not isinstance(e.get("text"), str)
                or any(k not in {"type", "text"} for k in e)
                for e in raw_summary
            )
            has_non_std_content = raw_content is not None and (
                not isinstance(raw_content, list)
                or any(
                    not isinstance(e, dict)
                    or e.get("type") != "reasoning_text"
                    or not isinstance(e.get("text"), str)
                    or any(k not in {"type", "text"} for k in e)
                    for e in raw_content
                )
            )
            needs_native = (
                provider_id is not None
                or encrypted_content is not None
                or any(k not in _STD_REASONING_KEYS for k in raw)
                or has_non_std_summary
                or has_non_std_content
            )
            return (
                LLMReasoning(
                    text="".join(chunks) if chunks else None,
                    summary=summary,
                    encrypted_content=encrypted_content,
                    id=item_id,
                    native=(
                        LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload=dict(raw),
                        )
                        if needs_native
                        else None
                    ),
                ),
                [],
            )

        if not isinstance(item_type, str) or not item_type:
            raise self._proto(
                "Responses output item missing string 'type'", provider_id, request_id
            )
        return (
            LLMProviderItem(
                provider_type=item_type,
                id=item_id,
                native=LLMNativeData(
                    provider_id=native_pid,
                    protocol=self.protocol,
                    payload=dict(raw),
                ),
            ),
            [],
        )

    @staticmethod
    def _finish_reason(
        status: str, incomplete_details: Any, output: list[LLMOutputItem]
    ) -> LLMFinishReason:
        if status == "incomplete":
            reason = (
                incomplete_details.get("reason")
                if isinstance(incomplete_details, dict)
                else None
            )
            if reason == "max_output_tokens":
                return "length"
            if reason == "content_filter":
                return "content_filter"
            return "other"
        return (
            "tool_calls"
            if any(isinstance(item, LLMToolCall) for item in output)
            else "stop"
        )

    @staticmethod
    def _event_item_key(payload: dict[str, Any]) -> str:
        item_id = payload.get("item_id")
        return (
            item_id
            if isinstance(item_id, str) and item_id
            else f"item_{payload.get('output_index', 0)}"
        )
