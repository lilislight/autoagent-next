# AutoAgent Core

AutoAgent Core compiles and runs Python workflows in memory. A compiled workflow can be shared by concurrent invocations. Each invocation owns its input, context, and execution state.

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

- `WorkflowCompiler().compile(workflow)` validates the graph, prepares contracts, and returns a reusable `WorkflowIR`. `Runtime.run` accepts a definition or compiled IR.
- Single-input nodes can take their upstream output directly. A Join with multiple non-back incoming edges needs an `InputMapping`, which receives selected outputs by edge ID. Multiple structural entries require an explicit `entry`.
- `OutputBinding` edits `ctx.context` directly and returns `None`. Successful writes are visible to the node's edge conditions. Other hooks read immutable snapshots. The mapping passed to `Runtime.run` stays owned by the caller.
- `Map` runs a finite sequence with a per-node concurrency limit and returns results in input order. `Stream` reduces iterator chunks to one output. `RetryPolicy.max_attempts` includes the first attempt.
- A synchronous operator runs inline. Its timeout can reject an expired result once execution returns or yields a chunk. Async operators can await external services or queues and are cancelled when the invocation stops.
- Invalid submissions raise an exception. Execution failures return an `InvocationResult` with lightweight `ErrorInfo`. External cancellation propagates after cleanup. A workflow with multiple structural exits returns reached outputs keyed by exit ID in declaration order.

The runtime supports Python scalars, common containers, and Pydantic models as workflow values. Shared values are immutable inside the graph. Operators receive independent business objects. The runtime is process-local, with no durable execution state.

## Development

```sh
uv sync --all-packages
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run python packages/autoagent-core/examples/queue_workflow.py
uv run python packages/autoagent-core/benchmarks/run_phase1.py
```

The compiler builds the immutable graph and imports only definitions and contracts. The scheduler plans graph transitions. The executor runs operators, streams, and node-local policies. The runtime coordinates them and owns live invocation state.
