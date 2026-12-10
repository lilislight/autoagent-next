"""Unified Tool contract, local FunctionTool adapter, decorator, and composition helpers."""

from __future__ import annotations

import copy
import functools
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import (
    Annotated,
    Any,
    Protocol,
    get_args,
    get_origin,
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
    project_policy_fact,
    validate_against_json_schema,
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


class PreparedToolCall:
    """Single-preparation result reused across policy evaluation and execution."""

    __slots__ = (
        "_arguments",
        "_custom_prepare",
        "_payload",
        "_project",
        "_tool",
        "call",
        "error",
        "tool_name",
    )

    def __init__(
        self,
        call: LLMToolCall,
        tool_name: str,
        arguments: dict[str, JsonValue] | None = None,
        error: LLMToolResult | None = None,
        *,
        _tool: Any = None,
        _payload: Any = None,
        _custom_prepare: bool = False,
        _project: Callable[[], dict[str, JsonValue]] | None = None,
    ) -> None:
        self.call = call
        self.tool_name = tool_name
        self.error = error
        self._arguments = arguments
        self._tool = _tool
        self._payload = _payload
        self._custom_prepare = _custom_prepare
        self._project = _project

    @property
    def is_valid(self) -> bool:
        return self.error is None

    @property
    def arguments(self) -> dict[str, JsonValue] | None:
        """Return JSON-compatible policy arguments, projecting lazily on first access."""
        if self.error is not None:
            return None
        if self._arguments is None and self._project is not None:
            self._arguments = self._project()
        return self._arguments

    def __repr__(self) -> str:
        return (
            f"PreparedToolCall(call_id={self.call.call_id!r}, "
            f"tool_name={self.tool_name!r}, is_valid={self.is_valid!r})"
        )


def _check_callable_or_none(value: Any, label: str) -> Any:
    if value is not None and not callable(value):
        raise TypeError(f"{label} must be callable or None.")
    return value


def _clone_optional_schema(schema: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if schema is None:
        return None
    if not isinstance(schema, Mapping):
        raise TypeError("operation_schema must be a JSON-compatible mapping or None.")
    return clone_json_mapping(schema)


def _error_result(call: LLMToolCall, tool_name: str, text: str) -> LLMToolResult:
    return LLMToolResult(
        call_id=call.call_id,
        name=tool_name,
        content=(TextContent(text=text),),
        is_error=True,
    )


def _format_validation_error(error: ValidationError) -> str:
    details = error.errors(
        include_url=False, include_input=False, include_context=False
    )
    return "; ".join(
        f"{'.'.join(str(p) for p in item['loc']) or 'arguments'}: {item['msg']}"
        for item in details
    )


def _convert_return_value(value: Any) -> tuple[LLMContent, ...]:
    if isinstance(value, str):
        return (TextContent(text=value),)
    if isinstance(value, _CONTENT_TYPES):
        return (value,)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) == 0:
            return (TextContent(text="[]"),)
        if any(isinstance(item, _CONTENT_TYPES) for item in value):
            return tuple(
                item
                if isinstance(item, _CONTENT_TYPES)
                else TextContent(
                    text=item if isinstance(item, str) else encode_json_text(item)
                )
                for item in value
            )
    return (TextContent(text=encode_json_text(value)),)


def _resolve_callable_source(handler: Callable[..., Any]) -> Callable[..., Any]:
    if isinstance(handler, functools.partial):
        return _resolve_callable_source(handler.func)
    return (
        handler
        if inspect.isfunction(handler) or inspect.ismethod(handler)
        else handler.__call__
    )


def _resolve_param_type_hints(source: Callable[..., Any]) -> dict[str, Any]:
    raw = getattr(source, "__annotations__", None)
    if not raw:
        return {}
    param_annotations = {k: v for k, v in raw.items() if k != "return"}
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
    for param in signature.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            raise TypeError(
                f"Tool parameter {param.name!r} uses unsupported kind "
                f"{param.kind.name}; only named parameters are supported."
            )
    return signature


def _has_explicit_input_alias(annotation: Any) -> bool:
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        if any(
            isinstance(m, FieldInfo)
            and (m.alias is not None or m.validation_alias is not None)
            for m in args[1:]
        ):
            return True
        current = args[0]
    return False


def _build_input_model(
    handler: Callable[..., Any],
) -> tuple[type[BaseModel], tuple[tuple[str, str], ...]]:
    source = _resolve_callable_source(handler)
    signature = _check_supported_signature(handler)
    try:
        hints = _resolve_param_type_hints(source)
    except Exception as exc:
        raise TypeError(f"Tool annotations cannot be resolved: {exc}") from exc

    fields: dict[str, Any] = {}
    bindings: list[tuple[str, str]] = []
    accepts_var_keyword = False
    var_keyword_annotation: Any = Any
    taken = set(signature.parameters) | _RESERVED_MODEL_NAMES
    counter = 0

    for param in signature.parameters.values():
        ann = hints.get(param.name, param.annotation)
        annotation = Any if ann is inspect.Parameter.empty else ann
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            accepts_var_keyword = True
            var_keyword_annotation = annotation
            continue

        needs_internal = (
            param.name.startswith("_") or param.name in _RESERVED_MODEL_NAMES
        )
        if needs_internal:
            while (field_name := f"autoagent_arg_{counter}") in taken:
                counter += 1
            counter += 1
            taken.add(field_name)
        else:
            field_name = param.name

        has_alias = _has_explicit_input_alias(annotation)
        if isinstance(param.default, FieldInfo):
            info = copy.copy(param.default)
            if (
                needs_internal
                and not has_alias
                and info.alias is None
                and info.validation_alias is None
            ):
                info.alias = param.name
            fields[field_name] = (annotation, info)
        else:
            default = ... if param.default is inspect.Parameter.empty else param.default
            fields[field_name] = (
                (annotation, Field(default=default, alias=param.name))
                if needs_internal and not has_alias
                else (annotation, default)
            )
        bindings.append((field_name, param.name))

    if accepts_var_keyword and var_keyword_annotation is not Any:
        fields["__pydantic_extra__"] = (dict[str, var_keyword_annotation], ...)

    model = create_model(
        "ToolArguments",
        __module__=getattr(source, "__module__", __name__),
        __config__=ConfigDict(
            extra="allow" if accepts_var_keyword else "forbid",
            allow_inf_nan=False,
        ),
        **fields,
    )
    return model, tuple(bindings)


def _default_callable_name(handler: Callable[..., Any]) -> str:
    if isinstance(handler, functools.partial):
        return _default_callable_name(handler.func)
    name = getattr(handler, "__name__", None)
    return name if isinstance(name, str) and name else type(handler).__name__


def _pick(override: Any, config_val: Any, fallback: Any = None) -> Any:
    return (
        override
        if override is not _UNSET
        else (config_val if config_val is not None else fallback)
    )


def _assert_prepared_matches(
    tool_obj: Tool, prepared: PreparedToolCall, tool_name: str
) -> None:
    if prepared._tool is not tool_obj or prepared.tool_name != tool_name:
        raise ValueError("PreparedToolCall does not match the given Tool instance.")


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

        cfg: _ToolDecoratorConfig | None = getattr(handler, _TOOL_CONFIG_ATTR, None)
        resolved_name = _pick(
            name, cfg.name if cfg else None, _default_callable_name(handler)
        )
        if not isinstance(resolved_name, str) or not resolved_name.strip():
            raise ValueError("Tool name must be a non-empty string.")

        input_model, bindings = _build_input_model(handler)
        try:
            parameters = input_model.model_json_schema(by_alias=True, mode="validation")
            check_finite_json(parameters)
        except Exception as exc:
            raise TypeError(
                f"Tool {resolved_name!r} cannot produce a JSON Schema: {exc}"
            ) from exc

        self._handler = handler
        self._input_model = input_model
        self._bindings = bindings
        self._named_params = frozenset(param_name for _, param_name in bindings)
        self._definition = LLMToolDefinition(
            name=resolved_name,
            description=_pick(
                description, cfg.description if cfg else None, inspect.getdoc(handler)
            ),
            parameters=parameters,
            strict=_pick(strict, cfg.strict if cfg else None),
        )
        self._policy = _check_callable_or_none(
            _pick(policy, cfg.policy if cfg else None), "Tool policy"
        )
        self._operation_resolver = _check_callable_or_none(
            _pick(operation_resolver, cfg.operation_resolver if cfg else None),
            "operation_resolver",
        )
        self._operation_schema = _clone_optional_schema(
            _pick(operation_schema, cfg.operation_schema if cfg else None)
        )

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition.model_copy(deep=True)

    @property
    def policy(self) -> ToolPolicyLike | None:
        return self._policy

    @policy.setter
    def policy(self, value: ToolPolicyLike | None) -> None:
        self._policy = _check_callable_or_none(value, "Tool policy")

    @property
    def operation_resolver(self) -> ToolOperationResolver | None:
        return self._operation_resolver

    @property
    def operation_schema(self) -> dict[str, Any] | None:
        return (
            copy.deepcopy(self._operation_schema)
            if self._operation_schema is not None
            else None
        )

    def _validate_call(
        self, call: LLMToolCall
    ) -> tuple[BaseModel, dict[str, Any]] | LLMToolResult:
        if call.name != self._definition.name:
            raise ValueError(
                f"Tool call name {call.name!r} does not match tool {self._definition.name!r}."
            )
        try:
            validated = self._input_model.model_validate(
                parse_json_object(call.arguments)
            )
        except ValidationError as exc:
            return _error_result(
                call,
                self._definition.name,
                f"Invalid tool arguments: {_format_validation_error(exc)}",
            )
        except (TypeError, ValueError) as exc:
            return _error_result(
                call, self._definition.name, f"Invalid tool arguments: {exc}"
            )

        kwargs = {
            param_name: getattr(validated, field_name)
            for field_name, param_name in self._bindings
        }
        if validated.model_extra:
            conflicts = sorted(
                k for k in validated.model_extra if k in self._named_params
            )
            if conflicts:
                return _error_result(
                    call,
                    self._definition.name,
                    "Invalid tool arguments: Extra keyword argument(s) conflict with "
                    f"named parameter(s): {', '.join(conflicts)}",
                )
            kwargs.update(validated.model_extra)
        return validated, kwargs

    async def _execute_kwargs(
        self, call: LLMToolCall, kwargs: Mapping[str, Any]
    ) -> LLMToolResult:
        try:
            result = self._handler(**dict(kwargs))
            if inspect.isawaitable(result):
                result = await result
            content = _convert_return_value(result)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc).strip()
            suffix = f": {detail}" if detail else ""
            return _error_result(
                call,
                self._definition.name,
                f"Tool execution failed ({type(exc).__name__}){suffix}",
            )
        return LLMToolResult(
            call_id=call.call_id,
            name=self._definition.name,
            content=content,
            is_error=False,
        )

    def prepare(self, call: LLMToolCall) -> PreparedToolCall:
        """Validate arguments once; project JSON policy facts lazily when needed."""
        result = self._validate_call(call)
        if isinstance(result, LLMToolResult):
            return PreparedToolCall(
                call,
                self._definition.name,
                error=result,
                _tool=self,
                _custom_prepare=True,
            )
        validated, kwargs = result
        return PreparedToolCall(
            call,
            self._definition.name,
            _tool=self,
            _payload=kwargs,
            _custom_prepare=True,
            _project=lambda: project_policy_fact(validated),
        )

    async def ainvoke_prepared(self, prepared: PreparedToolCall) -> LLMToolResult:
        """Execute an already-prepared call without re-validating."""
        _assert_prepared_matches(self, prepared, self._definition.name)
        if prepared.error is not None:
            return prepared.error
        return await self._execute_kwargs(prepared.call, prepared._payload)

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        """Validate and invoke directly without policy fact projection."""
        result = self._validate_call(call)
        if isinstance(result, LLMToolResult):
            return result
        _, kwargs = result
        return await self._execute_kwargs(call, kwargs)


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
    config = _ToolDecoratorConfig(
        name=name,
        description=description,
        strict=strict,
        policy=_check_callable_or_none(policy, "Tool policy"),
        operation_resolver=_check_callable_or_none(
            operation_resolver, "operation_resolver"
        ),
        operation_schema=_clone_optional_schema(operation_schema),
    )

    def decorate(func: F) -> F:
        if not callable(func):
            raise TypeError("@tool can only decorate callables.")
        _check_supported_signature(func)
        setattr(func, _TOOL_CONFIG_ATTR, config)
        return func

    return decorate(handler) if handler is not None else decorate


def as_tool(candidate: Tool | Callable[..., Any]) -> Tool:
    """Return a Tool unchanged or adapt a plain Python callable into a FunctionTool."""
    if isinstance(candidate, Tool):
        return candidate
    if callable(candidate):
        return FunctionTool(candidate)
    raise TypeError(f"Expected a Tool or callable, got {type(candidate).__name__}.")


def prepare_tool_call(tool_obj: Tool, call: LLMToolCall) -> PreparedToolCall:
    """Prepare a tool call once for both permission evaluation and execution."""
    if isinstance(tool_obj, FunctionTool):
        return tool_obj.prepare(call)
    definition = tool_obj.definition
    tool_name = definition.name
    if call.name != tool_name:
        raise ValueError(
            f"Tool call name {call.name!r} does not match tool {tool_name!r}."
        )

    prepare_fn = getattr(tool_obj, "prepare", None)
    if callable(prepare_fn):
        if not callable(getattr(tool_obj, "ainvoke_prepared", None)):
            raise TypeError(
                f"Tool {tool_name!r} implements prepare() without a paired "
                "ainvoke_prepared() method."
            )
        prepared = prepare_fn(call)
        if not isinstance(prepared, PreparedToolCall):
            raise TypeError("Tool.prepare() must return a PreparedToolCall.")
        if prepared.tool_name != tool_name or prepared.call != call:
            raise ValueError(
                "PreparedToolCall identity does not match the incoming tool call."
            )
        if prepared._tool is not None and prepared._tool is not tool_obj:
            raise ValueError("PreparedToolCall is bound to a different Tool instance.")
        if prepared.error is not None:
            if (
                not isinstance(prepared.error, LLMToolResult)
                or not prepared.error.is_error
                or prepared.error.call_id != call.call_id
            ):
                raise ValueError(
                    "PreparedToolCall.error must be an is_error LLMToolResult for call_id."
                )
            return PreparedToolCall(
                call,
                tool_name,
                error=prepared.error,
                _tool=tool_obj,
                _custom_prepare=True,
            )
        if prepared.arguments is None:
            raise ValueError(
                "Valid PreparedToolCall must provide JSON-compatible arguments."
            )
        return PreparedToolCall(
            call,
            tool_name,
            arguments=clone_json_mapping(prepared.arguments),
            _tool=tool_obj,
            _payload=prepared._payload,
            _custom_prepare=True,
        )

    try:
        parsed = parse_json_object(call.arguments)
    except (TypeError, ValueError) as exc:
        return PreparedToolCall(
            call,
            tool_name,
            error=_error_result(call, tool_name, f"Invalid tool arguments: {exc}"),
            _tool=tool_obj,
        )

    schema_error = validate_against_json_schema(
        parsed, definition.parameters, tool_name=tool_name
    )
    if schema_error is not None:
        return PreparedToolCall(
            call,
            tool_name,
            error=_error_result(
                call, tool_name, f"Invalid tool arguments: {schema_error}"
            ),
            _tool=tool_obj,
        )
    return PreparedToolCall(call, tool_name, arguments=parsed, _tool=tool_obj)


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
    operations = tuple(raw)
    for item in operations:
        if not isinstance(item, ToolOperation):
            raise TypeError(
                f"operation_resolver items must be ToolOperation, got {type(item).__name__}."
            )
    return operations


async def evaluate_tool_policy(
    tool_obj: Tool,
    prepared: PreparedToolCall,
    *,
    context: Mapping[str, Any] | None = None,
) -> ToolDecision:
    """Evaluate a tool's bound policy against prepared call facts and optional operations."""
    definition = tool_obj.definition
    _assert_prepared_matches(tool_obj, prepared, definition.name)
    if prepared.error is not None:
        raise ValueError(
            "Cannot evaluate policy for a PreparedToolCall with argument errors."
        )

    context_facts = clone_json_mapping(context) if context is not None else {}
    policy = _check_callable_or_none(getattr(tool_obj, "policy", None), "Tool policy")
    if policy is None:
        return ToolDecision(action="allow")

    args = prepared.arguments
    if args is None:
        raise ValueError(
            "Cannot evaluate policy for a PreparedToolCall without arguments."
        )

    resolver = _check_callable_or_none(
        getattr(tool_obj, "operation_resolver", None), "operation_resolver"
    )
    operations: tuple[ToolOperation, ...] = ()
    if resolver is not None:
        raw_ops = resolver(clone_json_value(args))
        if inspect.isawaitable(raw_ops):
            raw_ops = await raw_ops
        operations = _normalize_operations(raw_ops)

    tool_facts = definition.model_dump(mode="json")
    shared = len(operations) > 1

    async def _eval_one(operation: ToolOperation | None) -> ToolDecision:
        facts: dict[str, Any] = {
            "tool": clone_json_value(tool_facts) if shared else tool_facts,
            "args": clone_json_value(args),
            "context": clone_json_value(context_facts) if shared else context_facts,
        }
        if operation is not None:
            facts["operation"] = clone_json_value(operation.model_dump(mode="json"))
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
    return combine_decisions([await _eval_one(op) for op in operations])


async def execute_tool_call(
    tool_obj: Tool, prepared: PreparedToolCall
) -> LLMToolResult:
    """Execute a prepared tool call, reusing the exact prepared arguments."""
    _assert_prepared_matches(tool_obj, prepared, tool_obj.definition.name)
    if prepared.error is not None:
        return prepared.error
    if prepared._custom_prepare:
        invoke_prepared = getattr(tool_obj, "ainvoke_prepared", None)
        if not callable(invoke_prepared):
            raise TypeError(
                f"Tool {tool_obj.definition.name!r} does not implement "
                "ainvoke_prepared() for a custom-prepared call."
            )
        return await invoke_prepared(prepared)
    return await tool_obj.ainvoke(prepared.call)
