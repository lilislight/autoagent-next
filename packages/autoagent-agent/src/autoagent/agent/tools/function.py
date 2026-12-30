"""Function-backed Tool implementation using Python signatures and Pydantic."""

import inspect
import json
from collections.abc import Callable, Iterable
from typing import Any, get_type_hints

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMContent,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
    VideoContent,
)
from autoagent.agent.tools.policy import OperationResolver, ToolPolicy

_CONTENT_TYPES = (TextContent, ImageContent, AudioContent, VideoContent)
_UNSUPPORTED_PARAM_KINDS = frozenset(
    {
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.VAR_POSITIONAL,
        inspect.Parameter.VAR_KEYWORD,
    }
)


def _error_result(call: LLMToolCall, message: str) -> LLMToolResult:
    return LLMToolResult(
        call_id=call.call_id,
        name=call.name,
        content=[TextContent(text=message)],
        is_error=True,
    )


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(piece) for piece in err["loc"]) or "arguments"
        parts.append(f"{loc}: {err['msg']}")
    return "Invalid tool arguments: " + "; ".join(parts)


def _convert_result(value: Any) -> list[LLMContent]:
    if isinstance(value, str):
        return [TextContent(text=value)]
    if isinstance(value, _CONTENT_TYPES):
        return [value]
    if isinstance(value, BaseModel):
        return [TextContent(text=value.model_dump_json())]
    if (
        isinstance(value, list)
        and value
        and any(isinstance(item, _CONTENT_TYPES) for item in value)
    ):
        if all(isinstance(item, _CONTENT_TYPES) for item in value):
            return list(value)
        raise TypeError("Tool result list cannot mix LLMContent with plain values")
    if value is None or isinstance(value, (bool, int, float, list, dict)):
        return [
            TextContent(text=json.dumps(value, allow_nan=False, ensure_ascii=False))
        ]
    raise TypeError(f"Unsupported tool return type: {type(value).__name__}")


class FunctionTool:
    """Executable Tool wrapping a synchronous or asynchronous Python function."""

    def __init__(
        self,
        function: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        policies: Iterable[ToolPolicy] = (),
        default_policy: ToolPolicy | None = None,
        operation_resolver: OperationResolver | None = None,
    ) -> None:
        if not callable(function):
            raise TypeError("FunctionTool requires a callable")

        resolved_name = (
            name if name is not None else getattr(function, "__name__", None)
        )
        if not isinstance(resolved_name, str) or not resolved_name:
            raise ValueError("Tool name must be a non-empty string")
        resolved_description = (
            description if description is not None else inspect.getdoc(function)
        )

        signature = inspect.signature(function)
        hints = get_type_hints(function, include_extras=True)

        fields: dict[str, Any] = {}
        param_names: list[str] = []
        for param in signature.parameters.values():
            if param.kind in _UNSUPPORTED_PARAM_KINDS:
                raise TypeError(
                    f"FunctionTool does not support {param.kind.description} parameter {param.name!r}"
                )
            annotation = hints.get(param.name, Any)
            default = ... if param.default is inspect.Parameter.empty else param.default
            fields[param.name] = (annotation, default)
            param_names.append(param.name)

        args_model: type[BaseModel] = create_model(
            f"{resolved_name}_arguments",
            __config__=ConfigDict(extra="forbid"),
            **fields,
        )
        parameters = args_model.model_json_schema()

        self._function = function
        self._is_async = inspect.iscoroutinefunction(function)
        self._param_names = tuple(param_names)
        self._args_model = args_model
        self._definition = LLMToolDefinition(
            name=resolved_name,
            description=resolved_description,
            parameters=parameters,
        )
        self.policies: list[ToolPolicy] = list(policies)
        self.default_policy: ToolPolicy | None = default_policy
        self.operation_resolver: OperationResolver | None = operation_resolver

    @property
    def definition(self) -> LLMToolDefinition:
        """Declarative LLMToolDefinition generated from the wrapped function."""
        return self._definition

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]:
        """Parse JSON arguments, validate them, and return native Python kwargs."""
        raw_args = json.loads(call.arguments)
        if not isinstance(raw_args, dict):
            raise ValueError(  # noqa: TRY004
                f"Invalid tool arguments: expected JSON object, got {type(raw_args).__name__}"
            )
        validated = self._args_model.model_validate(raw_args)
        return {name: getattr(validated, name) for name in self._param_names}

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        """Parse and validate JSON arguments, invoke the function, and convert its result."""
        try:
            kwargs = self.parse_arguments(call)
        except json.JSONDecodeError as exc:
            return _error_result(call, f"Invalid tool arguments JSON: {exc}")
        except ValidationError as exc:
            return _error_result(call, _format_validation_error(exc))
        except ValueError as exc:
            return _error_result(call, str(exc))

        try:
            raw_result = self._function(**kwargs)
            if self._is_async:
                raw_result = await raw_result
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                call, f"Tool execution failed ({type(exc).__name__}): {exc}"
            )

        try:
            content = _convert_result(raw_result)
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                call, f"Tool result conversion failed ({type(exc).__name__}): {exc}"
            )

        return LLMToolResult(
            call_id=call.call_id,
            name=call.name,
            content=content,
            is_error=False,
        )


def tool(function: Callable[..., Any]) -> FunctionTool:
    """Wrap a synchronous or asynchronous Python function as a FunctionTool."""
    return FunctionTool(function)
