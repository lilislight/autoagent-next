"""Validate typed business values and restore them from JSON records."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    NotRequired,
    Required,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import (
    BaseModel,
    Discriminator,
    PydanticUserError,
    RootModel,
    TypeAdapter,
    ValidationError,
)
from pydantic import (
    JsonValue as PydanticJsonValue,
)
from pydantic.fields import FieldInfo
from typing_extensions import is_typeddict

from .errors import ContractError
from .values import (
    JsonValue,
    _FrozenList,
    _FrozenModel,
    deserialize_value,
    freeze,
    materialize,
    model_values,
    typed_record,
)

UNSET = object()
_SCALAR_TYPES = {type(None), bool, int, float, str}
_JSON_TYPES = _SCALAR_TYPES | {list, dict}


@dataclass(frozen=True, slots=True)
class ValueContract:
    """A trusted annotation that validates and restores one business value."""

    annotation: Any
    _adapter: TypeAdapter[Any] | None = field(init=False, repr=False, compare=False)
    _models: frozenset[type[BaseModel]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        annotation = type(None) if self.annotation is None else self.annotation
        object.__setattr__(self, "annotation", annotation)
        models = _check_annotation(annotation)
        try:
            adapter = (
                None
                if annotation is Any
                or annotation is JsonValue
                or annotation is PydanticJsonValue
                else TypeAdapter(annotation)
            )
        except (PydanticUserError, TypeError) as exc:
            raise ContractError(
                f"Unsupported workflow value annotation {annotation!r}: {exc}"
            ) from exc
        if adapter is not None:
            _check_schema(adapter.core_schema)
        object.__setattr__(self, "_adapter", adapter)
        object.__setattr__(self, "_models", models)

    def validate(self, value: Any) -> Any:
        """Validate and return a detached Python business value."""
        return materialize(self.capture_hook_value(value))

    def capture(self, value: Any) -> Any:
        """Validate and take an immutable snapshot of an operator value."""
        if self._adapter is None:
            return freeze(value)
        if isinstance(value, _FrozenModel) and value._model_type is self.annotation:
            return value
        try:
            if self._models and type(value) not in _SCALAR_TYPES:
                value = _validation_input(value, self._models, set())
            if self._models and type(value) is self.annotation:
                # A concrete DTO instance was checked against this same
                # annotation while preparing its Python fields.
                validated = value
            else:
                validated = self._adapter.validate_python(
                    value, strict=True, by_alias=True, by_name=True
                )
            return freeze(validated, typed=bool(self._models))
        except ValidationError as exc:
            raise _validation_error(self.annotation, exc) from None

    def capture_hook_value(self, value: Any) -> Any:
        """Capture a hook value that may embed read-only input views."""
        if (
            self._adapter is not None
            and not self._models
            and type(value) not in _SCALAR_TYPES
        ):
            value = _validation_input(value, self._models, set())
        return self.capture(value)

    def materialize(self, value: Any) -> Any:
        """Return a fresh business value from its snapshot."""
        return materialize(value)

    def serialize(self, value: Any) -> JsonValue:
        """Encode a value as detached JSON data with canonical field names."""
        return typed_record(self.capture_hook_value(value))

    def deserialize(self, record: JsonValue) -> Any:
        """Validate a JSON record and restore business types from this contract."""
        if self._adapter is None:
            return deserialize_value(record)
        return materialize(self._restore_snapshot(record))

    def _restore_snapshot(self, record: JsonValue) -> Any:
        """Restore an owned value from a canonical record."""
        data = deserialize_value(record)
        if self._adapter is None:
            return freeze(data)
        try:
            decoded = self._adapter.validate_python(
                data, strict=True, by_alias=False, by_name=True
            )
        except ValidationError as exc:
            raise _validation_error(self.annotation, exc) from None
        return freeze(decoded, typed=bool(self._models))


def _validation_error(annotation: Any, exc: ValidationError) -> ContractError:
    details = exc.errors(include_url=False, include_context=False, include_input=False)
    return ContractError(f"Value does not satisfy {annotation!r}: {details}")


def _check_annotation(annotation: Any) -> frozenset[type[BaseModel]]:
    models: set[type[BaseModel]] = set()
    visited: set[type] = set()
    untyped = False

    def shapes(value: Any, *, tagged: bool = False) -> set[type]:
        nonlocal untyped
        origin = get_origin(value)
        args = get_args(value)
        if value is Any or value is JsonValue or value is PydanticJsonValue:
            untyped = untyped or value is Any
            return _JSON_TYPES
        if value is None or value is type(None):
            return {type(None)}
        if isinstance(value, type) and value in _SCALAR_TYPES:
            return {value}
        if origin is Annotated:
            for metadata in args[1:]:
                if isinstance(metadata, (FieldInfo, Discriminator)):
                    tagged = _field_tag(metadata.discriminator) or tagged
            return shapes(args[0], tagged=tagged)
        if origin in (Required, NotRequired):
            return shapes(args[0], tagged=tagged)
        if origin is Literal:
            kinds = {type(item) for item in args}
            if kinds <= _SCALAR_TYPES:
                for item in args:
                    freeze(item)
                return kinds
        if origin in (Union, UnionType):
            result: set[type] = set()
            for member in args:
                member_shapes = shapes(member)
                if not tagged and result & member_shapes & {list, dict}:
                    raise ContractError(
                        "Union alternatives with the same JSON container shape require a field discriminator."
                    )
                result.update(member_shapes)
            return result
        if (origin or value) in (list, dict):
            kind = origin or value
            if kind is dict and args and args[0] is not str:
                raise ContractError(
                    "Workflow dictionary contracts require string keys."
                )
            if not args:
                untyped = True
            else:
                shapes(args[-1])
            return {kind}
        if isinstance(value, type) and issubclass(value, BaseModel):
            if value not in visited:
                visited.add(value)
                models.add(value)
                _check_model(value)
                for info in value.model_fields.values():
                    shapes(info.annotation, tagged=_field_tag(info.discriminator))
            return {dict}
        if is_typeddict(value):
            if value not in visited:
                visited.add(value)
                for item in get_type_hints(value, include_extras=True).values():
                    shapes(item)
            return {dict}
        raise ContractError(f"Unsupported workflow value annotation {value!r}.")

    shapes(annotation)
    if models and untyped:
        raise ContractError(
            "Use JsonValue instead of Any in a contract that contains DTO models."
        )
    return frozenset(models)


def _field_tag(discriminator: Any) -> bool:
    if isinstance(discriminator, Discriminator):
        discriminator = discriminator.discriminator
    if discriminator is not None and (
        not isinstance(discriminator, str) or not discriminator
    ):
        raise ContractError("Workflow discriminators must name a record field.")
    return discriminator is not None


def _check_model(model: type[BaseModel]) -> None:
    if (
        model is BaseModel
        or issubclass(model, RootModel)
        or model.model_post_init is not BaseModel.model_post_init
        or model.__init__ is not BaseModel.__init__
        or model.model_computed_fields
        or model.model_config.get("from_attributes")
    ):
        raise ContractError(f"{model.__name__} must be a data-only Pydantic model.")
    names = model.model_fields
    aliases: dict[str, str] = {}
    for name, info in names.items():
        if info.exclude or getattr(info, "exclude_if", None) is not None:
            raise ContractError(
                f"{model.__name__}.{name} must participate in the DTO record."
            )
        if not info.is_required() and not (
            info.validate_default
            if info.validate_default is not None
            else model.model_config.get("validate_default")
        ):
            raise ContractError(
                f"{model.__name__}.{name} requires validate_default=True."
            )
        for alias in (info.alias, info.validation_alias):
            if alias is None or alias == name:
                continue
            if (
                not isinstance(alias, str)
                or alias in names
                or aliases.get(alias, name) != name
            ):
                raise ContractError(
                    f"{model.__name__} requires distinct string field aliases."
                )
            aliases[alias] = name


def _check_schema(schema: Any) -> None:
    if isinstance(schema, dict):
        kind = schema.get("type")
        if isinstance(kind, str) and (
            kind.startswith("function-") or "serialization" in schema
        ):
            raise ContractError(
                "Custom validators and serializers are outside workflow DTO contracts."
            )
        for key, child in schema.items():
            if key not in ("metadata", "default"):
                _check_schema(child)
    elif isinstance(schema, (tuple, list)):
        for child in schema:
            _check_schema(child)


def _validation_input(
    value: Any, models: frozenset[type[BaseModel]], active: set[int]
) -> Any:
    if isinstance(value, _FrozenModel):
        if value._model_type not in models:
            raise ContractError("Model snapshot has no model type in this contract.")
        # A Core snapshot already passed the concrete DTO contract. The outer
        # adapter still checks its position and any surrounding constraints.
        return materialize(value)
    identity = id(value)
    if isinstance(value, (BaseModel, Mapping, list, _FrozenList)):
        if identity in active:
            raise ContractError("Workflow values cannot contain reference cycles.")
        active.add(identity)
        try:
            if isinstance(value, BaseModel):
                model = type(value)
                if model not in models:
                    raise ContractError(
                        f"{model.__name__} has no model type in this contract."
                    )
                fields = _validation_input(model_values(value), models, active)
                checked = BaseModel.model_validate.__func__(
                    model, fields, strict=True, by_alias=False, by_name=True
                )
                checked.model_fields_set.intersection_update(value.model_fields_set)
                return checked
            if isinstance(value, Mapping):
                data = value if type(value) is dict else dict(value)
                for key, item in value.items():
                    checked = _validation_input(item, models, active)
                    if checked is not item:
                        if data is value:
                            data = value.copy()
                        data[key] = checked
                return data
            data = value if type(value) is list else list(value)
            for index, item in enumerate(value):
                checked = _validation_input(item, models, active)
                if checked is not item:
                    if data is value:
                        data = value.copy()
                    data[index] = checked
            return data
        finally:
            active.remove(identity)
    return value


@dataclass(frozen=True, slots=True)
class OperatorContract:
    """Input contract is absent for a zero-argument operator."""

    input: ValueContract | None
    output: ValueContract
    chunk: ValueContract | None = None

    @property
    def accepts_input(self) -> bool:
        return self.input is not None


def callable_signature(
    handler: Callable[..., Any],
) -> tuple[inspect.Signature, dict[str, Any], Callable[..., Any]]:
    if not callable(handler):
        raise ContractError("Expected a callable.")
    target = handler
    if not (inspect.isroutine(handler) or inspect.isclass(handler)):
        # functools.partial signatures already account for their bound arguments.
        import functools

        target = (
            handler.func if isinstance(handler, functools.partial) else handler.__call__
        )
    try:
        signature = inspect.signature(handler)
        hints = get_type_hints(target, include_extras=True)
    except (NameError, TypeError, ValueError) as exc:
        raise ContractError(f"Cannot resolve callable signature: {exc}") from exc
    return signature, hints, target
