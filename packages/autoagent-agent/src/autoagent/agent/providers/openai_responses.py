"""OpenAI Responses protocol adapter."""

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

_STANDARD_FUNCTION_CALL_KEYS = frozenset(
    {"id", "type", "call_id", "name", "arguments", "status"}
)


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

    def build_request(
        self,
        request: LLMRequest,
        *,
        stream: bool,
        provider_id: str | None = None,
    ) -> HTTPRequestSpec:
        body: dict[str, Any] = {
            "model": request.model,
            "input": self._encode_input(request, provider_id=provider_id),
        }

        if request.instructions is not None:
            if isinstance(request.instructions, str):
                body["instructions"] = request.instructions
            else:
                body["instructions"] = "".join(p.text for p in request.instructions)

        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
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
                }
                for tool in request.tools
            ]

        if request.tool_choice is not None:
            if isinstance(request.tool_choice, LLMNamedToolChoice):
                body["tool_choice"] = {
                    "type": "function",
                    "name": request.tool_choice.name,
                }
            else:
                body["tool_choice"] = request.tool_choice

        if request.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = request.parallel_tool_calls
        if request.max_output_tokens is not None:
            body["max_output_tokens"] = request.max_output_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stop_sequences:
            raise ProviderUnsupportedError(
                "OpenAI Responses API does not support stop_sequences",
                provider_id=provider_id,
                protocol=self.protocol,
            )

        if request.reasoning is not None:
            if request.reasoning.budget_tokens is not None:
                raise ProviderUnsupportedError(
                    "OpenAI Responses API does not support reasoning.budget_tokens",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.enabled is False:
                raise ProviderUnsupportedError(
                    "OpenAI Responses API does not support reasoning.enabled=False; "
                    "configure effort or provider_options explicitly",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.enabled is True and request.reasoning.effort is None:
                raise ProviderUnsupportedError(
                    "OpenAI Responses API cannot express reasoning.enabled=True "
                    "without reasoning.effort",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            if request.reasoning.effort is not None:
                body["reasoning"] = {"effort": request.reasoning.effort}

        self._encode_output_options(body, request, provider_id=provider_id)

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
        status = payload.get("status")
        if status == "failed":
            raise parse_openai_error(
                None,
                {"error": payload.get("error")},
                protocol=self.protocol,
                provider_id=provider_id,
                response_headers=response_headers,
            )
        if status in {"queued", "in_progress"}:
            raise ProviderUnsupportedError(
                f"OpenAI Responses returned non-terminal status {status!r}, which "
                "is not supported by synchronous invoke/stream",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        if status == "cancelled":
            raise ProviderProtocolError(
                "OpenAI Responses returned status 'cancelled'",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        if status not in {"completed", "incomplete"}:
            raise ProviderProtocolError(
                f"OpenAI Responses payload has missing or unsupported status: {status!r}",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        raw_output = payload.get("output")
        if raw_output is None:
            raise ProviderProtocolError(
                "Responses payload missing 'output' list",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )
        if not isinstance(raw_output, list):
            raise ProviderProtocolError(
                "Responses payload 'output' must be a list",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        output_items: list[LLMOutputItem] = []
        refusal_parts: list[str] = []
        for raw_item in raw_output:
            if not isinstance(raw_item, dict):
                raise ProviderProtocolError(
                    "Responses output item must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            decoded_items, item_refusals = self._decode_output_item(
                raw_item,
                provider_id=provider_id,
                request_id=request_id,
            )
            output_items.extend(decoded_items)
            refusal_parts.extend(item_refusals)

        finish_reason = self._resolve_finish_reason(
            status=status,
            incomplete_details=payload.get("incomplete_details"),
            output=output_items,
        )
        usage = self._parse_usage(payload.get("usage"))
        refusal = "".join(refusal_parts) if refusal_parts else None

        metadata: dict[str, Any] = {"status": status}
        if isinstance(payload.get("incomplete_details"), dict):
            metadata["incomplete_details"] = dict(payload["incomplete_details"])
        if request_id is not None:
            metadata["request_id"] = request_id

        return LLMResponse(
            model=(
                payload["model"]
                if isinstance(payload.get("model"), str) and payload["model"]
                else request.model
            ),
            output=tuple(output_items),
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
        refusal_parts: list[str] = []

        async for event in events:
            raw_data = event.data.strip()
            if raw_data == "[DONE]":
                break

            try:
                payload = json.loads(raw_data)
            except ValueError as exc:
                raise ProviderProtocolError(
                    "Invalid JSON in OpenAI Responses SSE event",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                ) from exc

            if not isinstance(payload, dict):
                raise ProviderProtocolError(
                    "OpenAI Responses SSE event JSON must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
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
                raise ProviderProtocolError(
                    "OpenAI Responses stream was cancelled",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )

            if event_type == "response.output_text.delta":
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    item_key = self._event_item_key(payload)
                    content_index = payload.get("content_index")
                    yield LLMStreamDelta(
                        item_key=item_key,
                        kind="text",
                        delta=delta,
                        content_index=(
                            content_index if isinstance(content_index, int) else None
                        ),
                    )
            elif event_type == "response.refusal.delta":
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    refusal_parts.append(delta)
            elif event_type == "response.function_call_arguments.delta":
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    yield LLMStreamDelta(
                        item_key=self._event_item_key(payload),
                        kind="tool_arguments",
                        delta=delta,
                    )
            elif event_type == "response.reasoning_summary_text.delta":
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    summary_index = payload.get("summary_index")
                    yield LLMStreamDelta(
                        item_key=self._event_item_key(payload),
                        kind="reasoning_summary",
                        delta=delta,
                        content_index=(
                            summary_index if isinstance(summary_index, int) else None
                        ),
                    )
            elif event_type == "response.reasoning_text.delta":
                delta = payload.get("delta")
                if isinstance(delta, str) and delta:
                    content_index = payload.get("content_index")
                    yield LLMStreamDelta(
                        item_key=self._event_item_key(payload),
                        kind="reasoning",
                        delta=delta,
                        content_index=(
                            content_index if isinstance(content_index, int) else None
                        ),
                    )
            elif event_type == "response.output_item.done":
                raw_item = payload.get("item")
                if isinstance(raw_item, dict):
                    decoded_items, item_refusals = self._decode_output_item(
                        raw_item,
                        provider_id=provider_id,
                        request_id=request_id,
                    )
                    if item_refusals and not refusal_parts:
                        refusal_parts.extend(item_refusals)
                    base_key = (
                        raw_item["id"]
                        if isinstance(raw_item.get("id"), str)
                        else f"item_{payload.get('output_index', 0)}"
                    )
                    for idx, decoded in enumerate(decoded_items):
                        item_key = base_key if idx == 0 else f"{base_key}_{idx}"
                        yield LLMStreamItem(item_key=item_key, item=decoded)
            elif event_type in {"response.completed", "response.incomplete"}:
                final_payload = payload.get("response")
                if not isinstance(final_payload, dict):
                    raise ProviderProtocolError(
                        f"Responses {event_type!r} event missing 'response' object",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
                    )
                expected_status = (
                    "completed" if event_type == "response.completed" else "incomplete"
                )
                actual_status = final_payload.get("status")
                if actual_status != expected_status:
                    raise ProviderProtocolError(
                        f"Responses {event_type!r} event carried inconsistent status "
                        f"{actual_status!r} (expected {expected_status!r})",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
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

        raise ProviderProtocolError(
            "OpenAI Responses stream ended without terminal response event",
            provider_id=provider_id,
            protocol=self.protocol,
            request_id=request_id,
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
        self,
        request: LLMRequest,
        *,
        provider_id: str | None,
    ) -> list[dict[str, Any]]:
        encoded: list[dict[str, Any]] = []
        for item in request.input:
            if isinstance(item, LLMMessage):
                parts = [
                    self._encode_message_part(
                        part,
                        role=item.role,
                        provider_id=provider_id,
                    )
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
                        item.native,
                        protocol=self.protocol,
                        provider_id=provider_id,
                    )
                    if isinstance(item.native.payload, dict):
                        tc = dict(item.native.payload)
                tc["type"] = "function_call"
                tc["call_id"] = item.call_id
                tc["name"] = item.name
                tc["arguments"] = item.arguments
                if item.id is not None:
                    tc["id"] = item.id
                encoded.append(tc)
            elif isinstance(item, LLMToolResult):
                encoded.append(self._encode_tool_result(item, provider_id=provider_id))
            elif isinstance(item, LLMReasoning):
                encoded.append(self._encode_reasoning(item, provider_id=provider_id))
            elif isinstance(item, LLMProviderItem):
                check_native_compatibility(
                    item.native,
                    protocol=self.protocol,
                    provider_id=provider_id,
                )
                if item.provider_type.startswith("message.content."):
                    raise ProviderUnsupportedError(
                        "Preserved unknown message content block cannot be replayed "
                        "as a top-level Responses input item",
                        provider_id=provider_id,
                        protocol=self.protocol,
                    )
                if not isinstance(item.native.payload, dict):
                    raise ProviderUnsupportedError(
                        "Responses LLMProviderItem native payload must be a JSON object",
                        provider_id=provider_id,
                        protocol=self.protocol,
                    )
                encoded.append(dict(item.native.payload))
        return encoded

    def _encode_message_part(
        self,
        part: LLMContent,
        *,
        role: str,
        provider_id: str | None,
    ) -> dict[str, Any]:
        if role == "assistant":
            if isinstance(part, TextContent):
                obj: dict[str, Any] = {"type": "output_text", "text": part.text}
                if part.annotations:
                    obj["annotations"] = list(part.annotations)
                return obj
            raise ProviderUnsupportedError(
                f"Responses assistant message does not support {type(part).__name__}",
                provider_id=provider_id,
                protocol=self.protocol,
            )
        return self._encode_input_part(part, provider_id=provider_id)

    def _encode_input_part(
        self,
        part: LLMContent,
        *,
        provider_id: str | None,
    ) -> dict[str, Any]:
        if isinstance(part, TextContent):
            return {"type": "input_text", "text": part.text}
        if isinstance(part, ImageContent):
            src = part.source
            if isinstance(src, AssetSource):
                raise ProviderUnsupportedError(
                    "Unresolved AssetSource is not supported; resolve before calling provider",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            img: dict[str, Any] = {"type": "input_image"}
            if isinstance(src, URLSource):
                img["image_url"] = src.url
            elif isinstance(src, DataSource):
                img["image_url"] = f"data:{src.mime_type};base64,{src.data}"
            elif isinstance(src, ProviderSource):
                check_provider_source(
                    src, protocol=self.protocol, provider_id=provider_id
                )
                img["file_id"] = src.file_id
            if part.detail is not None:
                img["detail"] = part.detail
            return img
        if isinstance(part, FileContent):
            src = part.source
            if isinstance(src, AssetSource):
                raise ProviderUnsupportedError(
                    "Unresolved AssetSource is not supported; resolve before calling provider",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            file_part: dict[str, Any] = {"type": "input_file"}
            if isinstance(src, URLSource):
                file_part["file_url"] = src.url
            elif isinstance(src, DataSource):
                file_part["file_data"] = f"data:{src.mime_type};base64,{src.data}"
                if part.filename is not None:
                    file_part["filename"] = part.filename
            elif isinstance(src, ProviderSource):
                check_provider_source(
                    src, protocol=self.protocol, provider_id=provider_id
                )
                file_part["file_id"] = src.file_id
            return file_part
        if isinstance(part, (AudioContent, VideoContent)):
            raise ProviderUnsupportedError(
                f"OpenAI Responses API does not support {type(part).__name__} input",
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
        output: str | list[dict[str, Any]]
        if item.content:
            if len(item.content) == 1 and isinstance(item.content[0], TextContent):
                output = item.content[0].text
            else:
                output = [
                    self._encode_input_part(part, provider_id=provider_id)
                    for part in item.content
                ]
        elif item.structured_content is not None:
            output = json.dumps(item.structured_content, ensure_ascii=False)
        else:
            output = ""
        return {
            "type": "function_call_output",
            "call_id": item.call_id,
            "output": output,
        }

    def _encode_reasoning(
        self,
        item: LLMReasoning,
        *,
        provider_id: str | None,
    ) -> dict[str, Any]:
        if item.native is not None:
            check_native_compatibility(
                item.native,
                protocol=self.protocol,
                provider_id=provider_id,
            )
            if isinstance(item.native.payload, dict):
                return dict(item.native.payload)

        if item.encrypted_content is not None and provider_id is None:
            raise ProviderUnsupportedError(
                "Replaying encrypted_content requires an explicit provider_id on "
                "the provider connection",
                provider_id=None,
                protocol=self.protocol,
            )

        if item.signature is not None:
            raise ProviderUnsupportedError(
                "OpenAI Responses reasoning does not support cross-provider signature replay",
                provider_id=provider_id,
                protocol=self.protocol,
            )

        summary = [{"type": "summary_text", "text": text} for text in item.summary]
        if not summary and item.text is not None:
            summary = [{"type": "summary_text", "text": item.text}]

        obj: dict[str, Any] = {"type": "reasoning", "summary": summary}
        if item.id is not None:
            obj["id"] = item.id
        if item.encrypted_content is not None:
            obj["encrypted_content"] = item.encrypted_content
        return obj

    def _encode_output_options(
        self,
        body: dict[str, Any],
        request: LLMRequest,
        *,
        provider_id: str | None,
    ) -> None:
        opts = request.output_options
        if (
            opts.modalities != ("text",)
            or opts.audio is not None
            or opts.image is not None
        ):
            raise ProviderUnsupportedError(
                "OpenAI Responses adapter only supports text output_options directly",
                provider_id=provider_id,
                protocol=self.protocol,
            )

        fmt = opts.text_format
        if isinstance(fmt, LLMTextFormat):
            return
        if isinstance(fmt, LLMJsonFormat):
            body["text"] = {"format": {"type": "json_object"}}
            return
        if isinstance(fmt, LLMJsonSchemaFormat):
            fmt_obj: dict[str, Any] = {
                "type": "json_schema",
                "name": fmt.name,
                "schema": (
                    prepare_strict_json_schema(fmt.json_schema)
                    if fmt.strict is True
                    else fmt.json_schema
                ),
                "strict": fmt.strict,
            }
            if fmt.description is not None:
                fmt_obj["description"] = fmt.description
            body["text"] = {"format": fmt_obj}

    def _decode_output_item(
        self,
        raw: dict[str, Any],
        *,
        provider_id: str | None,
        request_id: str | None,
    ) -> tuple[list[LLMOutputItem], list[str]]:
        native_pid = provider_id if provider_id is not None else ""
        item_type = raw.get("type")
        item_id = raw["id"] if isinstance(raw.get("id"), str) else None

        if item_type == "message":
            raw_content = raw.get("content", [])
            if not isinstance(raw_content, list):
                raise ProviderProtocolError(
                    "Responses message item 'content' must be a list",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            parts: list[LLMContent] = []
            refusals: list[str] = []
            unknown_items: list[LLMOutputItem] = []
            for part in raw_content:
                if not isinstance(part, dict):
                    raise ProviderProtocolError(
                        "Responses message content entry must be an object",
                        provider_id=provider_id,
                        protocol=self.protocol,
                        request_id=request_id,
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
                    refusal_text = part.get("refusal")
                    if isinstance(refusal_text, str) and refusal_text:
                        refusals.append(refusal_text)
                else:
                    block_type = (
                        part_type
                        if isinstance(part_type, str) and part_type
                        else "unknown"
                    )
                    unknown_items.append(
                        LLMProviderItem(
                            provider_type=f"message.content.{block_type}",
                            id=item_id,
                            native=LLMNativeData(
                                provider_id=native_pid,
                                protocol=self.protocol,
                                payload=dict(part),
                            ),
                        )
                    )

            decoded_items: list[LLMOutputItem] = []
            if parts:
                decoded_items.append(
                    LLMMessage(role="assistant", content=tuple(parts), id=item_id)
                )
            decoded_items.extend(unknown_items)
            return decoded_items, refusals

        if item_type == "function_call":
            call_id = raw.get("call_id")
            name = raw.get("name")
            arguments = raw.get("arguments", "")
            if (
                not isinstance(call_id, str)
                or not call_id
                or not isinstance(name, str)
                or not name
                or not isinstance(arguments, str)
            ):
                raise ProviderProtocolError(
                    "Responses function_call missing valid call_id, name, or arguments",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            has_extra = any(k not in _STANDARD_FUNCTION_CALL_KEYS for k in raw)
            tc_native = (
                LLMNativeData(
                    provider_id=native_pid,
                    protocol=self.protocol,
                    payload=dict(raw),
                )
                if has_extra
                else None
            )
            return (
                [
                    LLMToolCall(
                        call_id=call_id,
                        name=name,
                        arguments=arguments,
                        id=item_id,
                        native=tc_native,
                    )
                ],
                [],
            )

        if item_type == "reasoning":
            raw_summary = raw.get("summary", [])
            summary = (
                tuple(
                    entry["text"]
                    for entry in raw_summary
                    if isinstance(entry, dict) and isinstance(entry.get("text"), str)
                )
                if isinstance(raw_summary, list)
                else ()
            )
            raw_content = raw.get("content")
            reasoning_text: str | None = None
            if isinstance(raw_content, list):
                chunks = [
                    entry["text"]
                    for entry in raw_content
                    if isinstance(entry, dict) and isinstance(entry.get("text"), str)
                ]
                if chunks:
                    reasoning_text = "".join(chunks)

            encrypted = (
                raw["encrypted_content"]
                if isinstance(raw.get("encrypted_content"), str)
                else None
            )
            return (
                [
                    LLMReasoning(
                        text=reasoning_text,
                        summary=summary,
                        encrypted_content=encrypted,
                        id=item_id,
                        native=LLMNativeData(
                            provider_id=native_pid,
                            protocol=self.protocol,
                            payload=dict(raw),
                        ),
                    )
                ],
                [],
            )

        if not isinstance(item_type, str) or not item_type:
            raise ProviderProtocolError(
                "Responses output item missing string 'type'",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        return (
            [
                LLMProviderItem(
                    provider_type=item_type,
                    id=item_id,
                    native=LLMNativeData(
                        provider_id=native_pid,
                        protocol=self.protocol,
                        payload=dict(raw),
                    ),
                )
            ],
            [],
        )

    @staticmethod
    def _resolve_finish_reason(
        *,
        status: str,
        incomplete_details: Any,
        output: list[LLMOutputItem],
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
        if any(isinstance(item, LLMToolCall) for item in output):
            return "tool_calls"
        return "stop"

    @staticmethod
    def _parse_usage(raw: Any) -> LLMUsage | None:
        if not isinstance(raw, dict):
            return None
        output_details = raw.get("output_tokens_details")
        input_details = raw.get("input_tokens_details")
        reasoning_tokens = (
            output_details.get("reasoning_tokens")
            if isinstance(output_details, dict)
            else None
        )
        cache_read_tokens = (
            input_details.get("cached_tokens")
            if isinstance(input_details, dict)
            else None
        )
        return LLMUsage(
            input_tokens=raw.get("input_tokens"),
            output_tokens=raw.get("output_tokens"),
            total_tokens=raw.get("total_tokens"),
            reasoning_tokens=reasoning_tokens,
            cache_read_tokens=cache_read_tokens,
            native=dict(raw),
        )

    @staticmethod
    def _event_item_key(payload: dict[str, Any]) -> str:
        item_id = payload.get("item_id")
        if isinstance(item_id, str) and item_id:
            return item_id
        return f"item_{payload.get('output_index', 0)}"
