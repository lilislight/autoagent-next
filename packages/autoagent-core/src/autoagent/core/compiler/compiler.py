"""Validate authored workflows and resolve contracts before execution."""

from __future__ import annotations

import inspect
import operator as operators
from collections import defaultdict
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Sequence,
)
from functools import reduce
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from ..contract import OperatorContract, ValueContract, callable_signature
from ..errors import ContractError, WorkflowCompileError
from ..operator import Operator
from ..workflow import Workflow
from .graph import analyze_loops
from .ir import NodeIR, WorkflowIR

_SYNC_STREAMS = {Generator, Iterator, Iterable}
_ASYNC_STREAMS = {AsyncGenerator, AsyncIterator, AsyncIterable}
_UNIONS = {Union, UnionType}


class WorkflowCompiler:
    """Compile an immutable, reusable execution graph."""

    def compile(self, workflow: Workflow) -> WorkflowIR:
        _identifier(workflow.id, "Workflow")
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
                _hook(edge.condition, 1, f"Edge {edge.id!r} Condition")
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
        contracts: dict[int, tuple[OperatorContract, str]] = {}
        compiled = {}
        for node in nodes:
            try:
                key = id(node.operator)
                if key not in contracts:
                    contracts[key] = _operator(node.operator)
                contract, mode = contracts[key]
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
                    if returned not in (Any, None, type(None)):
                        raise ContractError("OutputBinding must return None.")
                if mode in ("sync_stream", "async_stream"):
                    if node.stream is None:
                        raise ContractError(
                            "A streaming operator requires a Stream reducer."
                        )
                    reducer = node.stream.reducer
                    _hook(reducer.initial, 1, "StreamReducer.initial")
                    _hook(reducer.add, 3, "StreamReducer.add")
                    returned = _hook(reducer.finish, 2, "StreamReducer.finish")
                    if returned is not Any:
                        _require_compatible(returned, final.annotation)
                        final = ValueContract(returned)
                elif node.stream is not None:
                    raise ContractError("Stream requires a streaming operator.")
                unit_output = final
                if node.map is not None:
                    if not contract.accepts_input:
                        raise ContractError("Map requires a one-argument operator.")
                    aggregate = node.map.aggregate
                    final = (
                        ValueContract(list[final.annotation])
                        if aggregate is None
                        else ValueContract(_hook(aggregate, 1, "Aggregation"))
                    )
            except ContractError as exc:
                raise WorkflowCompileError(
                    f"Node {node.id!r}: {exc}", code="NODE_CONTRACT_INVALID"
                ) from exc
            compiled[node.id] = NodeIR(node, contract, unit_output, final, mode)

        for target_id, predecessors in incoming.items():
            target = compiled[target_id]
            if target.definition.input_mapping is not None:
                continue
            if sum(edge.id not in back_edges for edge in predecessors) > 1:
                raise WorkflowCompileError(
                    f"Join node {target_id!r} requires InputMapping.",
                    code="INPUT_MAPPING_REQUIRED",
                )
            # A zero-argument control node can be activated by an edge without
            # receiving the producer's business value.
            if target.contract.input is None:
                continue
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
            workflow.id, tuple(compiled.values()), edges, entries, exits, loops
        )


def _identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowCompileError(f"{label} ID must be a non-empty string.")


def _hook(handler: Callable[..., Any], arity: int, label: str) -> Any:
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
    return hints.get("return", Any)


def _operator(operator: Operator) -> tuple[OperatorContract, str]:
    if not isinstance(operator.id, str) or not operator.id.strip():
        raise ContractError("Operator ID must be a non-empty string.")
    signature, hints, target = callable_signature(operator.handler)
    parameters = tuple(signature.parameters.values())
    if len(parameters) > 1 or any(
        param.kind not in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
        for param in parameters
    ):
        raise ContractError("Operator must accept zero or one positional argument.")
    parameter = parameters[0] if parameters else None
    input_type = hints.get(parameter.name, Any) if parameter is not None else None
    returned = hints.get("return", Any)
    origin = get_origin(returned) or returned
    mode = "sync"
    chunk_type = None
    result_type = returned

    if inspect.isasyncgenfunction(target) or origin in _ASYNC_STREAMS:
        mode = "async_stream"
        if returned is not Any and origin not in _ASYNC_STREAMS:
            raise ContractError(
                "Async generator annotation must describe an async stream."
            )
    elif inspect.isgeneratorfunction(target) or origin in _SYNC_STREAMS:
        mode = "sync_stream"
        if returned is not Any and origin not in _SYNC_STREAMS:
            raise ContractError("Generator annotation must describe a sync stream.")
    elif inspect.iscoroutinefunction(target):
        mode = "async"

    if mode in ("sync_stream", "async_stream"):
        arguments = get_args(returned)
        chunk_type = arguments[0] if arguments else Any
        result_type = Any

    explicit = operator.contract
    if explicit is not None:
        if explicit.accepts_input != (parameter is not None):
            raise ContractError("Explicit contract does not match operator arity.")
        if explicit.input is not None:
            _require_compatible(explicit.input.annotation, input_type)
        _require_compatible(result_type, explicit.output.annotation)
        if explicit.chunk is not None:
            if chunk_type is None:
                raise ContractError("Chunk contract requires a streaming operator.")
            _require_compatible(chunk_type, explicit.chunk.annotation)
        elif chunk_type is not None:
            explicit = OperatorContract(
                explicit.input, explicit.output, ValueContract(chunk_type)
            )
        return explicit, mode

    return OperatorContract(
        ValueContract(input_type) if parameter is not None else None,
        ValueContract(result_type),
        ValueContract(chunk_type) if chunk_type is not None else None,
    ), mode


def _strip(annotation: Any) -> Any:
    if get_origin(annotation) is Annotated:
        return _strip(get_args(annotation)[0])
    return type(None) if annotation is None else annotation


def _sequence_items(annotation: Any) -> Any:
    annotation = _strip(annotation)
    if annotation is Any:
        return Any
    origin = get_origin(annotation) or annotation
    if origin not in (list, tuple, Sequence):
        raise ContractError("Map input must be a finite sequence.")
    arguments = get_args(annotation)
    if not arguments:
        return Any
    if origin is tuple and not (len(arguments) == 2 and arguments[1] is Ellipsis):
        return reduce(operators.or_, arguments)
    return arguments[0]


def _require_compatible(source: Any, target: Any) -> None:
    if not _compatible(_strip(source), _strip(target)):
        raise ContractError(f"{source!r} is incompatible with {target!r}.")


def _compatible(source: Any, target: Any) -> bool:
    source, target = _strip(source), _strip(target)
    if source is Any or target is Any or source == target:
        return True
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
    if target_origin is Sequence and source_origin in (list, tuple, Sequence):
        return all(
            _compatible(item, target_args[0])
            for item in source_args
            if item is not Ellipsis
        )
    if source_origin is not None and source_origin == target_origin:
        if (
            target_origin is tuple
            and len(target_args) == 2
            and target_args[1] is Ellipsis
        ):
            return all(
                _compatible(item, target_args[0])
                for item in source_args
                if item is not Ellipsis
            )
        return len(source_args) == len(target_args) and all(
            _compatible(left, right)
            for left, right in zip(source_args, target_args, strict=True)
        )
    if isinstance(source, type) and isinstance(target, type):
        if source is int and target is float:
            return True
        return not (source is bool and target is int) and issubclass(source, target)
    return False
