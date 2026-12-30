"""MCPTool adapter and paginated tool discovery over the official MCP Client."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from autoagent.agent.mcp._content import convert_call_tool_result
from autoagent.agent.models import (
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.tools.policy import OperationResolver, ToolPolicy

if TYPE_CHECKING:
    from mcp import Client
    from mcp.types import Tool as RemoteTool

_INSTALL_HINT = (
    "MCP integration requires the optional 'mcp' extra; "
    "install 'autoagent-agent[mcp]' (for example `uv sync --extra mcp`)."
)


def _require_mcp_dependencies() -> tuple[Any, Any, type[Exception], type[Exception]]:
    try:
        import mcp  # noqa: F401
        from jsonschema.validators import validator_for
        from referencing import Registry
        from referencing.exceptions import NoSuchResource, Unresolvable
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc
    return validator_for, Registry, NoSuchResource, Unresolvable


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON argument key: {key!r}")
        result[key] = value
    return result


def _parse_finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON number is not allowed: {raw}")
    return value


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"Non-finite JSON number is not allowed: {constant}")


def _error_result(call: LLMToolCall, message: str) -> LLMToolResult:
    return LLMToolResult(
        call_id=call.call_id,
        name=call.name,
        content=[TextContent(text=message)],
        is_error=True,
    )


def _format_call_error(exc: Exception) -> str:
    error_data = getattr(exc, "error", None)
    code = getattr(error_data, "code", None)
    msg = getattr(error_data, "message", None)
    if isinstance(code, int) and isinstance(msg, str):
        return f"MCP tool call failed (code {code}): {msg}"

    # Avoid leaking request headers/tokens from HTTP client exceptions.
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int):
        return f"MCP transport error: HTTP {status_code}"

    module = type(exc).__module__
    if module.startswith(("httpx", "httpcore")):
        return f"MCP transport error ({type(exc).__name__})"

    detail = str(exc)
    return (
        f"MCP tool call failed ({type(exc).__name__}): {detail}"
        if detail
        else f"MCP tool call failed ({type(exc).__name__})"
    )


class MCPTool:
    """Thin Tool Protocol adapter wrapping one remote MCP tool on a borrowed Client."""

    def __init__(
        self,
        client: Client,
        remote_tool: RemoteTool,
        *,
        name: str | None = None,
        policies: Iterable[ToolPolicy] = (),
        default_policy: ToolPolicy | None = None,
        operation_resolver: OperationResolver | None = None,
    ) -> None:
        validator_for, registry_cls, no_such_resource, unresolvable = (
            _require_mcp_dependencies()
        )

        remote_name = remote_tool.name
        if not isinstance(remote_name, str) or not remote_name:
            raise ValueError("Remote MCP tool name must be a non-empty string.")
        local_name = remote_name if name is None else name
        if not isinstance(local_name, str) or not local_name:
            raise ValueError("MCPTool local name must be a non-empty string.")

        raw_schema = remote_tool.input_schema
        if not isinstance(raw_schema, dict):
            raise TypeError(
                "Remote MCP tool input_schema must be a JSON Schema object."
            )
        schema = deepcopy(raw_schema)

        def _no_remote_schema(uri: str) -> Any:
            raise no_such_resource(ref=uri)

        validator_type = validator_for(schema)
        validator_type.check_schema(schema)
        self._validator = validator_type(
            schema, registry=registry_cls(retrieve=_no_remote_schema)
        )
        self._unresolvable_error = unresolvable

        self._client = client
        self.remote_name: str = remote_name
        self._definition = LLMToolDefinition(
            name=local_name,
            description=remote_tool.description,
            parameters=schema,
        )
        self.policies: list[ToolPolicy] = list(policies)
        self.default_policy: ToolPolicy | None = default_policy
        self.operation_resolver: OperationResolver | None = operation_resolver

    @property
    def definition(self) -> LLMToolDefinition:
        """Declarative LLMToolDefinition derived from the remote MCP tool schema."""
        return self._definition

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]:
        """Validate raw JSON arguments against the remote JSON Schema offline."""
        if call.name != self._definition.name:
            raise ValueError(
                f"Tool name mismatch: expected {self._definition.name!r}, got {call.name!r}"
            )
        raw_args = json.loads(
            call.arguments,
            object_pairs_hook=_unique_object,
            parse_float=_parse_finite_float,
            parse_constant=_reject_non_finite,
        )
        if not isinstance(raw_args, dict):
            raise ValueError(  # noqa: TRY004
                f"Invalid tool arguments: expected JSON object, got {type(raw_args).__name__}"
            )
        try:
            errors = list(self._validator.iter_errors(raw_args))
        except self._unresolvable_error as exc:
            raise ValueError(
                f"Cannot validate tool arguments: unresolvable schema reference ({exc})"
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"Cannot validate tool arguments against schema ({type(exc).__name__}): {exc}"
            ) from exc
        if errors:
            details = "; ".join(
                f"{'.'.join(str(part) for part in err.absolute_path) or 'arguments'}: {err.message}"
                for err in errors
            )
            raise ValueError(f"Invalid tool arguments: {details}")
        return raw_args

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        """Validate arguments, invoke the remote MCP tool once, and adapt its result."""
        try:
            arguments = self.parse_arguments(call)
        except json.JSONDecodeError as exc:
            return _error_result(call, f"Invalid tool arguments JSON: {exc}")
        except (ValueError, RuntimeError) as exc:
            return _error_result(call, str(exc))
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                call,
                f"Cannot validate tool arguments ({type(exc).__name__}): {exc}",
            )

        try:
            remote_result = await self._client.call_tool(
                self.remote_name, arguments=arguments
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(call, _format_call_error(exc))

        try:
            return convert_call_tool_result(call, remote_result)
        except Exception as exc:  # noqa: BLE001
            return _error_result(call, f"MCP tool result conversion failed: {exc}")


async def load_mcp_tools(
    client: Client,
    *,
    prefix: str = "",
    policies: Iterable[ToolPolicy] = (),
    default_policy: ToolPolicy | None = None,
) -> list[MCPTool]:
    """Discover all tools from an already-connected MCP Client across pagination."""
    _require_mcp_dependencies()
    if not isinstance(prefix, str):
        raise TypeError("prefix must be a string")

    resolved_policies = tuple(policies)
    tools: list[MCPTool] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()

    while True:
        page = await client.list_tools(cursor=cursor)
        for remote_tool in page.tools:
            local_name = f"{prefix}{remote_tool.name}" if prefix else remote_tool.name
            tools.append(
                MCPTool(
                    client,
                    remote_tool,
                    name=local_name,
                    policies=resolved_policies,
                    default_policy=default_policy,
                )
            )
        next_cursor = page.next_cursor
        if next_cursor is None:
            return tools
        if next_cursor in seen_cursors:
            raise RuntimeError(
                f"MCP list_tools returned duplicate pagination cursor {next_cursor!r}."
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor
