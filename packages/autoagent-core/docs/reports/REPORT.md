# Phase 1 verification

The Core package implements a process-local workflow runtime. Graph compilation and loop scheduling draw on legacy V2. The compiler uses iterative SCC analysis, skips dominators for DAGs, and uses immediate dominators to identify back edges in cyclic graphs. The scheduler keeps V2 branch, join, and loop-boundary behavior. Invocation state tracks actual output consumers and reclaims closed loop scopes.

Output bindings edit the invocation context through ordinary mapping and list operations. The runtime publishes a successful edit before evaluating edge conditions. Binding failures discard their edits. If a condition then fails, the completed edit stays in the invocation and routing fails before any outgoing edge is activated. Context writes copy changed container layers and share untouched data. Repeatedly appending to a growing list in Context incurs a copy of that list.

Operators receive newly materialized Python values for each attempt. Contract validation uses Pydantic's Python-value API. Async execution uses the caller's event loop. Retry backoff releases the Map worker, and a stream retry gets a fresh reducer after the previous iterator has closed. The synchronous timeout takes effect at the next deadline check because a synchronous call runs inline.

## Verification

- All 33 tests passed in the workspace and in the isolated package environment.
- Ruff lint and format checks passed. The source distribution and wheel built successfully.
- The queue example waited for messages, stopped on the sentinel, and returned the expected total of 8.

## Measurements

Python 3.12.16 on Linux x86-64 with four logical CPUs and Pydantic 2.14.4. Each timing includes one warmup and three measured runs. Workflow construction is outside the timed samples, and execution samples use precompiled graphs. The measurements cover this implementation. [Raw results](benchmarks/results.json)

| Workload | Median |
| --- | ---: |
| Linear DAG, 1,000 nodes | 4.762 ms compile, 31.497 ms execute |
| Linear DAG, 10,000 nodes | 75.677 ms compile, 318.458 ms execute |
| Fixed-size Context loop, 1,000 iterations | 82.668 ms |
| Fixed-size Context loop, 10,000 iterations | 846.474 ms |
| Fixed-size Context loop, 100,000 iterations | 8,216.522 ms |
| Async Map, 1,000 units | 4.859 ms |
| Async Map, 10,000 units | 45.099 ms |
| Async Map, 100,000 units | 452.861 ms |
| Large Context, 20,000 nested keys and 500 updates | 73.960 ms |

The scheduler was sampled after each transition in a separate run of the fixed-size loop. All three scales peaked at two live occurrences, one live scope, and one retained output. The async Map reached 32 active operators at each scale with a configured limit of 32.

The large Context benchmark includes initial snapshot capture. It verified that the unchanged nested mapping was shared across updates. In the payload release benchmark, InputMapping projected a 100 MB output to 1 KiB. The upstream mapping was collected before the downstream operator returned, with about 13 KB of Python allocations live at that point under `tracemalloc`. Tests separately cover retention while a Join is pending and iterator cleanup during retry and cancellation.

Run the measurements from the workspace root.

```sh
uv run python packages/autoagent-core/benchmarks/run_phase1.py --output packages/autoagent-core/benchmarks/results.json
```
