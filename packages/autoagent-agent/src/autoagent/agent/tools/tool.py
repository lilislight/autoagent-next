"""Unified Tool contract, local FunctionTool adapter, decorator, and composition helpers."""

from __future__ import annotations

import copy
import functools
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import (
    Any,
    Protocol,
    get_type_hints,
    overload,
    runtime_checkable,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    create_model,
)
from pydantic.fields import FieldInfo

from autoagent.agent.models import (
    AudioContent,
    FileContent,
    ImageContent,
    LLMContent,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
    VideoContent,
)
from autoagent.agent.tools._json import (
    check_finite_json,
    clone_json_mapping,
    clone_json_value,
    encode_json_text,
    parse_json_object,
)
from autoagent.agent.tools.policy import (
    ToolDecision,
    ToolOperation,
    ToolPolicyLike,
    combine_decisions,
)

type ToolOperationResolver = Callable[
    [dict[str, JsonValue]],
    ToolOperation
    | Sequence[ToolOperation]
    | None
    | Awaitable[ToolOperation | Sequence[ToolOperation] | None],
]

_TOOL_CONFIG_ATTR = "__autoagent_tool_config__"
_UNSET: Any = object()
_CONTENT_TYPES = (TextContent, ImageContent, AudioContent, VideoContent, FileContent)
_RESERVED_MODEL_NAMES = frozenset(dir(BaseModel))


@dataclass(frozen=True, slots=True)
class _ToolDecoratorConfig:
    name: str | None = None
    description: str | None = None
    strict: bool | None = None
    policy: ToolPolicyLike | None = None
    operation_resolver: ToolOperationResolver | None = None
    operation_schema: dict[str, Any] | None = None


@runtime_checkable
class Tool(Protocol):
    """Unified tool contract for local Python adapters and remote/external tools."""

    @property
    def definition(self) -> LLMToolDefinition: ...

    policy: ToolPolicyLike | None

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    """Single-preparation result reused across policy evaluation and execution.

    Holds either a model-facing argument error (`error is not None`) or the
    validated JSON-compatible `arguments` facts together with opaque execution
    state bound to the specific Tool instance.
    """

    call: LLMToolCall
    tool_name: str
    arguments: dict[str, JsonValue] | None = None
    error: LLMToolResult | None = None
    _tool: Any = field(default=None, repr=False, compare=False)
    _payload: Any = field(default=None, repr=False, compare=False)

    @property
    def is_valid(self) -> bool:
        """Return True when argument preparation succeeded without error."""
        return self.error is None


def _validate_policy(policy: ToolPolicyLike | None) -> ToolPolicyLike | None:
    if policy is not None and not callable(policy):
        raise TypeError("Tool policy must be a ToolPolicy, callable, or None.")
    return policy


def _validate_operation_resolver(
    resolver: ToolOperationResolver | None,
) -> ToolOperationResolver | None:
    if resolver is not None and not callable(resolver):
        raise TypeError("operation_resolver must be callable or None.")
    return resolver


def _validate_operation_schema(
    schema: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if schema is None:
        return None
    if not isinstance(schema, Mapping):
        raise TypeError("operation_schema must be a JSON-compatible mapping or None.")
    return clone_json_mapping(schema)


def _argument_error_result(
    call: LLMToolCall, tool_name: str, message: str
) -> LLMToolResult:
    return LLMToolResult(
        call_id=call.call_id,
        name=tool_name,
        content=(TextContent(text=f"Invalid tool arguments: {message}"),),
        is_error=True,
    )


def _execution_error_result(
    call: LLMToolCall, tool_name: str, exc: Exception
) -> LLMToolResult:
    detail = str(exc).strip()
    suffix = f": {detail}" if detail else ""
    return LLMToolResult(
        call_id=call.call_id,
        name=tool_name,
        content=(
            TextContent(text=f"Tool execution failed ({type(exc).__name__}){suffix}"),
        ),
        is_error=True,
    )


def _format_validation_error(error: ValidationError) -> str:
    details = error.errors(
        include_url=False, include_input=False, include_context=False
    )
    parts: list[str] = []
    for item in details:
        loc = ".".join(str(part) for part in item["loc"]) or "arguments"
        parts.append(f"{loc}: {item['msg']}")
    return "; ".join(parts)


def _convert_return_value(value: Any) -> tuple[LLMContent, ...]:
    """Convert a tool handler return value into LLMToolResult.content blocks."""
    if isinstance(value, str):
        return (TextContent(text=value),)
    if isinstance(value, _CONTENT_TYPES):
        return (value,)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) == 0:
            return (TextContent(text="[]"),)
        has_content = any(isinstance(item, _CONTENT_TYPES) for item in value)
        if has_content:
            blocks: list[LLMContent] = []
            for item in value:
                if isinstance(item, _CONTENT_TYPES):
                    blocks.append(item)
                elif isinstance(item, str):
                    blocks.append(TextContent(text=item))
                else:
                    blocks.append(TextContent(text=encode_json_text(item)))
            return tuple(blocks)
    return (TextContent(text=encode_json_text(value)),)


def _resolve_callable_source(handler: Callable[..., Any]) -> Callable[..., Any]:
    if isinstance(handler, functools.partial):
        return _resolve_callable_source(handler.func)
    if inspect.isfunction(handler) or inspect.ismethod(handler):
        return handler
    return handler.__call__


def _resolve_param_type_hints(source: Callable[..., Any]) -> dict[str, Any]:
    """Resolve parameter annotations only (ignoring return), supporting local types."""
    raw_annotations = getattr(source, "__annotations__", None)
    if not raw_annotations:
        return {}
    param_annotations = {
        key: value for key, value in raw_annotations.items() if key != "return"
    }
    if not param_annotations:
        return {}

    globalns = getattr(source, "__globals__", {})
    holder = type("_ToolParamAnnotations", (), {"__annotations__": param_annotations})
    try:
        return get_type_hints(holder, globalns=globalns, include_extras=True)
    except NameError:
        localns: dict[str, Any] = {}
        frame = inspect.currentframe()
        try:
            frames: list[Any] = []
            current = frame.f_back if frame is not None else None
            while current is not None:
                if current.f_globals.get("__name__") != __name__:
                    frames.append(current)
                current = current.f_back
            for caller in reversed(frames):
                localns.update(caller.f_locals)
        finally:
            del frame

        closure = getattr(source, "__closure__", None)
        code = getattr(source, "__code__", None)
        if closure and code:
            for name, cell in zip(code.co_freevars, closure, strict=False):
                try:
                    localns[name] = cell.cell_contents
                except ValueError:
                    pass

        return get_type_hints(
            holder, globalns=globalns, localns=localns, include_extras=True
        )


def _check_supported_signature(handler: Callable[..., Any]) -> inspect.Signature:
    source = _resolve_callable_source(handler)
    if inspect.isgeneratorfunction(source) or inspect.isasyncgenfunction(source):
        raise TypeError(
            "Tool handlers must return a single result; generators are unsupported."
        )
    signature = inspect.signature(handler)
    for parameter in signature.parameters.values():
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            raise TypeError(
                f"Tool parameter {parameter.name!r} uses unsupported kind "
                f"{parameter.kind.name}; only named parameters are supported."
            )
    return signature


def _build_input_model(
    handler: Callable[..., Any],
) -> tuple[type[BaseModel], tuple[tuple[str, str], ...], bool]:
    source = _resolve_callable_source(handler)
    signature = _check_supported_signature(handler)
    try:
        hints = _resolve_param_type_hints(source)
    except Exception as exc:
        raise TypeError(f"Tool annotations cannot be resolved: {exc}") from exc

    fields: dict[str, Any] = {}
    bindings: list[tuple[str, str]] = []
    accepts_var_keyword = False

    for index, parameter in enumerate(signature.parameters.values()):
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            accepts_var_keyword = True
            continue

        annotation = hints.get(parameter.name, parameter.annotation)
        if annotation is inspect.Parameter.empty:
            annotation = Any

        needs_internal = (
            parameter.name.startswith("_") or parameter.name in _RESERVED_MODEL_NAMES
        )
        field_name = f"autoagent_arg_{index}" if needs_internal else parameter.name

        if isinstance(parameter.default, FieldInfo):
            field_info = copy.copy(parameter.default)
            if needs_internal and field_info.alias is None:
                field_info.alias = parameter.name
            fields[field_name] = (annotation, field_info)
        else:
            default = (
                ...
                if parameter.default is inspect.Parameter.empty
                else parameter.default
            )
            if needs_internal:
                fields[field_name] = (
                    annotation,
                    Field(default=default, alias=parameter.name),
                )
            else:
                fields[field_name] = (annotation, default)

        bindings.append((field_name, parameter.name))

    model = create_model(
        "ToolArguments",
        __module__=getattr(source, "__module__", __name__),
        __config__=ConfigDict(
            extra="allow" if accepts_var_keyword else "forbid",
            allow_inf_nan=False,
        ),
        **fields,
    )
    return model, tuple(bindings), accepts_var_keyword


def _default_callable_name(handler: Callable[..., Any]) -> str:
    if isinstance(handler, functools.partial):
        return _default_callable_name(handler.func)
    name = getattr(handler, "__name__", None)
    if isinstance(name, str) and name:
        return name
    return type(handler).__name__


class FunctionTool:
    """Local Python callable adapter implementing the unified Tool contract."""

    def __init__(
        self,
        handler: Callable[..., Any],
        *,
        name: str | None = _UNSET,
        description: str | None = _UNSET,
        strict: bool | None = _UNSET,
        policy: ToolPolicyLike | None = _UNSET,
        operation_resolver: ToolOperationResolver | None = _UNSET,
        operation_schema: Mapping[str, Any] | None = _UNSET,
    ) -> None:
        if not callable(handler):
            raise TypeError("FunctionTool handler must be callable.")

        config: _ToolDecoratorConfig | None = getattr(handler, _TOOL_CONFIG_ATTR, None)

        resolved_name = (
            name
            if name is not _UNSET
            else (
                config.name
                if config is not None and config.name is not None
                else _default_callable_name(handler)
            )
        )
        if not isinstance(resolved_name, str) or not resolved_name.strip():
            raise ValueError("Tool name must be a non-empty string.")

        resolved_description = (
            description
            if description is not _UNSET
            else (
                config.description
                if config is not None and config.description is not None
                else inspect.getdoc(handler)
            )
        )
        resolved_strict = (
            strict
            if strict is not _UNSET
            else (config.strict if config is not None else None)
        )
        resolved_policy = (
            policy
            if policy is not _UNSET
            else (config.policy if config is not None else None)
        )
        resolved_resolver = (
            operation_resolver
            if operation_resolver is not _UNSET
            else (config.operation_resolver if config is not None else None)
        )
        resolved_schema = (
            operation_schema
            if operation_schema is not _UNSET
            else (config.operation_schema if config is not None else None)
        )

        input_model, bindings, accepts_var_keyword = _build_input_model(handler)
        try:
            parameters = input_model.model_json_schema(by_alias=True)
            check_finite_json(parameters)
        except Exception as exc:
            raise TypeError(
                f"Tool {resolved_name!r} cannot produce a JSON Schema: {exc}"
            ) from exc

        self._handler = handler
        self._input_model = input_model
        self._bindings = bindings
        self._accepts_var_keyword = accepts_var_keyword
        self._definition = LLMToolDefinition(
            name=resolved_name,
            description=resolved_description,
            parameters=parameters,
            strict=resolved_strict,
        )
        self._policy = _validate_policy(resolved_policy)
        self._operation_resolver = _validate_operation_resolver(resolved_resolver)
        self._operation_schema = _validate_operation_schema(resolved_schema)

    @property
    def definition(self) -> LLMToolDefinition:
        """Return a detached copy of the tool's LLM definition."""
        return self._definition.model_copy(deep=True)

    @property
    def policy(self) -> ToolPolicyLike | None:
        """Current policy bound to this tool instance, or None."""
        return self._policy

    @policy.setter
    def policy(self, value: ToolPolicyLike | None) -> None:
        self._policy = _validate_policy(value)

    @property
    def operation_resolver(self) -> ToolOperationResolver | None:
        """Optional operation resolver for permission evaluation."""
        return self._operation_resolver

    @property
    def operation_schema(self) -> dict[str, Any] | None:
        """Optional JSON Schema describing operations for policy editors."""
        if self._operation_schema is None:
            return None
        return copy.deepcopy(self._operation_schema)

    def prepare(self, call: LLMToolCall) -> PreparedToolCall:
        """Parse and validate call arguments once for both policy and execution."""
        if call.name != self._definition.name:
            raise ValueError(
                f"Tool call name {call.name!r} does not match tool "
                f"{self._definition.name!r}."
            )
        try:
            raw = parse_json_object(call.arguments)
            validated = self._input_model.model_validate(raw)
        except ValidationError as exc:
            return PreparedToolCall(
                call=call,
                tool_name=self._definition.name,
                error=_argument_error_result(
                    call, self._definition.name, _format_validation_error(exc)
                ),
                _tool=self,
            )
        except (TypeError, ValueError) as exc:
            return PreparedToolCall(
                call=call,
                tool_name=self._definition.name,
                error=_argument_error_result(call, self._definition.name, str(exc)),
                _tool=self,
            )

        kwargs: dict[str, Any] = {
            param_name: getattr(validated, field_name)
            for field_name, param_name in self._bindings
        }
        if self._accepts_var_keyword and validated.model_extra:
            kwargs.update(validated.model_extra)

        facts_args = validated.model_dump(mode="json", by_alias=True)
        check_finite_json(facts_args)
        return PreparedToolCall(
            call=call,
            tool_name=self._definition.name,
            arguments=facts_args,
            _tool=self,
            _payload=kwargs,
        )

    async def ainvoke_prepared(self, prepared: PreparedToolCall) -> LLMToolResult:
        """Execute this tool using an already-prepared call without re-validating."""
        if prepared._tool is not self:
            raise ValueError(
                "PreparedToolCall does not match this FunctionTool instance."
            )
        if prepared.error is not None:
            return prepared.error

        kwargs = dict(prepared._payload)
        try:
            result = self._handler(**kwargs)
            if inspect.isawaitable(result):
                result = await result
            content = _convert_return_value(result)
        except Exception as exc:  # noqa: BLE001
            return _execution_error_result(prepared.call, self._definition.name, exc)

        return LLMToolResult(
            call_id=prepared.call.call_id,
            name=self._definition.name,
            content=content,
            is_error=False,
        )

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        """Prepare and invoke this tool directly without policy evaluation."""
        prepared = self.prepare(call)
        if prepared.error is not None:
            return prepared.error
        return await self.ainvoke_prepared(prepared)


@overload
def tool[F: Callable[..., Any]](handler: F, /) -> F: ...


@overload
def tool[F: Callable[..., Any]](
    handler: None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    strict: bool | None = None,
    policy: ToolPolicyLike | None = None,
    operation_resolver: ToolOperationResolver | None = None,
    operation_schema: Mapping[str, Any] | None = None,
) -> Callable[[F], F]: ...


def tool[F: Callable[..., Any]](
    handler: F | None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    strict: bool | None = None,
    policy: ToolPolicyLike | None = None,
    operation_resolver: ToolOperationResolver | None = None,
    operation_schema: Mapping[str, Any] | None = None,
) -> F | Callable[[F], F]:
    """Attach optional tool metadata to a callable without wrapping or altering it."""
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("Tool name must be a non-empty string.")
    validated_policy = _validate_policy(policy)
    validated_resolver = _validate_operation_resolver(operation_resolver)
    validated_schema = _validate_operation_schema(operation_schema)

    def decorate(func: F) -> F:
        if not callable(func):
            raise TypeError("@tool can only decorate callables.")
        _check_supported_signature(func)
        config = _ToolDecoratorConfig(
            name=name,
            description=description,
            strict=strict,
            policy=validated_policy,
            operation_resolver=validated_resolver,
            operation_schema=validated_schema,
        )
        setattr(func, _TOOL_CONFIG_ATTR, config)
        return func

    return decorate(handler) if handler is not None else decorate


def as_tool(candidate: Tool | Callable[..., Any]) -> Tool:
    """Return a Tool unchanged or adapt a plain Python callable into a FunctionTool."""
    if isinstance(candidate, FunctionTool):
        return candidate
    if isinstance(candidate, Tool):
        return candidate
    if callable(candidate):
        return FunctionTool(candidate)
    raise TypeError(f"Expected a Tool or callable, got {type(candidate).__name__}.")


def prepare_tool_call(tool_obj: Tool, call: LLMToolCall) -> PreparedToolCall:
    """Prepare a tool call once for both permission evaluation and execution."""
    tool_name = tool_obj.definition.name
    if call.name != tool_name:
        raise ValueError(
            f"Tool call name {call.name!r} does not match tool {tool_name!r}."
        )
    prepare_fn = getattr(tool_obj, "prepare", None)
    if callable(prepare_fn):
        prepared = prepare_fn(call)
        if not isinstance(prepared, PreparedToolCall):
            raise TypeError("Tool.prepare() must return a PreparedToolCall.")
        if prepared._tool is not None and prepared._tool is not tool_obj:
            raise ValueError("PreparedToolCall is bound to a different Tool instance.")
        if prepared._tool is None:
            return PreparedToolCall(
                call=prepared.call,
                tool_name=prepared.tool_name,
                arguments=prepared.arguments,
                error=prepared.error,
                _tool=tool_obj,
                _payload=prepared._payload,
            )
        return prepared

    try:
        parsed = parse_json_object(call.arguments)
    except (TypeError, ValueError) as exc:
        return PreparedToolCall(
            call=call,
            tool_name=tool_name,
            error=_argument_error_result(call, tool_name, str(exc)),
            _tool=tool_obj,
        )
    return PreparedToolCall(
        call=call,
        tool_name=tool_name,
        arguments=parsed,
        _tool=tool_obj,
    )


def _normalize_operations(raw: Any) -> tuple[ToolOperation, ...]:
    if raw is None:
        return ()
    if isinstance(raw, ToolOperation):
        return (raw,)
    if isinstance(raw, (str, bytes, bytearray, Mapping)) or not isinstance(
        raw, Iterable
    ):
        raise TypeError(
            "operation_resolver must return a ToolOperation, an iterable of "
            "ToolOperation, or None."
        )
    operations: list[ToolOperation] = []
    for item in raw:
        if not isinstance(item, ToolOperation):
            raise TypeError(
                f"operation_resolver items must be ToolOperation, got "
                f"{type(item).__name__}."
            )
        operations.append(item)
    return tuple(operations)


async def evaluate_tool_policy(
    tool_obj: Tool,
    prepared: PreparedToolCall,
    *,
    context: Mapping[str, Any] | None = None,
) -> ToolDecision:
    """Evaluate a tool's bound policy against prepared call facts and optional operations."""
    if prepared._tool is not tool_obj:
        raise ValueError("PreparedToolCall does not match the given Tool instance.")
    if prepared.error is not None or prepared.arguments is None:
        raise ValueError(
            "Cannot evaluate policy for a PreparedToolCall with argument errors."
        )

    context_facts: dict[str, JsonValue] = (
        clone_json_mapping(context) if context is not None else {}
    )
    policy = getattr(tool_obj, "policy", None)
    if policy is None:
        return ToolDecision(action="allow")
    if not callable(policy):
        raise TypeError("Tool policy must be callable or None.")

    resolver = getattr(tool_obj, "operation_resolver", None)
    operations: tuple[ToolOperation, ...] = ()
    if resolver is not None:
        if not callable(resolver):
            raise TypeError("operation_resolver must be callable or None.")
        raw_ops = resolver(clone_json_value(prepared.arguments))
        if inspect.isawaitable(raw_ops):
            raw_ops = await raw_ops
        operations = _normalize_operations(raw_ops)

    tool_facts = tool_obj.definition.model_dump(mode="json")

    async def _eval_one(operation: ToolOperation | None) -> ToolDecision:
        facts: dict[str, Any] = {
            "tool": clone_json_value(tool_facts),
            "args": clone_json_value(prepared.arguments),
            "context": clone_json_value(context_facts),
        }
        if operation is not None:
            facts["operation"] = operation.model_dump(mode="json")
        result = policy(facts)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, ToolDecision):
            raise TypeError(
                f"Tool policy must return ToolDecision, got {type(result).__name__}."
            )
        return result

    if not operations:
        return await _eval_one(None)

    decisions: list[ToolDecision] = []
    for operation in operations:
        decisions.append(await _eval_one(operation))
    return combine_decisions(decisions)


async def execute_tool_call(
    tool_obj: Tool, prepared: PreparedToolCall
) -> LLMToolResult:
    """Execute a prepared tool call, reusing the exact prepared arguments."""
    if prepared._tool is not tool_obj:
        raise ValueError("PreparedToolCall does not match the given Tool instance.")
    if prepared.error is not None:
        return prepared.error
    invoke_prepared = getattr(tool_obj, "ainvoke_prepared", None)
    if callable(invoke_prepared):
        return await invoke_prepared(prepared)
    return await tool_obj.ainvoke(prepared.call)
