"""Shared helpers for OpenAI-compatible protocol adapters."""

import json
from collections.abc import Mapping
from typing import Any

from autoagent.agent.models import (
    LLMJsonSchemaFormat,
    LLMNativeData,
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


def resolve_response_model(
    raw_model: Any,
    *,
    request_model: str,
    overrides: Mapping[str, Any],
) -> str:
    """Resolve model name from response payload or effective option overrides."""
    if isinstance(raw_model, str) and raw_model:
        return raw_model
    effective = overrides.get("model")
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


def encode_tool_function(
    tool: LLMToolDefinition,
    *,
    protocol: str = "openai",
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Encode an LLMToolDefinition's shared function body (applying strict schema)."""
    fn: dict[str, Any] = {
        "name": tool.name,
        "parameters": (
            prepare_strict_json_schema(
                tool.parameters, protocol=protocol, provider_id=provider_id
            )
            if tool.strict is True
            else tool.parameters
        ),
    }
    if tool.description is not None:
        fn["description"] = tool.description
    if tool.strict is not None:
        fn["strict"] = tool.strict
    return fn


def encode_json_schema_format(
    fmt: LLMJsonSchemaFormat,
    *,
    protocol: str = "openai",
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Encode an LLMJsonSchemaFormat payload (applying strict schema if strict=True)."""
    obj: dict[str, Any] = {
        "name": fmt.name,
        "schema": (
            prepare_strict_json_schema(
                fmt.json_schema, protocol=protocol, provider_id=provider_id
            )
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


def prepare_strict_json_schema(
    schema: dict[str, Any],
    *,
    protocol: str = "openai",
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Prepare a strict OpenAI JSON Schema or raise ProviderUnsupportedError if incompatible.

    Applies minimal safe transformations without mutating ``schema``:
    - Requires an object root schema.
    - Ensures every object sets ``additionalProperties: false``, rejecting explicit
      ``additionalProperties: true`` or schema dicts (e.g. open/typed dictionaries).
    - Ensures every object's ``required`` lists all ``properties``, safely promoting
      optional nullable fields (without non-null defaults) and rejecting optional
      non-nullable fields or non-null defaults that would change semantics.
    """
    if not isinstance(schema, dict):
        raise ProviderUnsupportedError(
            "OpenAI strict schema must be a JSON object schema",
            provider_id=provider_id,
            protocol=protocol,
        )
    root_type = schema.get("type")
    if root_type != "object" and not (
        isinstance(root_type, list) and "object" in root_type
    ):
        raise ProviderUnsupportedError(
            "OpenAI strict mode requires a root object schema ('type': 'object')",
            provider_id=provider_id,
            protocol=protocol,
        )
    defs: dict[str, Any] = {}
    for key in ("$defs", "definitions"):
        raw_defs = schema.get(key)
        if isinstance(raw_defs, dict):
            defs.update(raw_defs)
    return _prepare_schema_node(
        schema, defs=defs, protocol=protocol, provider_id=provider_id, path="$"
    )


def _allows_null(
    node: Any, defs: Mapping[str, Any], seen: frozenset[str] = frozenset()
) -> bool:
    if not isinstance(node, dict):
        return False
    ref = node.get("$ref")
    if isinstance(ref, str) and ref not in seen:
        for prefix in ("#/$defs/", "#/definitions/"):
            if ref.startswith(prefix):
                target = defs.get(ref.removeprefix(prefix))
                if _allows_null(target, defs, seen | {ref}):
                    return True
    node_type = node.get("type")
    if node_type == "null" or (isinstance(node_type, list) and "null" in node_type):
        return True
    for key in ("anyOf", "oneOf"):
        branches = node.get(key)
        if isinstance(branches, list) and any(
            _allows_null(branch, defs, seen) for branch in branches
        ):
            return True
    return False


def _prepare_schema_node(
    node: Any,
    *,
    defs: Mapping[str, Any],
    protocol: str,
    provider_id: str | None,
    path: str,
) -> Any:
    if isinstance(node, list):
        return [
            _prepare_schema_node(
                item,
                defs=defs,
                protocol=protocol,
                provider_id=provider_id,
                path=f"{path}[{idx}]",
            )
            for idx, item in enumerate(node)
        ]
    if not isinstance(node, dict):
        return node

    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in {"properties", "$defs", "definitions"} and isinstance(value, dict):
            result[key] = {
                k: _prepare_schema_node(
                    v,
                    defs=defs,
                    protocol=protocol,
                    provider_id=provider_id,
                    path=f"{path}.{key}.{k}",
                )
                for k, v in value.items()
            }
        elif key == "items" and isinstance(value, (dict, list)):
            result[key] = _prepare_schema_node(
                value,
                defs=defs,
                protocol=protocol,
                provider_id=provider_id,
                path=f"{path}.items",
            )
        elif key in {"anyOf", "oneOf", "allOf", "prefixItems"} and isinstance(
            value, list
        ):
            result[key] = [
                _prepare_schema_node(
                    v,
                    defs=defs,
                    protocol=protocol,
                    provider_id=provider_id,
                    path=f"{path}.{key}[{idx}]",
                )
                for idx, v in enumerate(value)
            ]
        else:
            result[key] = value

    node_type = result.get("type")
    is_object = (
        node_type == "object"
        or (isinstance(node_type, list) and "object" in node_type)
        or "properties" in result
    )
    if is_object:
        if "additionalProperties" not in result:
            result["additionalProperties"] = False
        elif result["additionalProperties"] is not False:
            raise ProviderUnsupportedError(
                f"OpenAI strict schema at {path} requires additionalProperties=false; "
                "open objects and dynamic/typed dictionaries are incompatible with strict=True",
                provider_id=provider_id,
                protocol=protocol,
            )

        props = result.get("properties")
        if isinstance(props, dict) and props:
            raw_required = result.get("required")
            if raw_required is None:
                required: list[str] = []
            elif isinstance(raw_required, list) and all(
                isinstance(item, str) for item in raw_required
            ):
                required = list(raw_required)
            else:
                raise ProviderUnsupportedError(
                    f"OpenAI strict schema at {path} has non-string 'required' entries",
                    provider_id=provider_id,
                    protocol=protocol,
                )
            req_set = set(required)
            for prop_name, prop_schema in props.items():
                if prop_name in req_set:
                    continue
                if (
                    isinstance(prop_schema, dict)
                    and "default" in prop_schema
                    and prop_schema["default"] is not None
                ):
                    raise ProviderUnsupportedError(
                        f"OpenAI strict schema cannot preserve non-null default on optional "
                        f"property {path}.{prop_name!r}; set strict=False or make it required",
                        provider_id=provider_id,
                        protocol=protocol,
                    )
                if not _allows_null(prop_schema, defs):
                    raise ProviderUnsupportedError(
                        f"OpenAI strict schema requires all properties in 'required', but "
                        f"optional property {path}.{prop_name!r} is not nullable; set "
                        "strict=False or make it required/nullable",
                        provider_id=provider_id,
                        protocol=protocol,
                    )
                if isinstance(prop_schema, dict) and prop_schema.get("default") is None:
                    prop_schema.pop("default", None)
                required.append(prop_name)
                req_set.add(prop_name)
            result["required"] = required
    return result
