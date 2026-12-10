# AutoAgent Core

AutoAgent Core is a lightweight, zero-dependency Python 3.12+ workflow execution kernel. It compiles static workflow definitions into reusable `WorkflowIR` graphs and runs independent in-memory `Invocation` instances with native Python objects.

```python
from autoagent.core import (
    ContextPatch,
    Edge,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
)


def increment(value: int) -> int:
    return value + 1


def remember(ctx: OutputBindingContext) -> ContextPatch:
    return ContextPatch(set={"last_value": ctx.output})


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

## Execution Model

- **Graphs & IR**: `WorkflowCompiler().compile(workflow)` validates graph topology, reducible nested loops, and handler/hook calling protocols, producing an immutable `WorkflowIR` shared safely across concurrent invocations.
- **Native data & ownership**: Core passes native Python and Pydantic objects directly without freezing, defensive deep copying, or runtime business-type validation. Inputs, hook views, `InvocationResult`, `RuntimeEvent.data`, and `UserEvent.payload` are semantically read-only; values submitted to Core transfer ownership.
- **Live Context & atomic patches**: Each invocation maintains a live top-level `str`-keyed Context mapping. Synchronous hooks read the current committed Context; `OutputBinding` returns `ContextPatch(set=..., delete=...)` or `None`, validated and committed atomically before edge conditions run.
- **Operators, Map & Stream**: Entry handlers accept 0 or 1 positional argument; continuations accept `(output, response)`. Sync handlers run directly, async handlers are awaited, and streams consume sync/async iterables via a per-attempt writable `StreamReducer`. `Map` bounds concurrent units over a `list` and preserves input order. `OperatorContract` records optional calling-protocol and raw Python type metadata.
- **Control & interaction**: `Invocation` exposes `run()`, `pause()`, `resume(responses)`, `respond(responses)`, `cancel()`, `result`, and `watch()`. Operators suspend explicitly by returning `RuntimeAPI.current().suspend(request=..., output=...)`.
- **Events**: Optional synchronous `EventSink` supports independent Runtime Events (`basic` / `standard` / `full`) and declarative node-level `UserEvents` mappers, plus a built-in `LoggingEventSink`.

## Development

```sh
uv sync --all-packages
uv run pytest
uv run ruff check .
uv run ruff format --check packages/autoagent-core/src packages/autoagent-core/tests
uv build --package autoagent-core
```
