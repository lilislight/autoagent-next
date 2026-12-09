"""Shared helpers for OpenAI-compatible protocol adapters."""

import json
from collections.abc import Mapping
from typing import Any

from autoagent.agent.models import (
    LLMJsonSchemaFormat,
    LLMNativeData,
    LLMProviderOptions,
    LLMReasoningOptions,
    LLMToolDefinition,
    LLMUsage,
    ProviderSource,
)
from autoagent.agent.providers.base import extract_request_id, is_retryable_status
from autoagent.agent.providers.errors import (
    ProviderAPIError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)


def parse_openai_error(
    status_code: int | None,
    payload: Any,
    *,
    protocol: str,
    provider_id: str | None = None,
    response_headers: Mapping[str, str] | None = None,
) -> ProviderAPIError:
    """Decode an OpenAI-compatible HTTP or stream error payload into ProviderAPIError."""
    request_id = extract_request_id(response_headers)
    error_code: str | None = None
    error_type: str | None = None
    message = (
        f"HTTP {status_code} error from provider"
        if status_code is not None
        else "Provider reported an error"
    )

    if isinstance(payload, dict):
        err = payload.get("error")
        source = (
            err
            if isinstance(err, dict)
            else (
                payload
                if isinstance(payload.get("message"), str)
                and payload["message"].strip()
                else None
            )
        )
        if source is not None:
            if source.get("message") is not None:
                message = str(source["message"])
            if source.get("code") is not None:
                error_code = str(source["code"])
            if source.get("type") is not None:
                error_type = str(source["type"])
        elif isinstance(err, str) and err.strip():
            message = err.strip()
    elif isinstance(payload, str) and payload.strip():
        snippet = payload.strip()[:500]
        message = (
            f"HTTP {status_code}: {snippet}" if status_code is not None else snippet
        )

    retryable = (
        is_retryable_status(status_code)
        or error_type in {"server_error", "rate_limit_error"}
        or error_code in {"rate_limit_exceeded", "server_error", "overloaded"}
    )
    return ProviderAPIError(
        message,
        provider_id=provider_id,
        protocol=protocol,
        status_code=status_code,
        request_id=request_id,
        error_code=error_code,
        error_type=error_type,
        retryable=retryable,
    )


def check_provider_source(
    source: ProviderSource, *, protocol: str, provider_id: str | None
) -> None:
    """Ensure a ProviderSource matches an explicitly identified provider connection."""
    if provider_id is None:
        raise ProviderUnsupportedError(
            "ProviderSource requires an explicit provider_id on the provider connection",
            provider_id=None,
            protocol=protocol,
        )
    if source.provider_id != provider_id:
        raise ProviderUnsupportedError(
            f"ProviderSource for provider {source.provider_id!r} is incompatible "
            f"with connection {provider_id!r}",
            provider_id=provider_id,
            protocol=protocol,
        )


def check_native_compatibility(
    native: LLMNativeData, *, protocol: str, provider_id: str | None
) -> None:
    """Ensure native replay data matches the target protocol and an identified connection."""
    if native.protocol != protocol:
        raise ProviderUnsupportedError(
            f"Native payload protocol {native.protocol!r} is incompatible with {protocol!r}",
            provider_id=provider_id,
            protocol=protocol,
        )
    if provider_id is None:
        raise ProviderUnsupportedError(
            "Replaying connection-scoped LLMNativeData requires an explicit "
            "provider_id on the provider connection",
            provider_id=None,
            protocol=protocol,
        )
    if native.provider_id != provider_id:
        raise ProviderUnsupportedError(
            f"Native payload provider {native.provider_id!r} is incompatible "
            f"with connection {provider_id!r}",
            provider_id=provider_id,
            protocol=protocol,
        )


def extract_reasoning_effort(
    reasoning: LLMReasoningOptions | None, *, protocol: str, provider_id: str | None
) -> str | None:
    """Validate OpenAI-compatible reasoning options and return effort if set."""
    if reasoning is None:
        return None
    if reasoning.budget_tokens is not None:
        raise ProviderUnsupportedError(
            f"{protocol} does not support reasoning.budget_tokens",
            provider_id=provider_id,
            protocol=protocol,
        )
    if reasoning.enabled is False:
        raise ProviderUnsupportedError(
            f"{protocol} does not support reasoning.enabled=False; "
            "configure effort or provider_options explicitly",
            provider_id=provider_id,
            protocol=protocol,
        )
    if reasoning.enabled is True and reasoning.effort is None:
        raise ProviderUnsupportedError(
            f"{protocol} cannot express reasoning.enabled=True without reasoning.effort",
            provider_id=provider_id,
            protocol=protocol,
        )
    return reasoning.effort


def resolve_effective_option(
    provider_options: tuple[LLMProviderOptions, ...],
    *,
    protocol: str,
    provider_id: str | None,
    key: str,
    default: Any,
) -> Any:
    """Resolve the effective wire value of ``key`` after matching provider_options."""
    value = default
    for target_pid in (None, provider_id) if provider_id is not None else (None,):
        for option in provider_options:
            if (
                option.protocol == protocol
                and option.provider_id == target_pid
                and key in option.values
            ):
                value = option.values[key]
    return value


def resolve_response_model(
    raw_model: Any,
    *,
    request_model: str,
    provider_options: tuple[LLMProviderOptions, ...],
    protocol: str,
    provider_id: str | None,
) -> str:
    """Resolve model name from response payload or effective sent request model."""
    if isinstance(raw_model, str) and raw_model:
        return raw_model
    effective = resolve_effective_option(
        provider_options,
        protocol=protocol,
        provider_id=provider_id,
        key="model",
        default=request_model,
    )
    return effective if isinstance(effective, str) and effective else request_model


def parse_sse_json(
    raw_data: str, *, protocol: str, provider_id: str | None, request_id: str | None
) -> dict[str, Any]:
    """Parse an SSE data string into a JSON object or raise ProviderProtocolError."""
    try:
        payload = json.loads(raw_data)
    except ValueError as exc:
        raise ProviderProtocolError(
            f"Invalid JSON in {protocol} SSE event",
            provider_id=provider_id,
            protocol=protocol,
            request_id=request_id,
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderProtocolError(
            f"{protocol} SSE event JSON must be an object",
            provider_id=provider_id,
            protocol=protocol,
            request_id=request_id,
        )
    return payload


def stream_headers(base_headers: Mapping[str, str], *, stream: bool) -> dict[str, str]:
    """Return request headers adding Accept: text/event-stream for streaming calls."""
    headers = dict(base_headers)
    if stream and not any(k.lower() == "accept" for k in headers):
        headers["Accept"] = "text/event-stream"
    return headers


def encode_tool_function(tool: LLMToolDefinition) -> dict[str, Any]:
    """Encode an LLMToolDefinition's shared function body (applying strict schema)."""
    fn: dict[str, Any] = {
        "name": tool.name,
        "parameters": (
            prepare_strict_json_schema(tool.parameters)
            if tool.strict is True
            else tool.parameters
        ),
    }
    if tool.description is not None:
        fn["description"] = tool.description
    if tool.strict is not None:
        fn["strict"] = tool.strict
    return fn


def encode_json_schema_format(fmt: LLMJsonSchemaFormat) -> dict[str, Any]:
    """Encode an LLMJsonSchemaFormat payload (applying strict schema if strict=True)."""
    obj: dict[str, Any] = {
        "name": fmt.name,
        "schema": (
            prepare_strict_json_schema(fmt.json_schema)
            if fmt.strict is True
            else fmt.json_schema
        ),
        "strict": fmt.strict,
    }
    if fmt.description is not None:
        obj["description"] = fmt.description
    return obj


def parse_llm_usage(
    raw: Any,
    *,
    input_key: str,
    output_key: str,
    input_details_key: str,
    output_details_key: str,
) -> LLMUsage | None:
    """Parse an OpenAI-family usage dict into LLMUsage."""
    if not isinstance(raw, dict):
        return None
    in_details = raw.get(input_details_key)
    out_details = raw.get(output_details_key)
    return LLMUsage(
        input_tokens=raw.get(input_key),
        output_tokens=raw.get(output_key),
        total_tokens=raw.get("total_tokens"),
        reasoning_tokens=(
            out_details.get("reasoning_tokens")
            if isinstance(out_details, dict)
            else None
        ),
        cache_read_tokens=(
            in_details.get("cached_tokens") if isinstance(in_details, dict) else None
        ),
        native=dict(raw),
    )


def prepare_strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``schema`` ensuring object nodes set ``additionalProperties: false``."""
    return _prepare_schema_node(schema)


def _prepare_schema_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_prepare_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in {"properties", "$defs", "definitions"} and isinstance(value, dict):
            result[key] = {k: _prepare_schema_node(v) for k, v in value.items()}
        elif key in {"items", "additionalProperties"} and isinstance(
            value, (dict, list)
        ):
            result[key] = _prepare_schema_node(value)
        elif key in {"anyOf", "oneOf", "allOf", "prefixItems"} and isinstance(
            value, list
        ):
            result[key] = [_prepare_schema_node(v) for v in value]
        else:
            result[key] = value

    node_type = result.get("type")
    if (
        node_type == "object" or (isinstance(node_type, list) and "object" in node_type)
    ) and "additionalProperties" not in result:
        result["additionalProperties"] = False
    return result
