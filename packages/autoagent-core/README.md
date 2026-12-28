# AutoAgent Core

`autoagent-core` is a lightweight, zero-dependency, AI-agnostic workflow execution kernel for Python 3.12+. It compiles declarative workflow graphs into immutable `WorkflowIR` definitions and executes independent `Invocation` instances on the caller's `asyncio` event loop using native Python objects.

## Core Modules & Capabilities

| Area | Key Types | Summary |
| --- | --- | --- |
| **Graph & Compilation** | `Workflow`, `Node`, `Edge`, `Operator`, `SubWorkflow`, `WorkflowCompiler`, `WorkflowIR`, `WorkflowGroupIR` | Validates topology, handler/hook calling protocols, and reducible nested or shared-header loops. Expands static `SubWorkflow` placements at compile time while retaining `ir.groups` placement metadata. |
| **Hooks & Live Context** | `InputMapping`, `OutputBinding`, `ContextPatch`, `Condition`, `Aggregation`, `StreamReducer` | Synchronous hooks read a live `str`-keyed Context view. `OutputBinding` commits atomic top-level `ContextPatch(set=..., delete=...)` updates exposed on `InvocationResult.context`. |
| **Native Data Model** | `OperatorContract`, native Python / Pydantic values | Values pass by reference with semantic read-only ownership transfer—no freezing, defensive deep copying, or runtime business-type validation. |
| **Execution Policies** | `Map`, `Stream`, `RetryPolicy`, `TimeoutPolicy`, `FailurePolicy` | Order-preserving bounded-concurrency `Map`, sync/async `Stream` reduction, per-unit retry with backoff, cumulative per-attempt `TimeoutPolicy`, and `fail_fast` / `continue_running_node` / `continue_running_branch`. |
| **Control, Suspend & Bindings** | `Invocation`, `RuntimeAPI`, `Suspension`, `InvocationResult` | `run()`, `pause()`, `resume()`, `respond()`, `cancel()`, `result`, and `watch()`. Explicit named continuations via `RuntimeAPI.current().suspend(...)` and borrowed per-invocation dependencies via `RuntimeAPI.current().bindings`. |
| **Events & Checkpoints** | `RuntimeEvent`, `UserEvent`, `UserEvents`, `log_runtime_event`, `log_user_event` | Optional synchronous `runtime_event_handler` (`basic` / `standard` / `full`) and `user_event_handler`. Explicit native `dict` `checkpoint()`, `unload()`, `load()`, and `from_checkpoint()` at `created` / `paused` / `suspended` boundaries. |

## Quick Start

### 1. Workflow, Hooks & Live Context

```python
from autoagent.core import (
    ConditionContext,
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


def is_positive(ctx: ConditionContext) -> bool:
    return ctx.output > 0


step = Operator("increment", increment)
workflow = Workflow(
    "increment_twice",
    nodes=(
        Node("first", step, output_binding=remember),
        Node("second", step),
    ),
    edges=(Edge("next", "first", "second", condition=is_positive),),
)

result = await Invocation(workflow, input=40, context={"tag": "demo"}).run()
assert result.outputs == {"second": 42}
assert result.context == {"tag": "demo", "last_value": 41}
```

### 2. Suspension, Runtime Bindings & Checkpoint Recovery

`bindings` supplies in-process runtime objects (such as clients or tool registries) to operators without polluting `context`, `result`, events, or checkpoints.

```python
from autoagent.core import (
    Invocation,
    Node,
    Operator,
    RuntimeAPI,
    Suspension,
    Workflow,
)


def ask(value: int) -> Suspension:
    prefix = RuntimeAPI.current().bindings["prompt_prefix"]
    return RuntimeAPI.current().suspend(
        request=f"{prefix}: add how much?",
        output=value,
    )


def apply_reply(output: int, response: int) -> int:
    scale = RuntimeAPI.current().bindings["scale"]
    return (output + response) * scale


workflow = Workflow(
    "interactive",
    nodes=(Node("calc", Operator("ask", ask, continuations={"apply": apply_reply})),),
    edges=(),
    version="1",
)

invocation = Invocation(
    workflow,
    input=20,
    bindings={"prompt_prefix": "confirm", "scale": 2},
)
parked = await invocation.run()
assert parked.state.status == "suspended"
[suspension_id] = parked.state.suspensions

# Extract native checkpoint dict (serialize externally as needed) and release state
saved = invocation.checkpoint()
invocation.unload()

restored = Invocation.from_checkpoint(
    workflow,
    saved,
    bindings={"prompt_prefix": "confirm", "scale": 2},
)
final = await restored.resume({suspension_id: 1})
assert final.outputs == {"calc": 42}
```

### 3. SubWorkflow Composition, Map & Events

```python
from functools import partial
import logging

from autoagent.core import (
    Edge,
    Invocation,
    Map,
    Node,
    Operator,
    SubWorkflow,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
    log_runtime_event,
    log_user_event,
)

expand_stage = Workflow(
    "expand_stage",
    nodes=(Node("pair", Operator("pair", lambda x: [x, x + 1])),),
    edges=(),
)
pipeline = Workflow(
    "pipeline",
    nodes=(
        SubWorkflow("stage", expand_stage),
        Node(
            "batch",
            Operator("double", lambda x: x * 2),
            map=Map(max_concurrency=4),
            user_events=UserEvents(
                node_output=lambda ctx: UserEventSpec("batch.done", ctx.value)
            ),
        ),
    ),
    edges=(Edge("to_batch", "stage", "batch"),),
)

ir = WorkflowCompiler().compile(pipeline)
logger = logging.getLogger("demo")
result = await Invocation(
    ir,
    input=10,
    runtime_event_handler=partial(log_runtime_event, logger=logger),
    user_event_handler=partial(log_user_event, logger=logger),
    runtime_event_level="standard",
).run()
assert result.outputs == {"batch": [20, 22]}
```

## Development

```sh
uv sync --all-packages
uv run pytest
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-core
```
