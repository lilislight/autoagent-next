"""Unified Tool contract, local FunctionTool adapter, decorator, and composition helpers."""

from __future__ import annotations

import copy
import functools
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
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
    TypeAdapter,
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
    input_field_key,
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
    _custom_prepare: bool = field(default=False, repr=False, compare=False)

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


def _has_explicit_input_alias(annotation: Any) -> bool:
    """Return True if Annotated metadata already declares an input alias."""
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        for meta in args[1:]:
            if isinstance(meta, FieldInfo) and (
                meta.alias is not None or meta.validation_alias is not None
            ):
                return True
        current = args[0]
    return False


def _build_input_model(
    handler: Callable[..., Any],
) -> tuple[
    type[BaseModel],
    tuple[tuple[str, str], ...],
    bool,
    TypeAdapter[dict[str, Any]] | None,
]:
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
    taken_names = set(signature.parameters.keys()) | _RESERVED_MODEL_NAMES
    internal_counter = 0

    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            accepts_var_keyword = True
            ann = hints.get(parameter.name, parameter.annotation)
            var_keyword_annotation = Any if ann is inspect.Parameter.empty else ann
            continue

        annotation = hints.get(parameter.name, parameter.annotation)
        if annotation is inspect.Parameter.empty:
            annotation = Any

        needs_internal = (
            parameter.name.startswith("_") or parameter.name in _RESERVED_MODEL_NAMES
        )
        if needs_internal:
            field_name = f"autoagent_arg_{internal_counter}"
            while field_name in taken_names:
                internal_counter += 1
                field_name = f"autoagent_arg_{internal_counter}"
            internal_counter += 1
            taken_names.add(field_name)
        else:
            field_name = parameter.name

        has_annotated_alias = _has_explicit_input_alias(annotation)
        if isinstance(parameter.default, FieldInfo):
            field_info = copy.copy(parameter.default)
            if (
                needs_internal
                and not has_annotated_alias
                and field_info.alias is None
                and field_info.validation_alias is None
            ):
                field_info.alias = parameter.name
            fields[field_name] = (annotation, field_info)
        else:
            default = (
                ...
                if parameter.default is inspect.Parameter.empty
                else parameter.default
            )
            if needs_internal and not has_annotated_alias:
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
    extra_adapter: TypeAdapter[dict[str, Any]] | None = None
    if accepts_var_keyword and var_keyword_annotation is not Any:
        extra_adapter = TypeAdapter(dict[str, var_keyword_annotation])
    return model, tuple(bindings), accepts_var_keyword, extra_adapter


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

        input_model, bindings, accepts_var_keyword, extra_adapter = _build_input_model(
            handler
        )
        try:
            parameters = input_model.model_json_schema(by_alias=True, mode="validation")
            if extra_adapter is not None:
                extra_schema = extra_adapter.json_schema(mode="validation")
                if "additionalProperties" in extra_schema:
                    parameters["additionalProperties"] = extra_schema[
                        "additionalProperties"
                    ]
                extra_defs = extra_schema.get("$defs")
                if isinstance(extra_defs, dict) and extra_defs:
                    parameters.setdefault("$defs", {}).update(extra_defs)
            check_finite_json(parameters)
        except Exception as exc:
            raise TypeError(
                f"Tool {resolved_name!r} cannot produce a JSON Schema: {exc}"
            ) from exc

        self._handler = handler
        self._input_model = input_model
        self._bindings = bindings
        self._named_params = frozenset(param_name for _, param_name in bindings)
        self._fact_bindings = tuple(
            (
                input_field_key(param_name, input_model.model_fields[field_name]),
                param_name,
            )
            for field_name, param_name in bindings
        )
        self._accepts_var_keyword = accepts_var_keyword
        self._extra_adapter = extra_adapter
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

    def _validate_call(
        self, call: LLMToolCall
    ) -> tuple[dict[str, Any], dict[str, Any]] | LLMToolResult:
        """Parse and validate call arguments once, returning (kwargs, extras) or error."""
        if call.name != self._definition.name:
            raise ValueError(
                f"Tool call name {call.name!r} does not match tool "
                f"{self._definition.name!r}."
            )
        try:
            raw = parse_json_object(call.arguments)
            validated = self._input_model.model_validate(raw)
        except ValidationError as exc:
            return _argument_error_result(
                call, self._definition.name, _format_validation_error(exc)
            )
        except (TypeError, ValueError) as exc:
            return _argument_error_result(call, self._definition.name, str(exc))

        kwargs: dict[str, Any] = {
            param_name: getattr(validated, field_name)
            for field_name, param_name in self._bindings
        }
        extras: dict[str, Any] = {}
        if self._accepts_var_keyword and validated.model_extra:
            conflicts = sorted(
                key for key in validated.model_extra if key in self._named_params
            )
            if conflicts:
                return _argument_error_result(
                    call,
                    self._definition.name,
                    "Extra keyword argument(s) conflict with named parameter(s): "
                    + ", ".join(conflicts),
                )
            if self._extra_adapter is not None:
                try:
                    extras = self._extra_adapter.validate_python(validated.model_extra)
                except ValidationError as exc:
                    return _argument_error_result(
                        call, self._definition.name, _format_validation_error(exc)
                    )
            else:
                extras = dict(validated.model_extra)
            kwargs.update(extras)

        return kwargs, extras

    def _project_facts(
        self, kwargs: Mapping[str, Any], extras: Mapping[str, Any]
    ) -> dict[str, JsonValue]:
        facts_args: dict[str, JsonValue] = {}
        for fact_key, param_name in self._fact_bindings:
            if fact_key in facts_args:
                raise ValueError(
                    f"Duplicate policy fact argument key {fact_key!r} on tool "
                    f"{self._definition.name!r}."
                )
            facts_args[fact_key] = project_policy_fact(kwargs[param_name])
        for extra_key, extra_val in extras.items():
            if extra_key in facts_args:
                raise ValueError(
                    f"Extra argument key {extra_key!r} conflicts with projected "
                    f"policy fact key on tool {self._definition.name!r}."
                )
            facts_args[extra_key] = project_policy_fact(extra_val)
        return facts_args

    async def _execute_kwargs(
        self, call: LLMToolCall, kwargs: Mapping[str, Any]
    ) -> LLMToolResult:
        try:
            result = self._handler(**dict(kwargs))
            if inspect.isawaitable(result):
                result = await result
            content = _convert_return_value(result)
        except Exception as exc:  # noqa: BLE001
            return _execution_error_result(call, self._definition.name, exc)

        return LLMToolResult(
            call_id=call.call_id,
            name=self._definition.name,
            content=content,
            is_error=False,
        )

    def prepare(self, call: LLMToolCall) -> PreparedToolCall:
        """Parse and validate call arguments once for both policy and execution."""
        validated = self._validate_call(call)
        if isinstance(validated, LLMToolResult):
            return PreparedToolCall(
                call=call,
                tool_name=self._definition.name,
                error=validated,
                _tool=self,
                _custom_prepare=True,
            )
        kwargs, extras = validated
        facts_args = self._project_facts(kwargs, extras)
        return PreparedToolCall(
            call=call,
            tool_name=self._definition.name,
            arguments=facts_args,
            _tool=self,
            _payload=kwargs,
            _custom_prepare=True,
        )

    async def ainvoke_prepared(self, prepared: PreparedToolCall) -> LLMToolResult:
        """Execute this tool using an already-prepared call without re-validating."""
        if prepared._tool is not self or prepared.tool_name != self._definition.name:
            raise ValueError(
                "PreparedToolCall does not match this FunctionTool instance."
            )
        if prepared.error is not None:
            return prepared.error
        return await self._execute_kwargs(prepared.call, prepared._payload)

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        """Validate and invoke this tool directly without policy fact projection."""
        validated = self._validate_call(call)
        if isinstance(validated, LLMToolResult):
            return validated
        kwargs, _ = validated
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
    if isinstance(tool_obj, FunctionTool):
        return tool_obj.prepare(call)
    definition = tool_obj.definition
    tool_name = definition.name
    if call.name != tool_name:
        raise ValueError(
            f"Tool call name {call.name!r} does not match tool {tool_name!r}."
        )
    prepare_fn = getattr(tool_obj, "prepare", None)
    invoke_prepared_fn = getattr(tool_obj, "ainvoke_prepared", None)
    if callable(prepare_fn):
        if not callable(invoke_prepared_fn):
            raise TypeError(
                f"Tool {tool_name!r} implements prepare() without a paired "
                "ainvoke_prepared() method."
            )
        prepared = prepare_fn(call)
        if not isinstance(prepared, PreparedToolCall):
            raise TypeError("Tool.prepare() must return a PreparedToolCall.")
        if prepared.tool_name != tool_name:
            raise ValueError(
                f"PreparedToolCall tool_name {prepared.tool_name!r} does not match "
                f"tool {tool_name!r}."
            )
        if prepared.call != call:
            raise ValueError(
                "PreparedToolCall call identity does not match the incoming call."
            )
        if prepared._tool is not None and prepared._tool is not tool_obj:
            raise ValueError("PreparedToolCall is bound to a different Tool instance.")
        if prepared.error is not None:
            if not isinstance(prepared.error, LLMToolResult):
                raise TypeError("PreparedToolCall.error must be an LLMToolResult.")
            if not prepared.error.is_error:
                raise ValueError("PreparedToolCall.error must have is_error=True.")
            if prepared.error.call_id != call.call_id:
                raise ValueError(
                    "PreparedToolCall.error call_id does not match the incoming call."
                )
            return PreparedToolCall(
                call=call,
                tool_name=tool_name,
                error=prepared.error,
                _tool=tool_obj,
                _custom_prepare=True,
            )
        if prepared.arguments is None:
            raise ValueError(
                "Valid PreparedToolCall must provide JSON-compatible arguments."
            )
        return PreparedToolCall(
            call=call,
            tool_name=tool_name,
            arguments=clone_json_mapping(prepared.arguments),
            _tool=tool_obj,
            _payload=prepared._payload,
            _custom_prepare=True,
        )

    try:
        parsed = parse_json_object(call.arguments)
    except (TypeError, ValueError) as exc:
        return PreparedToolCall(
            call=call,
            tool_name=tool_name,
            error=_argument_error_result(call, tool_name, str(exc)),
            _tool=tool_obj,
            _custom_prepare=False,
        )

    schema_error = validate_against_json_schema(
        parsed, definition.parameters, tool_name=tool_name
    )
    if schema_error is not None:
        return PreparedToolCall(
            call=call,
            tool_name=tool_name,
            error=_argument_error_result(call, tool_name, schema_error),
            _tool=tool_obj,
            _custom_prepare=False,
        )

    return PreparedToolCall(
        call=call,
        tool_name=tool_name,
        arguments=parsed,
        _tool=tool_obj,
        _custom_prepare=False,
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
    definition = tool_obj.definition
    if prepared._tool is not tool_obj or prepared.tool_name != definition.name:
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

    tool_facts = definition.model_dump(mode="json")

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
    if prepared._tool is not tool_obj or prepared.tool_name != tool_obj.definition.name:
        raise ValueError("PreparedToolCall does not match the given Tool instance.")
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
