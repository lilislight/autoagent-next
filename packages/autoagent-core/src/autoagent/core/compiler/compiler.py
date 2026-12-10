"""Validate authored workflows and resolve contracts before execution."""

from __future__ import annotations

import inspect
from collections import defaultdict
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Generator,
    Iterable,
    Iterator,
    Mapping,
)
from functools import reduce
from operator import or_
from types import MappingProxyType, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    Never,
    NotRequired,
    Required,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

import typing_extensions
from pydantic import BaseModel
from pydantic import JsonValue as PydanticJsonValue
from typing_extensions import is_typeddict

from ..contract import OperatorContract, ValueContract, callable_signature
from ..errors import ContractError, WorkflowCompileError
from ..operator import Operator
from ..suspension import Suspension
from ..user_events import UserEventPhase, UserEvents
from ..values import JsonValue
from ..workflow import ContextPatch, Workflow
from .graph import analyze_loops
from .ir import HandlerIR, NodeIR, StreamKind, WorkflowIR

_MISSING = inspect.Signature.empty

_SYNC_STREAMS = {Generator, Iterator, Iterable}
_ASYNC_STREAMS = {AsyncGenerator, AsyncIterator, AsyncIterable}
_UNIONS = {Union, UnionType}
_JSON_ANNOTATIONS = (JsonValue, PydanticJsonValue)
_JSON_SCALARS = (type(None), bool, int, float, str)
_NO_EXTRA_ITEMS = getattr(typing_extensions, "NoExtraItems", None)
_USER_EVENT_PHASES = get_args(UserEventPhase)


class WorkflowCompiler:
    """Compile an immutable, reusable execution graph."""

    def compile(self, workflow: Workflow) -> WorkflowIR:
        _identifier(workflow.id, "Workflow")
        if workflow.failure_policy not in (
            "fail_fast",
            "continue_running_node",
            "continue_running_branch",
        ):
            raise WorkflowCompileError(
                f"Unknown Workflow failure policy {workflow.failure_policy!r}.",
                code="FAILURE_POLICY_INVALID",
            )
        nodes = tuple(workflow.nodes)
        edges = tuple(workflow.edges)
        node_ids: dict[str, None] = {}
        for node in nodes:
            _identifier(node.id, "Node")
            if node.id in node_ids:
                raise WorkflowCompileError(
                    f"Duplicate node ID {node.id!r}.", code="NODE_ID_DUPLICATE"
                )
            node_ids[node.id] = None

        incoming = defaultdict(list)
        outgoing = defaultdict(list)
        edge_ids = set()
        pairs = set()
        for edge in edges:
            _identifier(edge.id, "Edge")
            if edge.id in edge_ids:
                raise WorkflowCompileError(
                    f"Duplicate edge ID {edge.id!r}.", code="EDGE_ID_DUPLICATE"
                )
            pair = (edge.source, edge.target)
            if edge.source not in node_ids or edge.target not in node_ids:
                raise WorkflowCompileError(
                    f"Unknown endpoint on edge {edge.id!r}.",
                    code="EDGE_ENDPOINT_UNKNOWN",
                )
            if pair in pairs:
                raise WorkflowCompileError(
                    f"Multiple edges have endpoints {pair!r}.",
                    code="EDGE_DUPLICATE_ENDPOINTS",
                )
            edge_ids.add(edge.id)
            pairs.add(pair)
            if edge.condition is not None:
                label = f"Edge {edge.id!r} Condition"
                if _strip(_hook(edge.condition, 1, label)) not in (Any, bool):
                    raise WorkflowCompileError(
                        f"{label} must return bool.", code="HOOK_INVALID"
                    )
            outgoing[edge.source].append(edge)
            incoming[edge.target].append(edge)

        entries = tuple(node_id for node_id in node_ids if node_id not in incoming)
        exits = tuple(node_id for node_id in node_ids if node_id not in outgoing)
        if not entries:
            raise WorkflowCompileError(
                "Workflow has no structural entry.", code="WORKFLOW_WITHOUT_ENTRY"
            )
        if not exits:
            raise WorkflowCompileError(
                "Workflow has no structural exit.", code="WORKFLOW_WITHOUT_EXIT"
            )
        reachable = set(entries)
        pending = list(entries)
        while pending:
            for edge in outgoing.get(pending.pop(), ()):
                if edge.target not in reachable:
                    reachable.add(edge.target)
                    pending.append(edge.target)
        if len(reachable) != len(nodes):
            missing = ", ".join(name for name in node_ids if name not in reachable)
            raise WorkflowCompileError(
                f"Unreachable nodes: {missing}.", code="WORKFLOW_UNREACHABLE_NODE"
            )

        loops = analyze_loops(tuple(node_ids), edges, entries)
        back_edges = {loop.back_edge_id for loop in loops}
        operators = {}
        compiled = {}
        for node in nodes:
            try:
                key = id(node.operator)
                if key not in operators:
                    operators[key] = _operator(node.operator)
                contract, entry, continuations = operators[key]
                final = contract.output
                if node.input_mapping is not None:
                    if not contract.accepts_input:
                        raise ContractError(
                            "A zero-argument operator cannot use InputMapping."
                        )
                    returned = _hook(node.input_mapping, 1, "InputMapping")
                    if node.map is not None:
                        returned = _sequence_items(returned)
                    _require_compatible(returned, contract.input.annotation)
                if node.output_binding is not None:
                    returned = _hook(node.output_binding, 1, "OutputBinding")
                    if not _is_output_binding_return(returned):
                        raise ContractError(
                            "OutputBinding must return ContextPatch or None."
                        )
                if contract.chunk is not None:
                    if node.stream is None:
                        raise ContractError(
                            "A streaming operator requires a Stream reducer."
                        )
                    reducer = node.stream.reducer
                    _hook(getattr(reducer, "initial", None), 1, "StreamReducer.initial")
                    _hook(getattr(reducer, "add", None), 3, "StreamReducer.add")
                    returned = _hook(
                        getattr(reducer, "finish", None),
                        2,
                        "StreamReducer.finish",
                        default=_MISSING,
                    )
                    if returned is _MISSING:
                        if node.operator.contract is None:
                            raise ContractError(
                                "StreamReducer.finish requires a return annotation."
                            )
                    elif node.operator.contract is None:
                        final = ValueContract(returned)
                    elif returned is not Any:
                        _require_compatible(returned, final.annotation)
                elif node.stream is not None:
                    raise ContractError("Stream requires a streaming operator.")
                unit_output = final
                if node.map is not None:
                    if not contract.accepts_input:
                        raise ContractError("Map requires a one-argument operator.")
                    aggregate = node.map.aggregate
                    if aggregate is None:
                        final = ValueContract(list[final.annotation])
                    else:
                        returned = _hook(aggregate, 1, "Aggregation", default=_MISSING)
                        if returned is _MISSING:
                            raise ContractError(
                                "Aggregation requires a return annotation."
                            )
                        final = ValueContract(returned)
                user_events = _user_event_mappers(node.user_events)
            except ContractError as exc:
                raise WorkflowCompileError(
                    f"Node {node.id!r}: {exc}", code="NODE_CONTRACT_INVALID"
                ) from exc
            compiled[node.id] = NodeIR(
                node, contract, unit_output, final, entry, continuations, user_events
            )

        for target_id, predecessors in incoming.items():
            target = compiled[target_id]
            if (
                target.definition.input_mapping is not None
                or not target.contract.accepts_input
            ):
                continue
            if sum(edge.id not in back_edges for edge in predecessors) > 1:
                raise WorkflowCompileError(
                    f"Join node {target_id!r} requires InputMapping.",
                    code="INPUT_MAPPING_REQUIRED",
                )
            for edge in predecessors:
                annotation = compiled[edge.source].output_contract.annotation
                try:
                    if target.definition.map is not None:
                        annotation = _sequence_items(annotation)
                    _require_compatible(annotation, target.contract.input.annotation)
                except ContractError as exc:
                    raise WorkflowCompileError(
                        f"Edge {edge.id!r}: {exc}", code="EDGE_CONTRACT_INVALID"
                    ) from exc

        return WorkflowIR(
            workflow.id,
            tuple(compiled.values()),
            edges,
            entries,
            exits,
            loops,
            failure_policy=workflow.failure_policy,
        )


def _is_output_binding_return(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin is Annotated:
        return _is_output_binding_return(get_args(annotation)[0])
    if annotation in (Any, None, type(None)):
        return True
    if isinstance(annotation, type) and issubclass(annotation, ContextPatch):
        return True
    if origin in (Union, UnionType):
        return all(_is_output_binding_return(member) for member in get_args(annotation))
    return False


def _identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowCompileError(f"{label} ID must be a non-empty string.")


def _user_event_mappers(mappers: UserEvents | None) -> UserEvents | None:
    if mappers is None:
        return None
    if not isinstance(mappers, UserEvents):
        raise ContractError("Node user_events must be a UserEvents configuration.")
    compiled = {}
    for phase in _USER_EVENT_PHASES:
        mapper = getattr(mappers, phase)
        if mapper is not None:
            _hook(mapper, 1, f"UserEventMapper[{phase}]")
            compiled[phase] = mapper
    return UserEvents(**compiled) if compiled else None


def _hook(handler: Any, arity: int, label: str, *, default: Any = Any) -> Any:
    try:
        signature, hints, target = callable_signature(handler)
        if (
            inspect.iscoroutinefunction(target)
            or inspect.isasyncgenfunction(target)
            or inspect.isgeneratorfunction(target)
        ):
            raise ContractError(
                f"{label} must be a synchronous, non-generator callable."
            )
        signature.bind(*([None] * arity))
    except (TypeError, ContractError) as exc:
        raise WorkflowCompileError(f"{label}: {exc}", code="HOOK_INVALID") from exc
    return hints.get("return", default)


def _operator(
    operator: Operator,
) -> tuple[OperatorContract, HandlerIR, MappingProxyType[str, HandlerIR]]:
    if not isinstance(operator.id, str) or not operator.id.strip():
        raise ContractError("Operator ID must be a non-empty string.")
    entry, inputs, result, chunk = _handler(operator.handler, continuation=False)
    explicit = operator.contract
    if explicit is not None and explicit.accepts_input != bool(inputs):
        raise ContractError("Explicit contract does not match operator arity.")
    if explicit is not None:
        input_contract = explicit.input
        if input_contract is not None:
            _match_annotation(inputs[0], input_contract)
    elif inputs:
        if inputs[0] is _MISSING:
            raise ContractError(
                "Operator input requires a type annotation or explicit contract."
            )
        input_contract = ValueContract(inputs[0])
    else:
        input_contract = None

    if not isinstance(operator.continuations, Mapping):
        raise ContractError("Operator continuations must be a name-to-handler mapping.")
    continuations = {}
    results = [] if result is None else [result]
    chunks = [] if chunk is None else [chunk]
    for name, handler in operator.continuations.items():
        if not isinstance(name, str) or not name.strip():
            raise ContractError("Continuation names must be non-empty strings.")
        try:
            compiled, _, result, chunk = _handler(handler, continuation=True)
        except ContractError as exc:
            raise ContractError(f"Continuation {name!r}: {exc}") from exc
        continuations[name] = compiled
        if result is not None:
            results.append(result)
        if chunk is not None:
            chunks.append(chunk)

    if (
        chunks
        and results
        and (
            explicit is None
            or any(_strip(annotation) not in (_MISSING, Any) for annotation in results)
        )
    ):
        raise ContractError(
            "A streaming operator must finish with a streaming handler."
        )
    if explicit is not None:
        output = explicit.output
        for result in results:
            if result is not _MISSING:
                _require_compatible(result, output.annotation)
    elif chunks:
        output = ValueContract(Any)
    else:
        output = _infer_contract(results, "Operator output")

    if chunks and explicit is not None and explicit.chunk is not None:
        chunk_contract = explicit.chunk
        for chunk in chunks:
            if chunk is not _MISSING:
                _require_compatible(chunk, chunk_contract.annotation)
    elif chunks:
        chunk_contract = _infer_contract(chunks, "Stream chunks")
    elif explicit is not None and explicit.chunk is not None:
        raise ContractError("Chunk contract requires a streaming operator.")
    else:
        chunk_contract = None
    return (
        OperatorContract(input_contract, output, chunk_contract),
        entry,
        MappingProxyType(continuations),
    )


def _infer_contract(annotations: list[Any], label: str) -> ValueContract:
    if not annotations or _MISSING in annotations:
        raise ContractError(
            f"{label} requires a return annotation or explicit contract."
        )
    contract = ValueContract(annotations[0])
    if any(annotation != contract.annotation for annotation in annotations[1:]):
        raise ContractError(
            f"{label} annotations must agree. Reuse a shared type alias or supply a common explicit contract."
        )
    return contract


def _handler(
    handler: Any, *, continuation: bool
) -> tuple[HandlerIR, tuple[Any, ...], Any, Any]:
    signature, hints, target = callable_signature(handler)
    parameters = tuple(signature.parameters.values())
    if (len(parameters) != 2 if continuation else len(parameters) > 1) or any(
        param.kind not in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
        for param in parameters
    ):
        raise ContractError(
            "Continuation must accept exactly two positional arguments."
            if continuation
            else "Operator must accept zero or one positional argument."
        )
    inputs = tuple(hints.get(param.name, _MISSING) for param in parameters)
    if continuation and _MISSING in inputs:
        raise ContractError("Continuation parameters require type annotations.")
    contracts = (
        tuple(ValueContract(annotation) for annotation in inputs)
        if continuation
        else ()
    )

    returned = hints.get("return", _MISSING)
    result = returned
    annotation = _strip(returned)
    has_control = annotation is Suspension
    if has_control:
        result = None
    elif get_origin(annotation) in _UNIONS:
        members = get_args(annotation)
        business = tuple(item for item in members if _strip(item) is not Suspension)
        has_control = len(business) != len(members)
        if has_control:
            result = reduce(or_, business) if business else None
            annotation = _strip(result)
            if business and get_origin(returned) is Annotated:
                result = Annotated[(result, *get_args(returned)[1:])]

    origin = get_origin(annotation) or annotation
    stream: StreamKind | None = None
    if inspect.isasyncgenfunction(target):
        stream = "async"
        if annotation not in (_MISSING, Any) and origin not in _ASYNC_STREAMS:
            raise ContractError(
                "Async generator annotation must describe an async stream."
            )
    elif inspect.isgeneratorfunction(target):
        stream = "sync"
        if annotation not in (_MISSING, Any) and origin not in _SYNC_STREAMS:
            raise ContractError("Generator annotation must describe a sync stream.")
    elif origin in _ASYNC_STREAMS:
        stream = "async"
    elif origin in _SYNC_STREAMS:
        stream = "sync"

    chunk = None
    if stream is not None:
        if has_control:
            raise ContractError("A streaming handler cannot return a suspension.")
        arguments = get_args(annotation)
        chunk = arguments[0] if arguments else _MISSING
        result = None
    return (
        HandlerIR(handler, inspect.iscoroutinefunction(target), stream, contracts),
        inputs,
        result,
        chunk,
    )


def _match_annotation(annotation: Any, contract: ValueContract) -> None:
    if annotation is _MISSING or annotation is Any:
        return
    if annotation != contract.annotation:
        raise ContractError(
            f"Explicit contract {contract.annotation!r} disagrees with annotation {annotation!r}."
        )


def _strip(annotation: Any) -> Any:
    if get_origin(annotation) in (Annotated, Required, NotRequired):
        return _strip(get_args(annotation)[0])
    return type(None) if annotation is None else annotation


def _sequence_items(annotation: Any) -> Any:
    annotation = _strip(annotation)
    if annotation is Any:
        return Any
    origin = get_origin(annotation) or annotation
    if origin is not list:
        raise ContractError("Map input must be a list.")
    arguments = get_args(annotation)
    return arguments[0] if arguments else Any


def _require_compatible(source: Any, target: Any) -> None:
    if not _compatible(_strip(source), _strip(target)):
        raise ContractError(f"{source!r} is incompatible with {target!r}.")


def _compatible(source: Any, target: Any) -> bool:
    source, target = _strip(source), _strip(target)
    if source is Any or source == target:
        return True
    if target is Any or target in _JSON_ANNOTATIONS:
        return _is_json_annotation(source, set())
    source_origin, target_origin = get_origin(source), get_origin(target)
    source_args, target_args = get_args(source), get_args(target)
    if source_origin in _UNIONS:
        return all(_compatible(item, target) for item in source_args)
    if target_origin in _UNIONS:
        return any(_compatible(source, item) for item in target_args)
    if source_origin is Literal:
        if target_origin is Literal:
            choices = {(type(value), value) for value in target_args}
            return all((type(value), value) in choices for value in source_args)
        return all(_compatible(type(item), target) for item in source_args)
    if target is list:
        return source_origin is list and _is_json_annotation(source, set())
    if target is dict:
        return (source_origin is dict or is_typeddict(source)) and _is_json_annotation(
            source, set()
        )
    if is_typeddict(target):
        return False
    if is_typeddict(source):
        return (
            target_origin is dict
            and target_args[0] is str
            and all(
                _compatible(item, target_args[1]) for item in _typed_dict_values(source)
            )
        )
    if source_origin is not None and source_origin == target_origin:
        return len(source_args) == len(target_args) and all(
            _compatible(left, right)
            for left, right in zip(source_args, target_args, strict=True)
        )
    if isinstance(source, type) and isinstance(target, type):
        if issubclass(target, BaseModel):
            # A DTO contract captures and restores its declared concrete type.
            return False
        if source is int and target is float:
            return True
        return not (source is bool and target is int) and issubclass(source, target)
    return False


def _typed_dict_values(annotation: type) -> tuple[Any, ...]:
    fields = tuple(get_type_hints(annotation, include_extras=True).values())
    extra_items = getattr(annotation, "__extra_items__", _NO_EXTRA_ITEMS)
    if extra_items not in (_NO_EXTRA_ITEMS, Never):
        return (*fields, extra_items)
    config = getattr(annotation, "__pydantic_config__", {})
    if extra_items is not Never and config.get("extra") == "allow":
        return (*fields, JsonValue)
    return fields


def _is_json_annotation(annotation: Any, visited: set[type]) -> bool:
    annotation = _strip(annotation)
    if annotation in (*_JSON_SCALARS, *_JSON_ANNOTATIONS, Any, list, dict):
        return True
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Literal:
        return all(type(item) in _JSON_SCALARS for item in args)
    if origin in _UNIONS or origin is list:
        return all(_is_json_annotation(item, visited) for item in args)
    if origin is dict:
        return args[0] is str and _is_json_annotation(args[1], visited)
    if is_typeddict(annotation):
        if annotation in visited:
            return True
        visited.add(annotation)
        return all(
            _is_json_annotation(item, visited)
            for item in _typed_dict_values(annotation)
        )
    return False
