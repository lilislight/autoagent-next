"""Phase 4.4.0 experiment. Runtime hooks, one logical image and three record modes."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict
from functools import partial
from hashlib import sha256
from time import time
from typing import TYPE_CHECKING, Any, Literal

from .._user_event_recording import UserEventCall
from ..compiler import WorkflowCompiler, WorkflowIR
from ..contract import UNSET, ValueContract
from ..errors import ErrorInfo
from ..executor.unit import ExecutionFailure
from ..scheduler.models import (
    Activation,
    EdgeResolution,
    FailedScopeChoices,
    LoopBoundaryResolution,
    LoopIteration,
    OccurrenceKey,
)
from ..values import EMPTY_CONTEXT, _FrozenList, _FrozenModel, _OwnedMap, freeze
from ..workflow import Workflow
from .result import InvocationResult, InvocationState, SuspensionInfo
from .state import NodeExecution, Occurrence, RuntimeState, Unit, WaitingSegment

if TYPE_CHECKING:
    from ..events import EventSink
    from .runtime import Invocation

Mode = Literal["full", "delta", "hybrid"]
Record = dict[str, Any]
Rows = dict[str, Any]
_MISSING = object()
_DTO = "$recovery.dto"
_MAP = "$recovery.map"
_LIVE = ("created", "running", "pausing", "paused", "suspended", "cancelling")
_TRACKED = (
    "occurrences",
    "executions",
    "resolutions",
    "boundaries",
    "outputs",
    "dag_failed_inputs",
    "loop_failed_entries",
)


class RecoveryWriteError(BaseException):
    """A failed durable acknowledgement must cross synchronous hook boundaries."""


def _json_value(value: Any) -> Any:
    if isinstance(value, _FrozenModel):
        return {_DTO: (sorted(value._fields_set), value._values)}
    if isinstance(value, _OwnedMap):
        items = dict(value.items())
        return {_MAP: items} if _DTO in items or _MAP in items else items
    if isinstance(value, _FrozenList):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not a recovery value")


def encode(record: Record) -> bytes:
    """Encode the prototype's owned values as canonical JSON business records."""
    return json.dumps(
        record,
        default=_json_value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def seal(record: Record) -> bytes:
    body = encode(record)
    return sha256(body).hexdigest().encode("ascii") + b"\n" + body


def read(payload: bytes) -> Record:
    digest, _, body = payload.partition(b"\n")
    if digest != sha256(body).hexdigest().encode("ascii"):
        raise ValueError("Recovery record is truncated or corrupt.")
    return json.loads(body)


def _scope(scope):
    return tuple((item.loop_region_id, item.iteration) for item in scope)


def _frames(scope):
    return tuple(LoopIteration(*item) for item in scope)


def _identity(key):
    return key[0], _scope(key[1])


def _key(value):
    return value[0], _frames(value[1])


def _activation(value):
    return (
        None
        if value is None
        else (value.edge_id, _identity(value.source_occurrence_id))
    )


def _restore_activation(value):
    return None if value is None else Activation(value[0], _key(value[1]))


def _row(table, key):
    return table + ":" + json.dumps(key, separators=(",", ":"))


def _unit(unit: Unit) -> tuple:
    data = () if unit.continuation is None else unit.continuation
    return unit.index, unit.attempt, unit.user_segment, unit.budget, data


def _value(value):
    return () if value is UNSET else (value,)


def _load_value(data, contract: ValueContract | None = None):
    if not data:
        return UNSET
    return _restore_value(data[0], contract)


def _restore_value(data: Any, contract: ValueContract | None = None) -> Any:
    """Use the supplied contract and restore DTO field presence, never a class tag."""
    presence = {}

    def canonical(value, path=(), *, escaped=False):
        if type(value) is dict:
            if not escaped and _DTO in value:
                fields, contents = value[_DTO]
                presence[path] = frozenset(fields)
                return canonical(contents, path)
            if not escaped and _MAP in value:
                return canonical(value[_MAP], path, escaped=True)
            return {key: canonical(item, (*path, key)) for key, item in value.items()}
        if type(value) is list:
            return [canonical(item, (*path, index)) for index, item in enumerate(value)]
        return value

    record = canonical(data)
    value = freeze(record) if contract is None else contract._restore_snapshot(record)
    for path, fields in presence.items():
        model = value
        for item in path:
            model = (
                model._values[item] if isinstance(model, _FrozenModel) else model[item]
            )
        if not isinstance(model, _FrozenModel) or not fields.issubset(model._values):
            raise ValueError(
                "Recovery DTO field presence is incompatible with its contract."
            )
        object.__setattr__(model, "_fields_set", fields)
    return value


def _fingerprint(ir: WorkflowIR) -> str:
    nodes = [
        (
            node.id,
            node.definition.operator.id,
            repr(node.contract.input),
            repr(node.output_contract),
            repr(node.unit_output_contract),
            repr(node.contract.chunk),
            [
                (
                    name,
                    tuple(repr(contract) for contract in spec.inputs),
                    spec.stream_kind,
                )
                for name, spec in node.continuations.items()
            ],
            node.entry.stream_kind,
            None
            if node.definition.map is None
            else (
                node.definition.map.max_concurrency,
                node.definition.map.aggregate is not None,
            ),
            repr(node.definition.timeout),
            None
            if node.definition.retry is None
            else (
                node.definition.retry.max_attempts,
                node.definition.retry.backoff_seconds,
                tuple(cls.__qualname__ for cls in node.definition.retry.retry_on),
            ),
            node.definition.input_mapping is not None,
            node.definition.output_binding is not None,
        )
        for node in ir.nodes
    ]
    return sha256(
        encode(
            {
                "id": ir.workflow_id,
                "policy": ir.failure_policy,
                "nodes": nodes,
                "edges": [
                    (e.id, e.source, e.target, e.condition is not None)
                    for e in ir.edges
                ],
            }
        )
    ).hexdigest()


class _Tracked(dict):
    """Mark changed keys of the real Runtime collections for the next commit."""

    def __init__(self, items, changed):
        super().__init__(items)
        self.changed = changed

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.changed(key)

    def __delitem__(self, key):
        super().__delitem__(key)
        self.changed(key)

    def pop(self, key, *default):
        existed = key in self
        value = super().pop(key, *default)
        if existed:
            self.changed(key)
        return value

    def clear(self):
        for key in self:
            self.changed(key)
        super().clear()


class RecoveryRecorder:
    """Experimental recorder; sinks synchronously acknowledge one logical commit."""

    def __init__(
        self,
        mode: Mode,
        version: str,
        append: Callable[[Record], None] | None,
        *,
        interval: int = 100,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        if mode not in ("full", "delta", "hybrid") or not version or interval < 1:
            raise ValueError(
                "Recovery needs a mode, workflow version and positive interval."
            )
        self.mode = mode
        self.version = version
        self.append = append
        self.interval = interval
        self.wall_clock = wall_clock
        self.sequence = 0
        self.force_full = False
        self.delivering = False
        self.failure: RecoveryWriteError | None = None
        self.image: Rows = {}
        self.committed: set[str] = set()
        self.changes: Rows = {}
        self.dirty: dict[str, dict] = {name: {} for name in _TRACKED}
        self.work: dict[OccurrenceKey, dict[int, tuple]] = {}
        self.finished: dict[OccurrenceKey, None] = {}
        self.order = 0
        self.frame: tuple | None = None
        self.frame_execution: NodeExecution | None = None
        self.restoring = False
        self.resume_key = None
        self.claimed: list[tuple[OccurrenceKey, Unit]] = []
        self.cancel_on_drive = False
        self.terminal_failure = False
        self._error_count = 0
        self._input = _MISSING
        self._scheduler_dirty = True

    def attach(self, state: RuntimeState, ir: WorkflowIR, identity: str) -> None:
        self.state = state
        self.ir = ir
        self.identity = identity
        self.binding = _fingerprint(ir)
        state.recovery = self
        for name in _TRACKED:
            mapping = getattr(state, name)
            self.dirty[name].update(dict.fromkeys(mapping))
            setattr(state, name, _Tracked(mapping, partial(self.touch, name)))
        self.results = _Tracked(state.observation.outputs, self._output_changed)
        state.observation.outputs = self.results
        for key in self.results:
            self._output_changed(key)
        self.changes.update(
            {_row("context", key): value for key, value in state.context.items()}
        )

    def _output_changed(self, key):
        self.change(_row("exit", key), self.results.get(key, _MISSING))

    def change(self, tag, value):
        # The previous value belongs to the acknowledged record, not to Core.
        self.image.pop(tag, None)
        self.changes[tag] = value

    def touch(self, table, key):
        self.dirty[table][key] = None
        if table == "outputs":
            self.image.pop(_row(table, _identity(key)), None)

    def consume_entry(self):
        self._input = UNSET
        self.change("entry", ())

    def scheduler(self):
        self._scheduler_dirty = True

    def context(self, changes):
        for key, value in changes["set"].items():
            self.change(_row("context", key), value)
        for key in changes["deleted"]:
            self.change(_row("context", key), _MISSING)

    def start_execution(self, key, execution):
        self.touch("executions", key)
        if execution.outputs is not None:
            for index, value in enumerate(execution.inputs):
                self.map_cell("input", key, index, value)

    def map_cell(self, table, key, index, value):
        self.change(
            _row(table, (_identity(key), index)), _MISSING if value is UNSET else value
        )

    def end_execution(self, key, execution):
        if execution.outputs is not None:
            for index in range(len(execution.outputs)):
                self.map_cell("input", key, index, UNSET)
                self.map_cell("output", key, index, UNSET)
        self.abandon_work(key)
        self.finished.pop(key, None)
        self.image.pop(_row("executions", _identity(key)), None)
        self.touch("executions", key)

    def abandon_execution(self, key, execution):
        self.end_execution(key, execution)
        self.finished[key] = None

    def set_work(self, key, unit, stage, *details):
        self.order += 1
        data = (stage, self.order, _unit(unit), details)
        self.work.setdefault(key, {})[unit.index] = data
        self.change(_row("work", (_identity(key), unit.index)), data)
        self.touch("executions", key)

    def claim(self, key, unit, budget):
        if type(unit) is int:
            unit = Unit(unit, budget=budget)
        self.set_work(key, unit, "claimed")

    def wait(self, key, unit, sid, target, request, output, source):
        self.set_work(
            key,
            unit,
            "waiting",
            sid,
            target,
            request,
            output,
            None if source is None else asdict(source),
        )

    def remove_work(self, key, index):
        units = self.work[key]
        del units[index]
        if not units:
            del self.work[key]
        self.change(_row("work", (_identity(key), index)), _MISSING)
        self.touch("executions", key)

    def abandon_work(self, key):
        for index in tuple(self.work.get(key, ())):
            self.remove_work(key, index)

    def invalidated(self, waiting):
        self.remove_work(waiting.occurrence, waiting.unit.index)

    def mark_frame(self, kind, key, *values, execution=None):
        self.frame = kind, _identity(key), values
        self.frame_execution = execution

    def clear_frame(self):
        self.frame = self.frame_execution = None

    def route(self, key, output, cursor, selected, failed, pending=None):
        self.mark_frame(
            "route",
            key,
            output,
            cursor,
            tuple(sorted(selected)),
            tuple(sorted(failed or ())),
            pending,
            execution=self.frame_execution,
        )

    def prepared(self, key, context, value, failure):
        if failure is not None:
            self.mark_frame("prepare_failed", key, asdict(failure.info(key)))
        else:
            self.mark_frame(
                "prepared",
                key,
                _value(value) if type(value) is not list else (tuple(value),),
                context if context else {},
            )

    def aggregated(self, key, execution, value, failure):
        if failure is not None:
            self.mark_frame(
                "finish_failed", key, asdict(failure.info(key)), execution=execution
            )
        else:
            self.mark_frame("finish", key, value, execution=execution)

    def _project(self, name, key, item):
        if name == "occurrences":
            return item.status, tuple(_activation(a) for a in item.activations)
        if name == "executions":
            failure = None if item.failure is None else asdict(item.failure.info(key))
            return (
                item.remaining,
                item.next_index,
                _value(item.inputs) if item.outputs is None else (),
                _value(item.output),
                item.context if item.context else {},
                None if item.outputs is None else len(item.outputs),
                failure,
            )
        if name == "resolutions":
            return item.target_node_id, _activation(item.activation), item.failed
        if name == "boundaries":
            return _activation(item.activation)
        if name == "loop_failed_entries":
            return tuple(sorted(item))
        return item

    def check(self) -> None:
        if self.failure is not None:
            raise self.failure

    def commit(self, kind: str) -> None:
        self.check()
        if self.append is None:
            self.changes.clear()
            for keys in self.dirty.values():
                keys.clear()
            return
        try:
            self._commit(kind)
        except Exception as exc:
            self.failure = RecoveryWriteError(
                f"Recovery commit {self.sequence + 1} failed"
            )
            raise self.failure from exc

    def _commit(self, kind):
        state = self.state
        observation = state.observation
        status = observation.status
        self.changes["terminal_failure"] = self.terminal_failure
        self.changes["progress"] = (
            status,
            state.entry,
            tuple(_identity(k) for k in state.ready),
            tuple(_identity(k) for k in state.runnable),
            tuple(_identity(k) for k in self.finished),
            self.frame,
            0 if state.events is None else state.events.sequence,
            0 if state.user_events is None else state.user_events.sequence,
        )
        if status not in _LIVE or status == "cancelling" or self.terminal_failure:
            for tag in self.committed:
                if not tag.startswith(("exit:", "error:")) and tag not in (
                    "progress",
                    "terminal_failure",
                ):
                    self.changes[tag] = _MISSING
            for tag in self.changes:
                if not tag.startswith(("exit:", "error:")) and tag not in (
                    "progress",
                    "terminal_failure",
                ):
                    self.changes[tag] = _MISSING
            self.changes["progress"] = (
                status,
                state.entry,
                (),
                (),
                (),
                None,
                self.changes["progress"][-2],
                self.changes["progress"][-1],
            )
            self._input = _MISSING
        else:
            self._project_live()
        for index in range(self._error_count, len(observation.errors)):
            self.changes[_row("error", index)] = asdict(observation.errors[index])
        self._error_count = len(observation.errors)
        remove, put = [], {}
        for tag, item in self.changes.items():
            if item is _MISSING:
                if tag in self.committed:
                    self.committed.remove(tag)
                    self.image.pop(tag, None)
                    remove.append(tag)
            else:
                self.committed.add(tag)
                self.image[tag] = put[tag] = item
        self.changes.clear()
        number = self.sequence + 1
        full = (
            self.force_full
            or number == 1
            or self.mode == "full"
            or (self.mode == "hybrid" and number % self.interval == 0)
        )
        self.delivering = True
        try:
            self.append(
                {
                    "format": 1,
                    "id": self.identity,
                    "version": self.version,
                    "binding": self.binding,
                    "commit": number,
                    "kind": kind,
                    "full": full,
                    "put": self.image.copy() if full else put,
                    "remove": () if full else remove,
                }
            )
        finally:
            self.delivering = False
        self.sequence = number
        self.force_full = False

    def _project_live(self):
        state = self.state
        if state.input is not self._input:
            self._input = state.input
            self.changes["entry"] = (
                _value(state.input)
                if type(state.input) is not list
                else ([*state.input],)
            )
        if self._scheduler_dirty:
            self.changes["scheduler"] = (
                tuple(sorted(state.completed_root_nodes)),
                tuple(sorted(state.failed_loop_roots)),
                sorted(_scope(k) for k in state.activated_scopes),
                sorted(_scope(k) for k in state.failed_scopes),
                sorted(
                    (_scope(k), sorted(v.edge_ids), v.condition_failed)
                    for k, v in (state.failed_scope_choices or {}).items()
                ),
            )
            self._scheduler_dirty = False
        for name, keys in self.dirty.items():
            source = getattr(state, name)
            for key in keys:
                ident = (
                    key
                    if type(key) is str
                    else (
                        (key[0], _scope(key[1]), key[2])
                        if name == "boundaries"
                        else _identity(key)
                    )
                )
                tag = _row(name, ident)
                item = source.get(key, _MISSING)
                if (
                    name == "executions"
                    and self.frame_execution is not None
                    and (key == _key(self.frame[1]))
                ):
                    item = self.frame_execution
                self.changes[tag] = (
                    _MISSING if item is _MISSING else self._project(name, key, item)
                )
            keys.clear()


def rebuild(
    history: Iterable[bytes], target: int | None = None
) -> tuple[Record, Rows, int]:
    """Validate a continuous record prefix and rebuild from the latest full image."""
    last = origin = expected = full = None
    changes = []
    live = set()
    for payload in history:
        record = read(payload)
        number = record["commit"]
        if expected is None:
            expected = number
        identity = record["format"], record["id"], record["version"], record["binding"]
        if (
            identity[0] != 1
            or type(number) is not int
            or number < 1
            or number != expected
            or (origin is not None and identity != origin)
        ):
            raise ValueError(
                "Recovery records must be ordered, continuous and compatible."
            )
        if (
            type(record["put"]) is not dict
            or type(record["full"]) is not bool
            or type(record["remove"]) is not list
        ):
            raise ValueError("Malformed recovery operation.")
        if record["full"]:
            if record["remove"]:
                raise ValueError("A full record cannot remove rows.")
            full = record["put"]
            live = set(full)
            changes.clear()
        elif full is None:
            raise ValueError("Recovery history must start with a full record.")
        else:
            remove = record["remove"]
            if len(set(remove)) != len(remove) or any(
                key not in live or key in record["put"] for key in remove
            ):
                raise ValueError("Invalid recovery operation.")
            live.difference_update(remove)
            live.update(record["put"])
            changes.append(record)
        origin, last = identity, record
        expected += 1
        if number == target:
            break
    if last is None or (target is not None and last["commit"] != target):
        raise ValueError("Recovery commit is not available.")
    image = full.copy()
    for change in changes:
        for key in change["remove"]:
            del image[key]
        image.update(change["put"])
    return last, image, len(changes)


def _load_unit(node, item):
    index, attempt, segment, budget, continuation = item
    if continuation:
        name, output, response = continuation
        handler = node.continuations[name]
        continuation = (
            name,
            _restore_value(output, handler.inputs[0]),
            _restore_value(response, handler.inputs[1]),
        )
    return Unit(index, attempt, continuation or None, budget, segment)


def _load_error(info):
    if info["scope"] is not None:
        info = {**info, "scope": tuple(tuple(frame) for frame in info["scope"])}
    return ErrorInfo(**info)


def _restore_failure(info):
    failure = ExecutionFailure(
        info["phase"], RuntimeError(info["message"]), info["unit_index"]
    )
    failure.error_type = info["type"]
    failure.error_code = info["code"]
    return failure


def _restore_state(ir, image, recorder, fork):
    status, entry, ready, runnable, finished, frame, _, _ = image["progress"]
    options = ir.node(entry)
    initial_record = image.get("entry", ())
    if (
        initial_record
        and options.definition.input_mapping is None
        and options.definition.map
    ):
        initial = [
            _restore_value(item, options.contract.input) for item in initial_record[0]
        ]
    else:
        initial = _load_value(
            initial_record,
            options.contract.input
            if options.definition.input_mapping is None
            else None,
        )
    tables = {}
    for tag, item in image.items():
        table, sep, ident = tag.partition(":")
        if sep:
            tables.setdefault(table, []).append((json.loads(ident), item))
    context = (
        freeze({key: _restore_value(value) for key, value in tables["context"]})
        if "context" in tables
        else EMPTY_CONTEXT
    )
    state = RuntimeState(ir, entry, initial, context)
    state.observation.status = (
        "paused" if status in ("running", "pausing", "cancelling") else status
    )
    state.observation.outputs.update(
        (node_id, _restore_value(value, ir.node(node_id).output_contract))
        for node_id, value in tables.get("exit", ())
    )
    state.observation.errors.extend(
        _load_error(info) for _, info in sorted(tables.get("error", ()))
    )
    if status not in _LIVE:
        state.observation.exit_ids = tuple(
            key
            for key in state.observation.exit_ids
            if key in state.observation.outputs
        )
        return state

    if status == "cancelling" or image.get("terminal_failure"):
        recorder.attach(state, ir, recorder.identity)
        recorder.restoring = True
        recorder.cancel_on_drive = status == "cancelling"
        recorder.terminal_failure = image.get("terminal_failure", False)
        return state

    completed, failed, active_scopes, failed_scopes, choices = image["scheduler"]
    state.completed_root_nodes.update(completed)
    state.failed_loop_roots.update(failed)
    state.activated_scopes.update(map(_frames, active_scopes))
    state.failed_scopes.update(map(_frames, failed_scopes))
    if choices:
        state.failed_scope_choices = {
            _frames(scope): FailedScopeChoices(frozenset(edges), condition)
            for scope, edges, condition in choices
        }
    state.ready.extend(map(_key, ready))
    state.runnable.update(dict.fromkeys(map(_key, runnable)))
    for key, (node_status, activations) in tables.get("occurrences", ()):
        node_id, scope = _key(key)
        occurrence = Occurrence(
            node_id, scope, node_status, tuple(map(_restore_activation, activations))
        )
        state.occurrences[occurrence.id] = occurrence
        route_pending = (
            frame is not None
            and frame[0] in ("route", "failure")
            and _key(frame[1]) == occurrence.id
        )
        for depth in range(1, len(scope) + 1):
            prefix = scope[:depth]
            state.by_scope[prefix].add(occurrence.id)
            if node_status in ("ready", "running") or route_pending:
                state.active_by_scope[prefix] += 1
        for activation in occurrence.activations:
            state._retain(activation)
    for key, (target, activation, failed) in tables.get("resolutions", ()):
        edge, scope = _key(key)
        value = EdgeResolution(
            edge, target, scope, _restore_activation(activation), failed
        )
        state.resolutions[value.id] = value
        state._retain(value.activation)
        if state.uses_loops:
            state.loop_inputs[target, scope] += 1
        else:
            state.dag_inputs[target] += 1
    for key, item in tables.get("boundaries", ()):
        region, scope, edge = key
        value = LoopBoundaryResolution(
            region, _frames(scope), edge, _restore_activation(item)
        )
        state.boundaries[value.id] = value
        state._retain(value.activation)
    state.dag_failed_inputs.update(tables.get("dag_failed_inputs", ()))
    state.loop_failed_entries.update(
        (_key(key), frozenset(edges))
        for key, edges in tables.get("loop_failed_entries", ())
    )
    state.outputs.update(
        (_key(key), _restore_value(item, ir.node(key[0]).output_contract))
        for key, item in tables.get("outputs", ())
    )
    for key, item in tables.get("executions", ()):
        node_key = _key(key)
        remaining, index, inputs, output, context, size, failure = item
        node = ir.node(key[0])
        execution = NodeExecution(
            _load_value(inputs, node.contract.input)
            if size is None
            else [UNSET] * size,
            _restore_value(context) if context else EMPTY_CONTEXT,
            remaining,
            None if size is None else [None] * size,
            next_index=index,
            output=_load_value(output, node.unit_output_contract),
        )
        if failure:
            execution.failure = _restore_failure(failure)
            execution.abandon()
        state.executions[node_key] = execution
    for table in ("input", "output"):
        for (key, index), value in tables.get(table, ()):
            execution = state.executions[_key(key)]
            if execution.abandoned:
                continue
            node = ir.node(key[0])
            if table == "input":
                execution.inputs[index] = _restore_value(value, node.contract.input)
            else:
                execution.outputs[index] = _restore_value(
                    value, node.unit_output_contract
                )

    if frame is not None:
        kind, ident, args = frame
        key = _key(ident)
        node = ir.node(key[0])
        if kind in ("finish", "complete", "route"):
            args = (_restore_value(args[0], node.output_contract), *args[1:])
        elif kind == "prepared":
            arg, context = args
            if node.definition.map and arg:
                arg = ([_restore_value(item, node.contract.input) for item in arg[0]],)
            elif arg:
                arg = (_restore_value(arg[0], node.contract.input),)
            args = arg, _restore_value(context) if context else EMPTY_CONTEXT
        recorder.frame = kind, _identity(key), args
        if kind in (
            "finish",
            "complete",
            "route",
            "aggregate",
            "failure",
            "finish_failed",
        ):
            recorder.frame_execution = state.executions.pop(key, None)
    recorder.finished.update(dict.fromkeys(map(_key, finished)))
    recorder.attach(state, ir, recorder.identity)
    if recorder.frame_execution is not None:
        recorder.start_execution(_key(recorder.frame[1]), recorder.frame_execution)
        if recorder.frame_execution.outputs is not None:
            for (ident, index), _ in tables.get("output", ()):
                key = _key(ident)
                if key == _key(recorder.frame[1]):
                    recorder.map_cell(
                        "output", key, index, recorder.frame_execution.outputs[index]
                    )
    for key, execution in state.executions.items():
        if execution.outputs is not None:
            recorder.start_execution(key, execution)
            for (ident, index), item in tables.get("output", ()):
                if key == _key(ident):
                    recorder.map_cell("output", key, index, execution.outputs[index])
    for (ident, _index), item in sorted(
        tables.get("work", ()), key=lambda row: (row[1][0] != "claimed", row[1][1])
    ):
        key = _key(ident)
        stage, order, unit_record, details = item
        node = ir.node(key[0])
        execution = state.executions[key]
        unit = _load_unit(node, unit_record)
        if stage == "waiting":
            suspension_id, target, request, output, source = details
            if fork:
                from uuid import uuid4

                suspension_id = uuid4().hex
            output = _restore_value(output, node.continuations[target].inputs[0])
            source = None if source is None else UserEventCall(**source)
            state.suspensions[suspension_id] = WaitingSegment(
                key, unit, target, output, source
            )
            state.observation.suspensions[suspension_id] = SuspensionInfo(
                suspension_id, _restore_value(request)
            )
            if execution.suspensions is None:
                execution.suspensions = set()
            execution.suspensions.add(suspension_id)
            recorder.wait(
                key,
                unit,
                suspension_id,
                target,
                _restore_value(request),
                output,
                source,
            )
        elif stage == "retry":
            deadline, relative_order = details
            state.retries.append((deadline, relative_order, key, unit))
            state.retry_order = max(state.retry_order, relative_order)
            execution.delayed += 1
            recorder.set_work(key, unit, "retry", *details)
        elif stage == "claimed":
            recorder.claimed.append((key, unit))
            recorder.set_work(key, unit, "claimed")
        else:
            execution.enqueue(unit)
            state.runnable[key] = None
            recorder.set_work(key, unit, "pending")
        recorder.order = max(order, recorder.order)
    for key, execution in state.executions.items():
        if (
            not execution.abandoned
            and execution.outputs is not None
            and execution.next_index < len(execution.outputs)
        ):
            state.runnable[key] = None
    recorder.restoring = True
    recorder.cancel_on_drive = status == "cancelling"
    recorder.terminal_failure = image.get("terminal_failure", False)
    return state


def restore(
    workflow: Workflow | WorkflowIR,
    history: Iterable[bytes],
    *,
    version: str,
    target: int | None = None,
    fork: bool = False,
    event_sink: EventSink | None = None,
    recorder: RecoveryRecorder | None = None,
) -> Invocation:
    """Restore or fork a recorded commit without starting an event loop driver."""
    from uuid import uuid4

    from .runtime import Invocation

    last, image, _ = rebuild(history, target)
    ir = (
        workflow
        if isinstance(workflow, WorkflowIR)
        else WorkflowCompiler().compile(workflow)
    )
    if (
        version != last["version"]
        or (recorder is not None and version != recorder.version)
        or (_fingerprint(ir) != last["binding"])
    ):
        raise ValueError("Recovery workflow or explicit version is incompatible.")
    experiment = recorder or RecoveryRecorder("delta", version, None)
    invocation = Invocation.__new__(Invocation)
    invocation._id = experiment.identity = uuid4().hex if fork else last["id"]
    invocation._active = invocation._owner = invocation._terminal = None
    state = _restore_state(ir, image, experiment, fork)
    invocation._state = state
    invocation._ir = ir
    status = state.observation.status
    if status not in _LIVE:
        invocation._terminal = InvocationResult(
            invocation.id, InvocationState(state.observation)
        )
        invocation._state = invocation._ir = None
        return invocation
    invocation._configure_events(state, event_sink)
    experiment.sequence = 0 if fork else last["commit"]
    if recorder is not None and not fork:
        experiment.image = image
        experiment.committed = set(image)
        experiment.force_full = True
    if state.events is not None:
        from time import monotonic_ns

        from .._event_recording import NodeTrace

        state.events.sequence = 0 if fork else image["progress"][-2]
        traces = dict.fromkeys(state.executions)
        if experiment.frame is not None and experiment.frame[0] in (
            "start",
            "prepared",
            "prepare_failed",
            "aggregate",
            "finish",
            "complete",
            "finish_failed",
        ):
            traces[_key(experiment.frame[1])] = None
        for key in traces:
            trace = state.events.nodes[key] = NodeTrace(
                state.events, key, monotonic_ns()
            )
            for index, (_, _, item, _) in experiment.work.get(key, {}).items():
                trace.save_progress(index, item[2])
    if state.user_events is not None:
        state.user_events.sequence = 0 if fork else image["progress"][-1]
    if recorder is not None and fork:
        recorder.commit("fork")
    return invocation
