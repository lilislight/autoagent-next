"""Drive one invocation and commit graph transitions on its owning event loop."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from heapq import heappush
from time import perf_counter_ns
from typing import Any, Self
from uuid import uuid4

from .._event_recording import (
    CallTrace,
    EventRecorder,
    NodeTrace,
    RoutingTrace,
    call_identity,
    event_exception,
    seconds_ns,
)
from .._timing import deadline_timeout, duration_ns
from .._user_event_recording import UserEventCall, UserEventRecorder
from ..compiler import WorkflowCompiler, WorkflowIR
from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import (
    CheckpointError,
    ContractError,
    ErrorInfo,
    InvocationControlError,
    LoopControlError,
    WorkflowNoOutput,
    WorkflowStalled,
    error_code,
)
from ..events import (
    _NO_DATA,
    RuntimeEventHandler,
    RuntimeEventLevel,
    RuntimeEventTiming,
    RuntimeEventType,
    _check_event_handler,
    _runtime_level,
)
from ..executor.hooks import call_hook
from ..executor.node import finish_map, prepare_input
from ..executor.unit import (
    ExecutionFailure,
    SegmentSuspension,
    cancel_tasks,
    execute_segment,
    retry_delay,
)
from ..scheduler import dag, loop
from ..scheduler.models import OccurrenceKey
from ..scheduler.quiescence import check_quiescence
from ..suspension import _current, _isolated_invocation, _SlotAccess
from ..user_events import UserEventHandler
from ..values import (
    EMPTY_BINDINGS,
    prepare_bindings,
    prepare_context,
    prepare_context_patch,
)
from ..workflow import (
    ConditionContext,
    ContextPatch,
    OutputBinding,
    OutputBindingContext,
    Workflow,
)
from . import checkpoint as _checkpoint
from .result import (
    InvocationResult,
    InvocationState,
    InvocationStatus,
    ObservationChanges,
    SuspensionID,
    SuspensionInfo,
)
from .state import (
    NodeExecution,
    Occurrence,
    RuntimeState,
    Unit,
    WaitingSegment,
    retains_suspended_input,
)

_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _Drive:
    boundary: asyncio.Future[InvocationResult]
    completions: asyncio.Queue[asyncio.Task[Any] | None] = field(
        default_factory=asyncio.Queue
    )
    tasks: dict[asyncio.Task[Any], OccurrenceKey] = field(default_factory=dict)
    maps: defaultdict[OccurrenceKey, set[asyncio.Task[Any]]] = field(
        default_factory=lambda: defaultdict(set)
    )
    cancelled: set[asyncio.Task[Any]] = field(default_factory=set)

    def wake(self) -> None:
        self.completions.put_nowait(None)

    def submit(
        self,
        state: RuntimeState,
        node: NodeIR,
        key: OccurrenceKey,
        execution: NodeExecution,
        unit: int | Unit,
    ) -> None:
        task = asyncio.create_task(_run_slot(state, self, key, node, execution, unit))
        self.tasks[task] = key
        if node.definition.map is not None:
            self.maps[key].add(task)
        execution.active += 1
        task.add_done_callback(self.completions.put_nowait)

    def take(self, task: asyncio.Task[Any]) -> OccurrenceKey:
        key = self.tasks.pop(task)
        self.cancelled.discard(task)
        if key in self.maps:
            workers = self.maps[key]
            workers.remove(task)
            if not workers:
                del self.maps[key]
        return key

    def cancel_map(self, key: OccurrenceKey) -> None:
        current = asyncio.current_task()
        for task in self.maps[key]:
            if task is not current:
                task.cancel()
                self.cancelled.add(task)


class Invocation:
    """One workflow execution driven by its caller."""

    def __init__(
        self,
        workflow: Workflow | WorkflowIR,
        *,
        invocation_id: str | None = None,
        input: Any = UNSET,
        context: Mapping[str, Any] | None = None,
        entry: str | None = None,
        bindings: Mapping[str, Any] | None = None,
        runtime_event_handler: RuntimeEventHandler | None = None,
        user_event_handler: UserEventHandler | None = None,
        runtime_event_level: RuntimeEventLevel = "standard",
    ) -> None:
        with _isolated_invocation():
            if invocation_id is not None and (
                not isinstance(invocation_id, str) or not invocation_id.strip()
            ):
                raise ValueError("Invocation ID must be a non-empty string.")
            ir = _compile(workflow)
            entry_id = _entry(ir, entry)
            self._id = uuid4().hex if invocation_id is None else invocation_id
            self._ir: WorkflowIR | None = ir
            captured_input = _entry_input(ir.node(entry_id), input)
            captured_context = prepare_context(context)
            self._state: RuntimeState | None = RuntimeState(
                ir,
                entry_id,
                captured_input,
                captured_context,
            )
            self._state.bindings = prepare_bindings(bindings)
            self._terminal: InvocationResult | None = None
            self._owner: asyncio.AbstractEventLoop | None = None
            self._active: _Drive | None = None
            self._managing = False
            self._settling = 0
            if runtime_event_handler is None and user_event_handler is None:
                return
            self._settling += 1
            try:
                self._configure_events(
                    runtime_event_handler,
                    user_event_handler,
                    runtime_event_level,
                    ir,
                    entry_id,
                    captured_input,
                    captured_context,
                )
            finally:
                self._settling -= 1

    def _configure_events(
        self,
        runtime_event_handler: RuntimeEventHandler | None,
        user_event_handler: UserEventHandler | None,
        runtime_event_level: RuntimeEventLevel,
        ir: WorkflowIR,
        entry_id: str,
        captured_input: Any,
        captured_context: dict[str, Any],
    ) -> None:
        if user_event_handler is not None:
            _check_event_handler(user_event_handler, "user_event_handler")
            self._state.user_events = UserEventRecorder(self.id, user_event_handler)
        if runtime_event_handler is not None:
            _check_event_handler(runtime_event_handler, "runtime_event_handler")
            events = self._state.events = EventRecorder(
                self.id, runtime_event_handler, _runtime_level(runtime_event_level)
            )
            started = perf_counter_ns()
            data = _NO_DATA
            if events.full:
                values = {"context": captured_context.copy()}
                if captured_input is not UNSET:
                    values["input"] = captured_input
                data = values
            events.emit(
                "InvocationCreated",
                {"workflow_id": ir.workflow_id, "entry_node_id": entry_id},
                data=data,
                started=started,
            )

    @property
    def id(self) -> str:
        return self._id

    @property
    def result(self) -> InvocationResult:
        """Read the current live observation or the final settled result."""
        if self._terminal is not None:
            return self._terminal
        if self._state is None:
            raise InvocationControlError(
                "Cannot read the result of an unloaded invocation."
            )
        return InvocationResult(self._id, InvocationState(self._state.observation))

    def checkpoint(self) -> dict[str, Any]:
        """Capture a stable invocation's logical state with native business values."""
        with _isolated_invocation():
            state = self._stable_state("checkpoint")
            self._managing = True
            try:
                return _checkpoint.capture(state, self._ir, self.id)
            finally:
                self._managing = False

    def unload(self) -> None:
        """Release all runtime state of a stable invocation."""
        with _isolated_invocation():
            state = self._stable_state("unload")
            self._state = self._owner = None
            state.bindings = EMPTY_BINDINGS
            if (changes := state.observation.changes) is not None:
                changes.close()
                state.observation.changes = None

    def load(
        self,
        checkpoint: dict[str, Any],
        *,
        workflow: Workflow | WorkflowIR | None = None,
        bindings: Mapping[str, Any] | None = None,
        runtime_event_handler: RuntimeEventHandler | None = None,
        user_event_handler: UserEventHandler | None = None,
        runtime_event_level: RuntimeEventLevel = "standard",
    ) -> Self:
        """Rebuild this unloaded invocation from a matching checkpoint."""
        with _isolated_invocation():
            self._check_management("load")
            if self._state is not None or self._terminal is not None:
                raise InvocationControlError(
                    "Cannot load a checkpoint into a resident invocation."
                )
            self._managing = True
            try:
                value = _checkpoint.read(checkpoint)
                if value["invocation_id"] != self.id:
                    raise CheckpointError(
                        "Checkpoint Invocation ID does not match the unloaded invocation."
                    )
                if (value["workflow_id"], value["workflow_version"]) != (
                    self._ir.workflow_id,
                    self._ir.version,
                ):
                    raise CheckpointError(
                        "Checkpoint Workflow ID or Version does not match the unloaded invocation."
                    )
                ir = self._ir if workflow is None else _compile(workflow)
                state = _checkpoint.restore(
                    value,
                    ir,
                    runtime_event_handler,
                    user_event_handler,
                    runtime_event_level,
                )
                state.bindings = prepare_bindings(bindings)
                self._ir, self._state = ir, state
                return self
            finally:
                self._managing = False

    @classmethod
    def from_checkpoint(
        cls,
        workflow: Workflow | WorkflowIR,
        checkpoint: dict[str, Any],
        *,
        bindings: Mapping[str, Any] | None = None,
        runtime_event_handler: RuntimeEventHandler | None = None,
        user_event_handler: UserEventHandler | None = None,
        runtime_event_level: RuntimeEventLevel = "standard",
    ) -> Self:
        """Build a parked invocation from a checkpoint without running its workflow."""
        with _isolated_invocation():
            value = _checkpoint.read(checkpoint)
            ir = _compile(workflow)
            state = _checkpoint.restore(
                value,
                ir,
                runtime_event_handler,
                user_event_handler,
                runtime_event_level,
            )
            state.bindings = prepare_bindings(bindings)
            result = cls.__new__(cls)
            result._id = value["invocation_id"]
            result._ir = ir
            result._state = state
            result._terminal = result._owner = result._active = None
            result._managing = False
            result._settling = 0
            return result

    def _check_management(self, operation: str) -> None:
        if self._managing:
            raise InvocationControlError(
                f"Cannot {operation} during checkpoint or load."
            )

    def _stable_state(self, operation: str) -> RuntimeState:
        self._check_management(operation)
        state = self._state
        if (
            state is None
            or self._active is not None
            or self._settling
            or state.observation.status not in ("created", "paused", "suspended")
        ):
            raise InvocationControlError(
                f"Cannot {operation} outside a resident stable boundary."
            )
        if self._owner is not None:
            try:
                owner = asyncio.get_running_loop()
            except RuntimeError:
                owner = None
            self._check_owner(operation, owner)
        return state

    async def watch(self) -> AsyncIterator[InvocationResult]:
        """Yield the latest observation on public changes, then the final result."""
        if self._terminal is not None:
            yield self._terminal
            return
        if self._state is None:
            raise InvocationControlError("Cannot watch an unloaded invocation.")

        owner = asyncio.get_running_loop()
        self._check_owner("watch", owner)
        observation = self._state.observation
        if observation.changes is None:
            observation.changes = ObservationChanges()
        changes = observation.changes
        del observation
        while self._terminal is None and not changes.closed:
            revision = changes.revision
            yield self.result
            if changes.closed:
                return
            if asyncio.get_running_loop() is not owner:
                raise InvocationControlError(
                    "Cannot continue watching on a different event loop."
                )
            self._check_owner("watch", owner)
            await changes.wait(revision)
        if not changes.closed:
            yield self._terminal

    async def run(self) -> InvocationResult:
        """Drive a created, paused, or suspended invocation to a stable boundary."""
        with _isolated_invocation():
            owner, state = self._admit("run", ("created", "paused", "suspended"))
            return await self._drive(owner, state)

    async def pause(self) -> InvocationResult:
        """Stop admitting segments and wait for a safe boundary."""
        with _isolated_invocation():
            _, state = self._admit("pause", ("running", "suspended"))
            if state.observation.status == "suspended":
                return self._publish_boundary(state, self._finish(state, "paused"))
            state.observation.set_status("pausing")
            drive = self._active
            drive.wake()
            return await asyncio.shield(drive.boundary)

    async def cancel(self) -> InvocationResult:
        """Terminate execution and preserve previously committed products."""
        with _isolated_invocation():
            _, state = self._admit(
                "cancel", ("created", "running", "pausing", "paused", "suspended")
            )
            self._begin_cancellation(state)
            drive = self._active
            if drive is None:
                try:
                    state.discard_execution()
                except BaseException as exc:
                    self._publish_boundary(
                        state, self._finish(state, "failed", error=exc), error=exc
                    )
                    raise
                return self._publish_boundary(state, self._finish(state, "cancelled"))
            drive.wake()
            return await asyncio.shield(drive.boundary)

    async def resume(self, responses: Mapping[SuspensionID, Any]) -> InvocationResult:
        """Atomically accept responses and wait for the resulting drive boundary."""
        with _isolated_invocation():
            owner, state, batch = self._response_batch(
                "resume", ("running", "paused", "suspended"), responses
            )
            del responses
            drive = self._active
            if drive is None:
                driving = self._drive(owner, state, batch)
                del batch
                return await driving
            self._accept_responses(state, batch)
            del batch
            return await asyncio.shield(drive.boundary)

    def respond(self, responses: Mapping[SuspensionID, Any]) -> None:
        """Atomically stage responses without driving or waiting for execution."""
        with _isolated_invocation():
            _, state, batch = self._response_batch(
                "respond", ("running", "pausing", "paused", "suspended"), responses
            )
            self._accept_responses(state, batch)

    def _response_batch(
        self,
        operation: str,
        allowed: tuple[InvocationStatus, ...],
        responses: Mapping[SuspensionID, Any],
    ) -> tuple[asyncio.AbstractEventLoop, RuntimeState, dict[SuspensionID, Any]]:
        owner, state = self._admit(operation, allowed)
        self._settling += 1
        try:
            batch = self._validate_responses(operation, allowed, responses, state)
        finally:
            self._settling -= 1
        return owner, state, batch

    def _validate_responses(
        self,
        operation: str,
        allowed: tuple[InvocationStatus, ...],
        responses: Mapping[SuspensionID, Any],
        state: RuntimeState,
    ) -> dict[SuspensionID, Any]:
        if not isinstance(responses, Mapping):
            raise InvocationControlError(
                f"{operation.capitalize()} requires a non-empty response mapping."
            )

        batch: dict[SuspensionID, Any] = {}
        for suspension_id, response in responses.items():
            if not isinstance(suspension_id, str) or suspension_id in batch:
                raise InvocationControlError(
                    f"{operation.capitalize()} requires distinct suspension IDs."
                )
            if suspension_id not in state.suspensions:
                raise InvocationControlError(
                    f"Unknown suspension ID {suspension_id!r}."
                )
            batch[suspension_id] = response

        if not batch:
            raise InvocationControlError(
                f"{operation.capitalize()} requires a non-empty response mapping."
            )

        # Mapping iteration can call user code. Check that targets and admission
        # still hold before committing anything.
        self._admit(operation, allowed)
        for suspension_id in batch:
            if suspension_id not in state.suspensions:
                raise InvocationControlError(
                    f"Unknown suspension ID {suspension_id!r}."
                )
        return batch

    def _accept_responses(
        self, state: RuntimeState, batch: dict[SuspensionID, Any]
    ) -> None:
        self._settling += 1
        try:
            self._commit_responses(state, batch)
        finally:
            self._settling -= 1

    def _commit_responses(
        self, state: RuntimeState, batch: dict[SuspensionID, Any]
    ) -> None:
        ir = self._ir
        events = state.events
        ready_ns = perf_counter_ns() if events is not None and events.standard else None
        user_responses = None
        for suspension_id, response in batch.items():
            waiting = state.suspensions.pop(suspension_id)
            del state.observation.suspensions[suspension_id]
            execution = state.executions[waiting.occurrence]
            execution.suspensions.remove(suspension_id)
            waiting.unit.continuation = waiting.continuation, waiting.output, response
            execution.enqueue(waiting.unit)
            state.runnable[waiting.occurrence] = None
            if ready_ns is not None:
                events.nodes[waiting.occurrence].accept_response(
                    waiting.unit.index, ready_ns
                )
            mappers = (
                ir.node(waiting.occurrence[0]).user_events
                if state.user_events is not None
                else None
            )
            if mappers is not None and mappers.responded is not None:
                if user_responses is None:
                    user_responses = []
                user_responses.append(
                    (
                        suspension_id,
                        waiting.occurrence,
                        waiting.continuation,
                        UserEventCall(
                            waiting.unit.index,
                            waiting.unit.attempt,
                            waiting.unit.segment - 1,
                            waiting.handler_name,
                        ),
                    )
                )
        del waiting
        if state.observation.status == "running":
            # Accepted continuations can run even if event delivery is interrupted.
            self._active.wake()
        state.observation.publish()
        if events is not None:
            started = perf_counter_ns()
            events.emit(
                "SuspensionResponded",
                {"suspension_ids": tuple(batch)},
                data=batch if events.full else _NO_DATA,
                started=started,
            )
        if user_responses is not None:
            for suspension_id, key, continuation, user_call in user_responses:
                state.user_events.map(
                    ir.node(key[0]).user_events.responded,
                    "responded",
                    key,
                    batch[suspension_id],
                    call=user_call,
                    suspension_id=suspension_id,
                    continuation_name=continuation,
                )

    def _admit(
        self, operation: str, allowed: tuple[InvocationStatus, ...]
    ) -> tuple[asyncio.AbstractEventLoop, RuntimeState]:
        self._check_management(operation)
        state = self._state
        if state is None and self._terminal is None:
            raise InvocationControlError(f"Cannot {operation} an unloaded invocation.")
        status = (
            state.observation.status
            if state is not None
            else self._terminal.state.status
        )
        if status not in allowed:
            raise InvocationControlError(
                f"Cannot {operation} an invocation in state {status!r}."
            )
        try:
            owner = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise InvocationControlError(
                f"Cannot {operation} outside a running event loop."
            ) from exc
        self._check_owner(operation, owner)
        return owner, state

    def _check_owner(
        self, operation: str, loop: asyncio.AbstractEventLoop | None
    ) -> None:
        if self._owner is not None and self._owner is not loop:
            raise InvocationControlError(
                f"Cannot {operation} outside the owning event loop."
            )

    def _begin_cancellation(self, state: RuntimeState) -> None:
        state.invalidate_suspensions()
        state.observation.set_status("cancelling")

    def _finish(
        self,
        state: RuntimeState,
        status: InvocationStatus,
        *,
        error: BaseException | None = None,
    ) -> InvocationResult:
        observation = state.observation
        observation.status = status
        if status in ("paused", "suspended"):
            result = InvocationResult(self.id, InvocationState(observation.boundary()))
        else:
            observation.exit_ids = tuple(
                key for key in observation.exit_ids if key in observation.outputs
            )
            result = InvocationResult(self.id, InvocationState(observation))
            self._terminal = result
            self._ir = self._state = self._owner = None
            state.bindings = EMPTY_BINDINGS
        drive, self._active = self._active, None
        if drive is not None:
            if error is None:
                drive.boundary.set_result(result)
            else:
                drive.boundary.set_exception(error)
                drive.boundary.exception()
        observation.publish()
        if self._terminal is not None:
            observation.changes = None
        return result

    async def _drive(
        self,
        owner: asyncio.AbstractEventLoop,
        state: RuntimeState,
        responses: dict[SuspensionID, Any] | None = None,
    ) -> InvocationResult:
        ir = self._ir
        previous = state.observation.status
        first = previous == "created"
        self._owner = owner
        drive = self._active = _Drive(owner.create_future())
        scheduler = loop if state.uses_loops else dag
        try:
            try:
                state.observation.set_status("running")
                if responses is not None:
                    # Reentrant controls see this drive before acceptance events
                    # can run user code. No segments have been admitted yet.
                    self._accept_responses(state, responses)
                    del responses
                if (events := state.events) is not None:
                    if first:
                        events.emit("InvocationStarted")
                    else:
                        events.emit("InvocationResumed", {"previous_status": previous})
                if first:
                    state.apply(scheduler.initialize(ir, state))
                    _logger.debug(
                        "Started workflow %s invocation %s", ir.workflow_id, self.id
                    )
                status = await _drive_segments(ir, state, drive)
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    self._begin_cancellation(state)
                try:
                    await _cleanup(state, drive)
                except asyncio.CancelledError:
                    # The original defect or driver cancellation takes precedence.
                    pass
                raise
            if status not in ("paused", "suspended"):
                await _cleanup(state, drive)
                if state.observation.status == "cancelling":
                    status = "cancelled"
            result = self._finish(state, status)
        except asyncio.CancelledError:
            self._publish_boundary(state, self._finish(state, "cancelled"), native=True)
            raise
        except BaseException as exc:
            self._publish_boundary(
                state, self._finish(state, "failed", error=exc), error=exc
            )
            raise
        return self._publish_boundary(state, result)

    def _publish_boundary(
        self,
        state: RuntimeState,
        result: InvocationResult,
        *,
        error: BaseException | None = None,
        native: bool = False,
    ) -> InvocationResult:
        if state.events is None:
            return result
        self._settling += 1
        try:
            return _publish_boundary(state, result, error=error, native=native)
        finally:
            self._settling -= 1


def _compile(workflow: Workflow | WorkflowIR) -> WorkflowIR:
    return (
        workflow
        if isinstance(workflow, WorkflowIR)
        else WorkflowCompiler().compile(workflow)
    )


_BOUNDARY_EVENTS: dict[InvocationStatus, RuntimeEventType] = {
    "paused": "InvocationPaused",
    "suspended": "InvocationSuspended",
    "completed": "InvocationCompleted",
    "failed": "InvocationFailed",
    "cancelled": "InvocationCancelled",
}


def _publish_boundary(
    state: RuntimeState,
    result: InvocationResult,
    *,
    error: BaseException | None = None,
    native: bool = False,
) -> InvocationResult:
    events = state.events
    if events is None:
        return result
    status = result.state.status
    if status in ("paused", "suspended"):
        events.emit(_BOUNDARY_EVENTS[status])
        return result
    reason = None
    payload = None
    if status == "failed":
        reason = "invocation_failed" if error is None else "runtime_error"
        payload = {"errors": result.errors}
        if error is not None:
            payload["terminal_error"] = event_exception(error)
    elif status == "cancelled":
        payload = {"reason": "native_cancellation" if native else "cancel"}
        reason = "invocation_cancelled"
    for key in tuple(events.nodes):
        events.end_node(key, "NodeCancelled", {"reason": reason} if reason else None)
    started = perf_counter_ns()
    timing = RuntimeEventTiming(
        elapsed_ns=None if events.created_ns is None else started - events.created_ns,
        event_overhead_ns=events.overhead_ns,
    )
    data = (
        {key: state.observation.outputs[key] for key in result.outputs}
        if events.full
        else _NO_DATA
    )
    events.emit(
        _BOUNDARY_EVENTS[status], payload, timing=timing, data=data, started=started
    )
    return result


async def _cleanup(state: RuntimeState, drive: _Drive) -> None:
    def native_cancel() -> None:
        state.observation.set_status("cancelling")

    try:
        state.discard_execution()
        if (events := state.events) is not None:
            reason = (
                "invocation_cancelled"
                if state.observation.status == "cancelling"
                else "invocation_abandoned"
            )
            events.begin_cancelling_nodes(reason)
    finally:
        try:
            await cancel_tasks(
                drive.tasks, already_cancelled=drive.cancelled, on_cancel=native_cancel
            )
        finally:
            drive.tasks.clear()
            drive.maps.clear()
            drive.cancelled.clear()
            while not drive.completions.empty():
                drive.completions.get_nowait()


async def _drive_segments(
    ir: WorkflowIR, state: RuntimeState, drive: _Drive
) -> InvocationStatus:
    errors = state.observation.errors
    fail_fast = ir.failure_policy == "fail_fast"
    key: OccurrenceKey | None = None
    try:
        while state.observation.status != "cancelling" and not (errors and fail_fast):
            if state.observation.status == "running":
                if state.retries:
                    state.activate_due_retries(perf_counter_ns())
                # An empty Map can finalize during admission and ready new nodes.
                for _ in range(len(state.ready)):
                    if (
                        not state.ready
                        or state.observation.status != "running"
                        or (errors and fail_fast)
                    ):
                        break
                    key = state.ready.popleft()
                    _start_node(ir, state, key)
                if state.observation.status == "running" and not (errors and fail_fast):
                    _admit_segments(ir, state, drive)
            if state.observation.status == "cancelling" or (errors and fail_fast):
                break

            if state.observation.status == "pausing" and not drive.tasks:
                break

            if state.ready and state.observation.status == "running":
                await asyncio.sleep(0)
                if drive.completions.empty():
                    continue
            if not drive.completions.empty():
                task = drive.completions.get_nowait()
            elif state.retries and state.observation.status == "running":
                try:
                    async with deadline_timeout(state.retries[0][0]):
                        task = await drive.completions.get()
                except TimeoutError:
                    continue
            elif drive.tasks:
                task = await drive.completions.get()
            else:
                break

            while True:
                if state.observation.status == "cancelling":
                    break
                if task is not None:
                    key = drive.tasks[task]
                    _settle_slot(ir, state, drive, task)
                    del task
                if (errors and fail_fast) or drive.completions.empty():
                    break
                task = drive.completions.get_nowait()

        if state.observation.status == "cancelling":
            return "cancelled"
        pausing = state.observation.status == "pausing"
        if (
            pausing
            and not (errors and fail_fast)
            and (state.ready or state.runnable or state.retries)
        ):
            return "paused"
        if not errors or ir.failure_policy == "continue_running_branch":
            check_quiescence(ir, state)
        if not (errors and fail_fast):
            if any(
                execution.remaining != len(execution.suspensions or ())
                for execution in state.executions.values()
            ):
                raise WorkflowStalled(
                    "An unfinished node has work without a runnable or suspended segment."
                )
            if state.suspensions:
                return "paused" if pausing else "suspended"
        if not errors and not state.observation.outputs:
            raise WorkflowNoOutput("No structural exit completed.")
    except (LoopControlError, WorkflowNoOutput, WorkflowStalled) as exc:
        info = _failure_info(exc, key)
        errors.append(info)
        state.invalidate_suspensions()
        if state.events is not None and not isinstance(exc, WorkflowNoOutput):
            state.events.emit(
                "SchedulerFailed",
                {
                    "node_id": info.node_id,
                    "scope": key[1] if info.node_id is not None else None,
                    "error": info,
                },
            )
        state.observation.publish()
    return "failed" if errors else "completed"


def _start_node(ir: WorkflowIR, state: RuntimeState, key: OccurrenceKey) -> None:
    node = ir.node(key[0])
    occurrence = state.occurrences[key]
    occurrence.status = "running"
    if (parked := state.parked_events) is not None:
        parked.consume_ready(key)
    events = state.events
    trace = None
    if events is not None:
        events.start_node(key, occurrence.activations)
        if events.standard:
            trace = events.nodes[key]
    if state.observation.status == "cancelling":
        state.executions[key] = NodeExecution(UNSET, 1)
        return
    try:
        prepared = _prepare_node(node, occurrence, state, trace)
    except ExecutionFailure as exc:
        if state.observation.status == "cancelling":
            state.executions[key] = NodeExecution(UNSET, 1)
            return
        _node_failed(ir, state, key, exc)
        return
    if state.observation.status == "cancelling":
        state.executions[key] = NodeExecution(UNSET, 1)
        return

    if node.definition.map is None:
        execution = NodeExecution(prepared, 1)
    elif prepared:
        # Without aggregation, Map clears finished input slots in place.
        # Copy the top-level list so Core never mutates shared or published lists.
        slots = list(prepared) if node.definition.map.aggregate is None else prepared
        execution = NodeExecution(slots, len(prepared), [None] * len(prepared))
    else:
        _complete_node(ir, state, key, node, None, NodeExecution(prepared, 0, []))
        return
    state.executions[key] = execution
    state.runnable[key] = None
    if trace is not None:
        trace.units_ready_ns = perf_counter_ns()
        events.charge(trace.units_ready_ns, trace)


def _take_unit(execution: NodeExecution) -> int | Unit | None:
    """Claim a pending record or the index of a fresh unit."""
    if execution.pending:
        return execution.pending.popleft()
    size = len(execution.outputs) if execution.outputs is not None else 1
    index = execution.next_index
    if index == size:
        return None
    execution.next_index += 1
    return index


def _admit_segments(ir: WorkflowIR, state: RuntimeState, drive: _Drive) -> None:
    while state.runnable and state.observation.status == "running":
        key, _ = state.runnable.popitem(last=False)
        node, execution = ir.node(key[0]), state.executions[key]
        options = node.definition.map
        limit = options.max_concurrency if options is not None else 1
        while (
            state.observation.status == "running"
            and not execution.abandoned
            and execution.active < limit
            and (unit := _take_unit(execution)) is not None
        ):
            drive.submit(state, node, key, execution, unit)


async def _run_slot(
    state: RuntimeState,
    drive: _Drive,
    key: OccurrenceKey,
    node: NodeIR,
    execution: NodeExecution,
    unit: int | Unit,
) -> None:
    options = node.definition.map
    timeout = node.definition.timeout
    initial_budget = None if timeout is None else timeout.seconds
    steps = 0
    events = state.events
    user_events = state.user_events
    mappers = node.user_events if user_events is not None else None
    chunk_mapper = call_mapper = suspend_mapper = None
    if mappers is not None:
        chunk_mapper = mappers.chunk
        call_mapper = mappers.call_output
        suspend_mapper = mappers.suspended
    trace = events.nodes[key] if events is not None else None
    call = None
    if trace is not None:
        trace.active_slots += 1
        if events.standard:
            bookkeeping = perf_counter_ns()
            call = CallTrace(trace)
            events.charge(bookkeeping, trace)
    aborted = (
        (lambda: execution.abandoned or state.observation.status == "cancelling")
        if call is not None
        else None
    )
    access = _SlotAccess(asyncio.current_task(), state.bindings)
    token = _current.set(access)
    try:
        while not execution.abandoned and state.observation.status != "cancelling":
            fresh = type(unit) is int
            if fresh:
                index, budget, continuation = unit, initial_budget, None
            else:
                index, budget, continuation = unit.index, unit.budget, unit.continuation
                unit.continuation = None
                if (parked := state.parked_events) is not None:
                    parked.consume_unit(key, index)
            segment_index = 1 if fresh else unit.segment
            handler_name = None if continuation is None else continuation[0]
            if call is not None:
                bookkeeping = perf_counter_ns()
                queued = trace.units_ready_ns if fresh else trace.take_progress(index)
                call.prepare(
                    index,
                    1 if fresh else unit.attempt,
                    segment_index,
                    handler_name,
                    queued,
                )
                events.charge(bookkeeping, trace)
            user_call = on_chunk = None
            if chunk_mapper is not None:
                handler = (
                    node.entry
                    if handler_name is None
                    else node.continuations[handler_name]
                )
                if handler.stream_kind is not None:
                    user_call = UserEventCall(
                        index,
                        1 if fresh else unit.attempt,
                        segment_index,
                        handler_name,
                    )
                    on_chunk = partial(
                        user_events.map, chunk_mapper, "chunk", key, call=user_call
                    )
            segment = execute_segment(
                node,
                execution.inputs[index] if options is not None else execution.inputs,
                state.context,
                budget,
                continuation,
                access,
                call,
                on_chunk,
                aborted,
            )
            del continuation
            try:
                output = await segment
            except ExecutionFailure as exc:
                stopped = perf_counter_ns() if call is not None else None
                exc.detach()
                if execution.abandoned or state.observation.status == "cancelling":
                    if call is not None:
                        _cancelled_call(call, state, execution, stopped)
                    return
                attempt = 1 if fresh else unit.attempt
                delay = retry_delay(node, attempt, exc)
                if delay is None:
                    if options is not None:
                        exc.unit_index = index
                    execution.failure = exc
                    state.abandon_units(key, execution)
                    if options is not None:
                        drive.cancel_map(key)
                    if call is not None:
                        call.end(
                            "OperatorCallFailed",
                            error=exc.info(key, unit_index=index),
                            stopped_ns=stopped,
                        )
                    return
                if fresh:
                    unit = Unit(index, attempt=attempt + 1, budget=initial_budget)
                else:
                    unit.attempt += 1
                    unit.budget = initial_budget
                    unit.segment = 1
                deadline = None
                if delay:
                    state.retry_order += 1
                    execution.delayed += 1
                    deadline = perf_counter_ns() + duration_ns(delay)
                    heappush(
                        state.retries,
                        (
                            deadline,
                            state.retry_order,
                            key,
                            unit,
                        ),
                    )
                    drive.wake()
                else:
                    execution.enqueue(unit)
                if call is not None:
                    bookkeeping = perf_counter_ns()
                    backoff = seconds_ns(delay)
                    trace.save_progress(
                        index, bookkeeping if deadline is None else deadline
                    )
                    events.charge(bookkeeping, trace)
                    call.end(
                        "OperatorCallFailed",
                        error=exc.info(key, unit_index=index),
                        will_retry=True,
                        backoff_ns=backoff,
                        stopped_ns=stopped,
                    )
            except asyncio.CancelledError:
                if call is not None:
                    _cancelled_call(call, state, execution)
                raise
            except BaseException as exc:
                if call is not None and call.started_ns is not None:
                    call.end(
                        "OperatorCallFailed",
                        error=event_exception(exc, key, index),
                    )
                raise
            else:
                stopped = perf_counter_ns() if call is not None else None
                if execution.abandoned or state.observation.status == "cancelling":
                    if call is not None:
                        _cancelled_call(call, state, execution, stopped)
                    return
                if isinstance(output, SegmentSuspension):
                    if fresh:
                        unit = Unit(index)
                    unit.segment = segment_index + 1
                    if suspend_mapper is not None:
                        user_call = UserEventCall(
                            index, unit.attempt, segment_index, handler_name
                        )
                    suspension_id = _suspend(
                        state,
                        key,
                        node,
                        execution,
                        unit,
                        output,
                        handler_name,
                    )
                    if trace is not None:
                        _record_suspension(
                            trace,
                            unit,
                            output,
                            suspension_id,
                            segment_index,
                            handler_name,
                            call,
                            stopped,
                        )
                    if suspend_mapper is not None:
                        user_events.map(
                            suspend_mapper,
                            "suspended",
                            key,
                            output.output,
                            call=user_call,
                            suspension_id=suspension_id,
                            continuation_name=output.continuation,
                            request=output.request,
                        )
                else:
                    execution.remaining -= 1
                    if options is None:
                        execution.output = output
                        execution.inputs = UNSET
                    else:
                        execution.outputs[index] = output
                        if options.aggregate is None:
                            execution.inputs[index] = UNSET
                    if call is not None:
                        call.end(
                            "OperatorCallCompleted",
                            data=output if trace.full else _NO_DATA,
                            stopped_ns=stopped,
                        )
                    if call_mapper is not None:
                        if user_call is None:
                            user_call = UserEventCall(
                                index,
                                1 if fresh else unit.attempt,
                                segment_index,
                                handler_name,
                            )
                        user_events.map(
                            call_mapper, "call_output", key, output, call=user_call
                        )
                del output
            finally:
                del segment

            steps += 1
            if steps % 64 == 0:
                await asyncio.sleep(0)
            if state.observation.status != "running" or execution.abandoned:
                return
            unit = _take_unit(execution)
            if unit is None:
                return
    finally:
        access.owner = None
        access.bindings = EMPTY_BINDINGS
        _current.reset(token)
        if trace is not None:
            trace.close_slot(
                invocation_cancelled=state.observation.status == "cancelling"
            )


def _cancelled_call(
    call: CallTrace,
    state: RuntimeState,
    execution: NodeExecution,
    stopped: int | None = None,
) -> None:
    reason = None
    if execution.failure is not None:
        reason = "map_sibling_failure"
    elif state.observation.status == "cancelling":
        reason = "invocation_cancelled"
    elif execution.abandoned:
        reason = "invocation_abandoned"
    call.end("OperatorCallCancelled", reason=reason, stopped_ns=stopped)


def _settle_slot(
    ir: WorkflowIR, state: RuntimeState, drive: _Drive, task: asyncio.Task[Any]
) -> None:
    key = drive.take(task)
    execution = state.executions[key]
    execution.active -= 1
    if task.cancelled():
        if execution.failure is None:
            raise RuntimeError(
                "Execution segment was cancelled before the invocation settled."
            )
    else:
        task.result()
    if execution.failure is not None:
        if not execution.active:
            del state.executions[key]
            _node_failed(ir, state, key, execution.failure)
    else:
        node = ir.node(key[0])
        if (parked := state.parked_events) is not None and (
            execution.outputs is None or execution.next_index == len(execution.outputs)
        ):
            parked.finish_admitting_fresh_units(key)
        if not execution.remaining and not execution.active:
            del state.executions[key]
            state.runnable.pop(key, None)
            _complete_node(ir, state, key, node, execution.output, execution)
        elif execution.pending or (
            node.definition.map is not None
            and execution.next_index < len(execution.inputs)
        ):
            state.runnable[key] = None


def _suspend(
    state: RuntimeState,
    key: OccurrenceKey,
    node: NodeIR,
    execution: NodeExecution,
    unit: Unit,
    suspended: SegmentSuspension,
    handler_name: str | None,
) -> str:
    suspension_id = uuid4().hex
    unit.budget = suspended.budget
    state.suspensions[suspension_id] = WaitingSegment(
        key, unit, suspended.continuation, suspended.output, handler_name
    )
    state.observation.suspensions[suspension_id] = SuspensionInfo(
        suspension_id, suspended.request
    )
    if execution.suspensions is None:
        execution.suspensions = set()
    execution.suspensions.add(suspension_id)
    if not retains_suspended_input(node, unit.attempt):
        if node.definition.map is None:
            execution.inputs = UNSET
        else:
            execution.inputs[unit.index] = UNSET
    state.observation.publish()
    return suspension_id


def _record_suspension(
    trace: NodeTrace,
    unit: Unit,
    suspended: SegmentSuspension,
    suspension_id: str,
    segment_index: int,
    handler: str | None,
    call: CallTrace | None,
    stopped: int | None,
) -> None:
    started = perf_counter_ns()
    payload = {
        "suspension_id": suspension_id,
        "continuation_name": suspended.continuation,
    }
    data = (
        {"request": suspended.request, "output": suspended.output}
        if trace.full
        else _NO_DATA
    )
    if call is None:
        trace.emit(
            "OperatorCallSuspended",
            {
                **call_identity(unit.index, unit.attempt, segment_index, handler),
                **payload,
            },
            started=started,
        )
    else:
        trace.recorder.charge(started, trace)
        call.end(
            "OperatorCallSuspended", data=data, suspended=payload, stopped_ns=stopped
        )


def _complete_node(
    ir: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    node: NodeIR,
    output: Any,
    execution: NodeExecution,
) -> None:
    events = state.events
    trace = events.nodes[key] if events is not None and events.standard else None
    try:
        if node.definition.map is not None:
            output = finish_map(
                node, execution.inputs, execution.outputs, state.context, trace
            )
            if state.observation.status == "cancelling":
                return
        if (
            binding := node.definition.output_binding
        ) is not None and not _commit_binding(binding, output, state, trace):
            return
    except ExecutionFailure as exc:
        if state.observation.status == "cancelling":
            return
        _node_failed(ir, state, key, exc)
        return
    if state.observation.status == "cancelling":
        return

    occurrence = state.occurrences[key]
    # The Node has completed. Its Scope stays active until the routing delta
    # is planned and committed, so the planner can project this departure.
    occurrence.status = "completed"
    if events is not None:
        events.end_node(key, "NodeCompleted", data=output if events.full else _NO_DATA)
    if (
        state.user_events is not None
        and node.user_events is not None
        and (mapper := node.user_events.node_output) is not None
    ):
        state.user_events.map(mapper, "node_output", key, output)
    if state.observation.status == "cancelling" or (
        state.observation.errors and ir.failure_policy != "continue_running_branch"
    ):
        state.settle_completed_route(occurrence, output, None)
        return
    if events is None or not ir.outgoing(node.id):
        _settle_outgoing(ir, state, key, occurrence, output)
    else:
        routing = RoutingTrace(events, key)
        try:
            _settle_outgoing(ir, state, key, occurrence, output, routing)
        except BaseException:
            # An interrupted route ends the drive before it can admit responses.
            state.invalidate_suspensions()
            raise
        finally:
            routing.finish()


def _node_failed(
    workflow: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    error: ExecutionFailure,
) -> None:
    occurrence = state.occurrences[key]
    state.consume_inputs(occurrence)
    occurrence.status = "failed"
    info = _failure_info(error, key)
    fail_fast = workflow.failure_policy == "fail_fast"
    if fail_fast:
        _fail_route(workflow, state, occurrence, info)
    if state.events is not None:
        state.events.end_node(key, "NodeFailed", {"error": info})
    if not fail_fast:
        _fail_route(workflow, state, occurrence, info)
    if state.user_events is not None:
        mappers = workflow.node(key[0]).user_events
        if mappers is not None and (mapper := mappers.error) is not None:
            state.user_events.map(mapper, "error", key, info)


def _fail_route(
    workflow: WorkflowIR,
    state: RuntimeState,
    occurrence: Occurrence,
    error: ErrorInfo,
) -> None:
    errors = state.observation.errors
    first_failure = not errors
    errors.append(error)
    if workflow.failure_policy == "continue_running_branch":
        scheduler = loop if state.uses_loops else dag
        delta = scheduler.fail(workflow, state, occurrence.id)
        state.settle_failed_route(occurrence, delta)
    else:
        state.settle_failed_route(occurrence, None)
        if first_failure:
            if workflow.failure_policy == "fail_fast":
                state.invalidate_suspensions()
            state.stop_scheduling()
    state.observation.publish()


def _entry(workflow: WorkflowIR, entry: str | None) -> str:
    if entry is None:
        if len(workflow.entry_node_ids) != 1:
            raise ValueError(
                "A workflow with multiple entries requires an explicit entry."
            )
        return workflow.entry_node_ids[0]
    if entry not in workflow.entry_node_ids:
        raise ValueError(f"{entry!r} is not a structural entry.")
    return entry


def _entry_input(node: NodeIR, value: Any) -> Any:
    if not node.accepts_input:
        if value is not UNSET:
            raise ContractError(
                "A zero-argument entry operator does not accept invocation input."
            )
        return UNSET
    if value is UNSET:
        value = None
    if (
        node.definition.input_mapping is None
        and node.definition.map is not None
        and not isinstance(value, list)
    ):
        raise ContractError("Map input must be a list.")
    return value


def _prepare_node(
    node: NodeIR,
    occurrence: Occurrence,
    state: RuntimeState,
    trace: NodeTrace | None = None,
) -> Any:
    if not node.accepts_input:
        prepared = UNSET
    elif node.definition.input_mapping is not None:
        prepared = prepare_input(
            node,
            state.context,
            state.incoming(occurrence, node._incoming_edge_ids),
            state.input if occurrence.node_id == state.entry else UNSET,
            trace,
        )
    elif occurrence.activations:
        prepared = state.outputs[occurrence.activations[0].source_occurrence_id]
        if node.definition.map is not None and not isinstance(prepared, list):
            raise ExecutionFailure(
                "input_contract", ContractError("Map input must be a list.")
            )
    else:
        prepared = state.input
    state.consume_inputs(occurrence)
    return prepared


def _commit_binding(
    binding: OutputBinding,
    output: Any,
    state: RuntimeState,
    trace: NodeTrace | None = None,
) -> bool:
    started = perf_counter_ns() if trace is not None else None
    try:
        result = call_hook(binding, OutputBindingContext(state.context, output))
        if result is None:
            sets: dict[str, Any] = {}
            deletes: tuple[str, ...] = ()
        elif issubclass(type(result), ContextPatch):
            sets, deletes = prepare_context_patch(result.set, result.delete)
        else:
            raise ContractError("OutputBinding must return ContextPatch or None.")
    except Exception as exc:
        failure = ExecutionFailure("output_binding", exc)
        if trace is not None and state.observation.status != "cancelling":
            trace.hook(
                "OutputBound",
                perf_counter_ns() - started,
                error=failure.info(trace.key),
            )
        raise failure from exc
    if state.observation.status == "cancelling":
        return False
    deleted = state.apply_context_patch(sets, deletes)
    if trace is not None:
        stopped = perf_counter_ns()
        data = {"set": sets, "deleted": deleted} if trace.full else _NO_DATA
        trace.hook("OutputBound", stopped - started, data=data, started=stopped)
    return True


def _settle_outgoing(
    workflow: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    occurrence: Occurrence,
    output: Any,
    routing: RoutingTrace | None = None,
) -> None:
    selected = set()
    failed = None
    ctx = None
    timed = routing is not None and routing.recorder.standard
    node_id = occurrence.node_id
    for edge in workflow.outgoing(node_id):
        if state.observation.status == "cancelling":
            state.settle_completed_route(occurrence, output, None)
            return
        if edge.condition is None:
            selected.add(edge.id)
            if routing is not None:
                routing.evaluations[edge.id] = True
            continue
        source_id = node_id
        if (sources := workflow._condition_sources) is not None:
            source_id = sources.get(edge.id, node_id)
        if ctx is None or ctx.source_node_id != source_id:
            ctx = ConditionContext(state.context, source_id, output)
        started = perf_counter_ns() if timed else None
        try:
            decision = call_hook(edge.condition, ctx)
            if type(decision) is not bool:
                raise ContractError("Condition must return bool.")
        except Exception as exc:  # noqa: BLE001 - Condition is user code.
            if state.observation.status == "cancelling":
                state.settle_completed_route(occurrence, output, None)
                return
            timing = (
                routing.condition(edge.id, started) if routing is not None else None
            )
            error = _failure_info(
                ExecutionFailure("condition", exc, edge_id=edge.id), key
            )
            policy = workflow.failure_policy
            if policy == "fail_fast":
                _fail_route(workflow, state, occurrence, error)
            if routing is not None:
                routing.edge_failed(edge.id, error, timing)
            if policy == "fail_fast":
                return
            if policy == "continue_running_node":
                _fail_route(workflow, state, occurrence, error)
                return
            state.observation.errors.append(error)
            if failed is None:
                failed = set()
            failed.add(edge.id)
        else:
            if routing is not None:
                routing.condition(edge.id, started)
                routing.evaluations[edge.id] = decision
            if decision:
                selected.add(edge.id)
    if state.observation.status == "cancelling":
        state.settle_completed_route(occurrence, output, None)
        return
    scheduler = loop if state.uses_loops else dag
    if failed is None:
        delta = scheduler.complete(workflow, state, key, selected)
    else:
        delta = scheduler.complete(workflow, state, key, selected, failed)
    if routing is not None:
        routing.prepare(delta, state.failed_scopes)
    state.settle_completed_route(occurrence, output, delta)
    if routing is not None:
        routing.committed = True
    if failed is not None:
        state.observation.publish()


def _failure_info(exc: Exception, key: OccurrenceKey | None) -> ErrorInfo:
    phase = "scheduler"
    if isinstance(exc, WorkflowNoOutput):
        key = None
        phase = "invocation"
    elif isinstance(exc, WorkflowStalled):
        key = None
    node_id, scope = key if key is not None else (None, None)
    location = (
        None
        if scope is None
        else tuple((frame.loop_region_id, frame.iteration) for frame in scope)
    )
    if isinstance(exc, ExecutionFailure):
        exc.detach()
        return exc.info(key)
    return ErrorInfo(
        type(exc).__name__,
        str(exc),
        node_id,
        phase,
        code=error_code(exc),
        scope=location,
    )
