# AutoAgent Core

AutoAgent Core compiles and runs Python workflows in memory. Concurrent invocations can share a compiled workflow and own their input, Context and execution state independently.

```python
from autoagent.core import Edge, Node, Operator, OutputBindingContext, Runtime, Workflow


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
result = await Runtime().run(workflow, input=40)
assert result.output == 42
```

## Execution

- `WorkflowCompiler().compile(workflow)` validates definitions and returns a reusable `WorkflowIR`. `Runtime.run` accepts a definition or compiled IR. Workflows support DAGs, joins, conditionally routed edges and reducible nested loops.
- A single-input node can take the upstream output directly. A data-consuming Join with multiple forward predecessors uses `InputMapping` to read selected outputs by edge ID. A zero-argument control node can join paths without retaining their payloads. Multiple structural entries require an explicit `entry`.
- Hooks are synchronous. `OutputBinding` edits `ctx.context` directly and returns `None`. Successful writes are visible to subsequent edge conditions. Failed bindings discard their edits, and other hooks receive read-only snapshots.
- Runtime schedules ready nodes with asyncio tasks. Synchronous operators run in the node's task and can block the event loop until they return. Async operators are awaited, and streams use native sync or async iteration. Timeout checks reject expired results at operator completion and stream chunk boundaries. External cancellation propagates after task and iterator cleanup.
- `Map` takes a list, runs bounded units and returns results in input order. `Aggregation` can consume the prepared inputs and outputs. `RetryPolicy.max_attempts` includes the first attempt. Each attempt receives an independent business value.
- A stream reducer owns its state for one attempt. `initial()` must return fresh state each time it runs, including on retry. `add()` can update that state in place or return replacement state. Core validates and captures each chunk and the final result. Intermediate state can use lists, dictionaries, `TypedDict` values or data-only Pydantic models, and Core passes it directly between reducer callbacks. Use an explicit `ValueContract` if that state needs to be encoded.
- A single structural exit returns its output directly. Multiple structural exits return a dictionary of reached outputs in declaration order. Invalid submissions raise an exception. Runtime failures return lightweight error information, and genuine scheduler stalls report `WORKFLOW_STALLED`.

## Failure policy

Set `Workflow.failure_policy` to one of these values. The policy applies when a node reaches a final failure, including execution and hook failures. Retry attempts remain internal to the node.

| Policy | On the first final node failure |
| --- | --- |
| `fail_fast` (default) | Cancel ready nodes and outstanding tasks, then await their cleanup. A task whose result is still awaiting commit is cancelled at the node level. |
| `continue_running_node` | Cancel ready nodes and let the tasks already submitted finish and commit their `OutputBinding`. Edge evaluation and downstream scheduling stop after the failure. |
| `continue_running_branch` | Keep scheduling independent paths. A failed input fails its dependent node or Join without invoking its operator. An affected loop finishes independent work within its current iteration, then closes with failure and propagates failure through its exits. |

A node completes when Runtime commits its result. Routing skips and policy cancellations have separate occurrence states. Successful Context bindings publish before edge conditions run, so their changes remain visible if a later condition fails. An invocation that fails reports the first original node failure after its policy settles. Scheduler errors preserve their own diagnostics, and external cancellation still propagates to the caller after cleanup.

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
uv run python packages/autoagent-core/benchmarks/run_phase1.py
uv run python packages/autoagent-core/benchmarks/run_phase11.py --revision LOCAL --output /tmp/core-benchmark.json
uv run python packages/autoagent-core/benchmarks/run_data_processing.py --revision LOCAL --output /tmp/core-data-processing.json
```

The compiler builds the immutable graph. The scheduler plans transitions, the executor runs operators and execution policies, and the runtime coordinates both over one invocation state.
