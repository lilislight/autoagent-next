"""Validate workflow topology, calling protocols, and preserve type metadata."""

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
    NotRequired,
    Required,
    Union,
    get_args,
    get_origin,
)

from ..contract import OperatorContract, callable_signature
from ..errors import ContractError, WorkflowCompileError
from ..operator import Operator
from ..suspension import Suspension
from ..user_events import UserEventPhase, UserEvents
from ..workflow import ContextPatch, Workflow
from .graph import analyze_loops
from .ir import HandlerIR, NodeIR, StreamKind, WorkflowIR

_MISSING = inspect.Signature.empty

_SYNC_STREAMS = {Generator, Iterator, Iterable}
_ASYNC_STREAMS = {AsyncGenerator, AsyncIterator, AsyncIterable}
_UNIONS = {Union, UnionType}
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
                returned = _hook(edge.condition, 1, label)
                if not isinstance(returned, str) and _strip(returned) not in (
                    Any,
                    bool,
                ):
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
                    _hook(node.input_mapping, 1, "InputMapping")
                if node.output_binding is not None:
                    returned = _hook(node.output_binding, 1, "OutputBinding")
                    if not isinstance(returned, str) and not _is_output_binding_return(
                        returned
                    ):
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
                    if node.operator.contract is None and returned is not _MISSING:
                        final = type(None) if returned is None else returned
                elif node.stream is not None:
                    raise ContractError("Stream requires a streaming operator.")
                unit_output = final
                if node.map is not None:
                    if not contract.accepts_input:
                        raise ContractError("Map requires a one-argument operator.")
                    aggregate = node.map.aggregate
                    if aggregate is None:
                        final = _list_type(final)
                    else:
                        returned = _hook(aggregate, 1, "Aggregation", default=_MISSING)
                        final = (
                            Any
                            if returned is _MISSING
                            else type(None)
                            if returned is None
                            else returned
                        )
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
    if origin in _UNIONS:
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
        input_type = explicit.input
    elif inputs:
        input_type = Any if inputs[0] is _MISSING else inputs[0]
    else:
        input_type = None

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

    if chunks and any(
        not isinstance(annotation, str) and _strip(annotation) not in (_MISSING, Any)
        for annotation in results
    ):
        raise ContractError(
            "A streaming operator must finish with a streaming handler."
        )
    if explicit is not None:
        output_type = explicit.output
    elif chunks:
        output_type = Any
    else:
        output_type = _combine_annotations(results)

    if chunks and explicit is not None and explicit.chunk is not None:
        chunk_type = explicit.chunk
    elif chunks:
        chunk_type = _combine_annotations(chunks)
    elif explicit is not None and explicit.chunk is not None:
        raise ContractError("Chunk contract requires a streaming operator.")
    else:
        chunk_type = None
    return (
        OperatorContract(input_type, output_type, chunk_type),
        entry,
        MappingProxyType(continuations),
    )


def _combine_annotations(annotations: list[Any]) -> Any:
    if not annotations:
        return Any
    unique: list[Any] = []
    for item in annotations:
        normalized = Any if item is _MISSING else type(None) if item is None else item
        if normalized is Any:
            return Any
        if normalized not in unique:
            unique.append(normalized)
    if len(unique) == 1:
        return unique[0]
    if any(isinstance(item, str) for item in unique):
        return Any
    try:
        return reduce(or_, unique)
    except TypeError:
        return Any


def _list_type(item: Any) -> Any:
    if isinstance(item, str):
        return list[Any]
    try:
        return list[item]
    except TypeError:
        return list[Any]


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
    param_types = tuple(
        Any if annotation is _MISSING else annotation for annotation in inputs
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
            if not business:
                result = None
            elif len(business) == 1:
                result = business[0]
            else:
                try:
                    result = reduce(or_, business)
                except TypeError:
                    result = Any
            annotation = _strip(result)
            if business and get_origin(returned) is Annotated:
                result = Annotated[(result, *get_args(returned)[1:])]

    origin = get_origin(annotation) or annotation
    stream: StreamKind | None = None
    if inspect.isasyncgenfunction(target):
        stream = "async"
        if (
            not isinstance(annotation, str)
            and annotation not in (_MISSING, Any)
            and origin not in _ASYNC_STREAMS
        ):
            raise ContractError(
                "Async generator annotation must describe an async stream."
            )
    elif inspect.isgeneratorfunction(target):
        stream = "sync"
        if (
            not isinstance(annotation, str)
            and annotation not in (_MISSING, Any)
            and origin not in _SYNC_STREAMS
        ):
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
        HandlerIR(handler, inspect.iscoroutinefunction(target), stream, param_types),
        inputs,
        result,
        chunk,
    )


def _strip(annotation: Any) -> Any:
    if get_origin(annotation) in (Annotated, Required, NotRequired):
        return _strip(get_args(annotation)[0])
    return type(None) if annotation is None else annotation
