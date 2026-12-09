"""Shared helpers for OpenAI-compatible protocol adapters."""

from collections.abc import Mapping
from typing import Any

from autoagent.agent.models import LLMNativeData, ProviderSource
from autoagent.agent.providers.base import extract_request_id, is_retryable_status
from autoagent.agent.providers.errors import (
    ProviderAPIError,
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
    default_msg = (
        f"HTTP {status_code} error from provider"
        if status_code is not None
        else "Provider reported an error"
    )
    message = default_msg

    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            if err.get("message") is not None:
                message = str(err["message"])
            if err.get("code") is not None:
                error_code = str(err["code"])
            if err.get("type") is not None:
                error_type = str(err["type"])
        elif isinstance(err, str) and err.strip():
            message = err.strip()
        elif isinstance(payload.get("message"), str) and payload["message"].strip():
            message = payload["message"].strip()
            if payload.get("code") is not None:
                error_code = str(payload["code"])
            if payload.get("type") is not None:
                error_type = str(payload["type"])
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
    source: ProviderSource,
    *,
    protocol: str,
    provider_id: str | None,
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
    native: LLMNativeData,
    *,
    protocol: str,
    provider_id: str | None,
) -> None:
    """Ensure native replay data matches the target protocol and an identified connection."""
    if native.protocol != protocol:
        raise ProviderUnsupportedError(
            f"Native payload protocol {native.protocol!r} is incompatible "
            f"with {protocol!r}",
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


def prepare_strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``schema`` ensuring object nodes set ``additionalProperties: false``.

    Does not mutate the input mapping or nested objects, and preserves explicit
    ``additionalProperties`` declarations.
    """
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
    is_object = node_type == "object" or (
        isinstance(node_type, list) and "object" in node_type
    )
    if is_object and "additionalProperties" not in result:
        result["additionalProperties"] = False

    return result
