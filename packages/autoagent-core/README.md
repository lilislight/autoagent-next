# AutoAgent Core

AutoAgent Core compiles and runs Python workflows in memory. Concurrent invocations can share a compiled workflow and own their input, Context and execution state independently.

```python
from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
)


def increment(value: int) -> int:
    return value + 1


def remember(ctx: OutputBindingContext) -> None:
    ctx.context["last_value"] = ctx.output


step = Operator("increment", increment)
workflow = Workflow(
    "increment_twice",
    (Node("first", step, output_binding=remember), Node("second", step)),
    (Edge("next", "first", "second"),),
)
invocation = Invocation(workflow, input=40)
result = await invocation.run()
assert result.outputs == {"second": 42}
```

## Execution

- `WorkflowCompiler().compile(workflow)` validates definitions and returns a reusable `WorkflowIR`. `Invocation` accepts a definition or compiled IR. Workflows support DAGs, joins, conditionally routed edges and reducible nested loops.
- A single-input node can take the upstream output directly. A data-consuming Join with multiple forward predecessors uses `InputMapping` to read selected outputs by edge ID. A zero-argument control node can join paths without retaining their payloads. Multiple structural entries require an explicit `entry`.
- Hooks are synchronous. `OutputBinding` edits `ctx.context` directly and returns `None`. Successful writes are visible to subsequent edge conditions. Failed bindings discard their edits, and other hooks receive read-only snapshots.
- Core schedules segments with asyncio tasks. Synchronous handlers run directly and can block the event loop until they return. Async handlers are awaited, and streams use native sync or async iteration.
- `Map` takes a list, runs bounded units and returns results in input order. `Aggregation` can consume the prepared inputs and outputs. `RetryPolicy.max_attempts` includes the first attempt. Each attempt receives an independent business value.
- A stream reducer owns its state for one attempt. `initial()` must return fresh state each time it runs, including on retry. `add()` can update that state in place or return replacement state. Core validates and captures each chunk and the final result. Intermediate state can use lists, dictionaries, `TypedDict` values or data-only Pydantic models, and Core passes it directly between reducer callbacks. Use an explicit `ValueContract` if that state needs to be encoded.

## Invocation control

Construct an `Invocation(workflow, input=…, context=…, entry=…, invocation_id=…)` on the caller's side. The optional ID defaults to a generated string. Creation validates and owns the input and Context. The first drive binds the invocation to its event loop until termination.

- `run()` drives a created or paused invocation to its next stable boundary.
- `pause()` stops admission of new segments and lets active segments settle. An invocation that is already suspended can be paused directly. Pause returns the actual boundary, which can be terminal when no legal work remains.
- `resume(responses)` atomically accepts a nonempty mapping from suspension IDs to responses. It joins the current drive or starts a drive from paused or suspended. It returns the next stable boundary.
- `cancel()` terminates unfinished work and waits for cleanup. It can override an in-progress pause. Cancelling the driving asyncio task propagates `CancelledError` after cleanup. Cancelling a caller that only waits for an accepted control leaves the operation active.
- Illegal controls, unknown suspension IDs and invalid batch responses raise `InvocationControlError`.

Each control returns an `InvocationResult` with `invocation_id`, `state`, `outputs` and `errors`. Read `result.state.status` and `result.state.suspensions` for lifecycle and waiting requests. `outputs` contains committed structural exits in declaration order, and `errors` contains confirmed `ErrorInfo` in confirmation order. Both remain cumulative across drives. `invocation.result` provides a read-only live observation while execution is unfinished. Control results describe their own stable boundary, and the final result remains available through `invocation.result` after termination. Output and request lookups return detached business values.

### Operator suspension

```python
from autoagent.core import Invocation, Node, Operator, RuntimeAPI, Suspension, Workflow


def prepare(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request={"action": "confirm"}, output=value)


def confirm(value: int, accepted: bool) -> int:
    return value if accepted else 0


op = Operator("prepare", prepare, continuations={"confirm": confirm})
invocation = Invocation(Workflow("confirm", (Node("step", op),), ()), input=42)
waiting = await invocation.run()
assert waiting.state.status == "suspended"
[request_id] = waiting.state.suspensions
result = await invocation.resume({request_id: True})
assert result.outputs == {"step": 42}
```

Return the `Suspension` value from the handler. Core accepts it after the handler exits and releases the segment's resources. A handler that can also finish declares a return such as `int | Suspension`. Select a continuation by name when more than one is declared. Its first parameter describes the segment output and its second describes the response. Requests use `JsonValue`. Runtime API access is confined to the segment's asyncio task and works across ordinary awaits.

Map units release their concurrency slots when they suspend and reacquire capacity on resumption. Retry restarts the Operator entry with the original Unit input. Backoff continues to elapse while paused. Timeout adds the elapsed time of active segments within a single Attempt, including stream consumption and suspension validation. An ordinary terminal output follows the existing output-validation boundary. External waiting and paused intervals consume no Attempt budget. A stream may be the final continuation, and its reducer receives the original Unit input and Context snapshot.

## Failure policy

Set `Workflow.failure_policy` to one of these values. The policy applies when a node reaches a final failure, including execution and hook failures. Retry attempts remain internal to the node.

| Policy | On the first final node failure |
| --- | --- |
| `fail_fast` (default) | Cancel ready nodes and outstanding tasks, then await their cleanup. A task whose result is still awaiting commit is cancelled at the node level. |
| `continue_running_node` | Cancel ready nodes and let already admitted nodes finish their units, retries and continuations, subject to pause. Successful bindings still commit. Edge evaluation and downstream scheduling stop after the failure. |
| `continue_running_branch` | Keep scheduling independent paths. A failed input fails its dependent node or Join without invoking its operator. An affected loop finishes independent work within its current iteration, then closes with failure and propagates failure through its exits. |

A node completes when Core commits its result. Routing skips and policy cancellations have separate occurrence states. Successful Context bindings publish before edge conditions run, so their changes remain visible if a later condition fails. Genuine scheduler stalls report `WORKFLOW_STALLED` alongside earlier node errors. Core defects terminate the invocation and propagate as exceptions to the driver and accepted controls still awaiting their outcomes.

`LoopControlError` is an invocation-level scheduling error outside the node failure policy. Core fails the invocation, cancels and awaits outstanding tasks, and preserves already committed exits.

## Business values and records

Core supports `None`, booleans, integers, finite floats, strings, lists and string-keyed dictionaries. Contracts also support `TypedDict` (from `typing_extensions` on Python 3.12), data-only Pydantic models and their nested combinations. Union branches that share a JSON container shape require an explicit field discriminator. Pydantic supports nested tags through `Annotated` and `Field(discriminator="type")`. Callable discriminators, enums, tuples, sets, binary data, date/time objects, arbitrary Python instances and cyclic values are outside this value model. Explicit `Any` represents a JSON-compatible value. Use `JsonValue` from Core or Pydantic for JSON-valued fields in contracts that also contain DTOs. [Pydantic discriminated unions](https://pydantic.dev/docs/validation/latest/concepts/unions/#discriminated-unions)

`serialize_value` and `deserialize_value` validate and detach plain JSON records. Context and raw input to an entry with `InputMapping` use this format. To store a DTO in Context, encode it with its `ValueContract` and restore it with that same contract. Plain records contain field data and carry no Python class identity.

```python
import json

from pydantic import BaseModel, Field

from autoagent.core import ValueContract


class Payload(BaseModel):
    name: str = Field(alias="displayName")


contract = ValueContract(list[Payload])
record = contract.serialize([Payload(displayName="demo")])
assert record == [{"name": "demo"}]
restored = contract.deserialize(json.loads(json.dumps(record)))
assert restored == [Payload(displayName="demo")]
```

Operator annotations or explicit `OperatorContract` declarations determine validation. A typed record uses canonical field names, and the caller supplies the original contract to restore model types. Alias keys are accepted on raw business input. Extra values allowed by a DTO must be JSON values with names distinct from its fields and aliases. For compiled output, use `ir.node(exit_id).output_contract` for each reached exit.

Core revalidates Pydantic instances supplied by callers or operators and uses public Pydantic construction to materialize validated snapshots without rerunning validation. DTOs support distinct string aliases, field constraints and validated defaults. Custom validators and serializers, custom initialization and post-init behavior, private attributes, computed fields, excluded fields and root models are outside the DTO contract. Records preserve field values rather than mutable alias identity or Pydantic's set of explicitly supplied fields. [Pydantic model construction](https://pydantic.dev/docs/validation/latest/concepts/models/#creating-models-without-validation)

In-memory execution shares immutable snapshots and materializes independent operator values. Direct edges with matching contracts reuse validated snapshots, including individual inputs on a matching list-valued edge into a Map. Hooks read captured values, and Context edits are staged until the binding succeeds. Invocation results are independent business values. Record conversion is explicit. Core has no durable execution state.

## Development

```sh
uv sync --all-packages
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run python packages/autoagent-core/examples/queue_workflow.py
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_phase1.py
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_phase11.py --revision LOCAL --output /tmp/core-benchmark.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_data_processing.py --revision LOCAL --output /tmp/core-data-processing.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_invocation_control.py --output /tmp/core-invocation-control.json
```

The compiler builds the immutable graph. The scheduler plans transitions, the executor runs operators and execution policies, and the runtime coordinates both over one invocation state.
