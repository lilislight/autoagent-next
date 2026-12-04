# Phase 1.1 Core review and optimization

## Correctness and ownership

| Finding | Change and regression coverage |
| --- | --- |
| Reading one item in a Context list walked the whole list | List edits now wrap children on access. A read-only edit returns the original snapshot. An element replacement copies the list layer and processes only accessed or changed children. Tests verify untouched subtrees are shared and older snapshots keep their contents. |
| An exit could hide unfinished graph work | The runtime fails with `WORKFLOW_STALLED` if it has an undelivered selected edge or an unfinished activated loop. A completed exit plus an unresolved selected Join input returned success on the baseline. The same dormant path with only unselected records still settles successfully. |
| An inner boundary could issue an ancestor's back edge | The enclosing region owns both its exit and back-edge decisions. A skipped nested body reproduced infinite skip propagation on the baseline. Tests cover both a dormant inner region and a selected inner exit taking the outer back edge once. |
| Frozen model views lacked value equality and a dump operation | Hook views compare model fields and extras by value and provide `model_dump()` on an isolated copy. Materialization preserves canonical field names even if an alias matches another field's name. |
| A newly assigned frozen value could only be read | Mapping and list edits wrap assigned snapshots on first access. A binding can assign `ctx.output` and edit nested items while retaining atomic binding writes and an unchanged output snapshot. |
| An existing Pydantic instance could bypass field validation | Typed boundaries revalidate model instances and nested model instances using Python values. Tests construct invalid field types with `model_construct` and trigger a custom validator through normal input and output paths. |
| Operator annotations could silently default to `Any` | Operator inputs, outputs, and stream chunks require an annotation or explicit contract. Explicit contracts agree with annotated types and callable shape. Reducer and Aggregation return contracts drive the declared node output. A zero-argument control node can join multiple paths and consumes no business payload. |
| Map retained successful inputs until its last unit finished | A Map without Aggregation releases each prepared input after success. Aggregation keeps its inputs until the hook has run. Retry holds its own fixed input while dropping failed attempt tracebacks. |
| User cancellation could return a result or interrupt cleanup | A swallowed deadline remains a timeout and can be retried as such. Self-cancelled operators fail. Repeated external cancellation waits for child cleanup without interrupting an already-running generator finalizer. |

## Reference branch and implementation choices

The reference branch's strict signatures, lazily edited lists, and per-scope activity counts were useful patterns. The optimized implementation keeps the original immutable IR and contract cache. It extends the existing DAG arrival-count approach to ordinary Joins inside loop scopes, while headers still resolve by iteration and back-edge identity. Occurrence identities remain available for skip revival until the corresponding scope is reclaimed.

The synchronous fast path uses the shared attempt executor for a sole ready synchronous non-Map node without retries. It yields every four inline nodes and uses the existing task path for parallel work, streams, and retries. Matching direct-edge contracts reuse a validated immutable value. Mappings and different destination contracts still validate at their own boundary.

The reference's JSON Schema and serialization APIs target durable representations, outside this process-local runtime. A separate synchronous attempt executor would duplicate timeout, contract, and failure handling. The reference's wide DAG benchmark confirms the value of keeping the existing incremental arrival counts.

Most production code growth comes from model validation, cancellation handling, and the shared inline dispatch path. The loop planner's old scope scans were replaced with counters, with scope membership retained for safe cleanup. The extra bookkeeping yields a measurable benefit on wide loops. The benchmark harness and regression tests account for most of the overall added lines.

## Tests

- Workspace and isolated package runs passed all 57 tests. The reference branch passed its 40 tests using the same pytest settings.
- Ruff lint and formatting checks passed. The package wheel and sdist built, and the queue example returned 8.
- The selected-input Join regression was run against the archived baseline and returned `completed`, reproducing the false success. The baseline dormant-loop regression was stopped by a watchdog in loop propagation. Both pass on the optimized source.
- Cancellation, stream cleanup, and Map input release are exercised through the public runtime. Existing tests cover multiple entries and exits, nested and shared-header regions, skip revival, and live-state cleanup.

## Same-environment measurements

All three source revisions ran the same [benchmark harness](benchmarks/run_phase11.py) with Python 3.12.16, Pydantic 2.14.4, Linux x86-64, four logical CPUs, and logging at `WARNING`. Timings use one warmup and three measured samples per case. Execution uses precompiled graphs. Payload conversion is measured separately from graph execution. The async Map cases distinguish a coroutine that returns immediately from one that yields to the event loop.

| Source | Measured commit | Raw samples |
| --- | --- | --- |
| Original `core-gpt` | `86acfcb72364f783b1bced807d25f66833de8a06` | [Baseline](benchmarks/phase11/core-gpt-baseline.json) |
| `autoagent-core` | `89ac56786df7cc51846b03bca16e25eaf256129d` | [Reference](benchmarks/phase11/autoagent-core.json) |
| Optimized `core-gpt` | `f3309cc0213e08d61d19395583d5dba12d72162c` | [Optimized](benchmarks/phase11/core-gpt-optimized.json) |

### Timing medians in milliseconds

| Scenario | Original | Reference | Optimized |
| --- | ---: | ---: | ---: |
| Compile, 1,000 nodes | 4.777 | 166.320 | 5.296 |
| Compile, 10,000 nodes | 71.784 | 1,755.741 | 76.820 |
| Sync chain, 1,000 nodes | 31.407 | 12.527 | 16.604 |
| Sync chain, 10,000 nodes | 314.924 | 128.179 | 169.214 |
| Async chain, 1,000 nodes | 33.815 | 30.649 | 31.374 |
| Async chain, 10,000 nodes | 333.665 | 312.990 | 321.100 |
| DAG Join, 1,000 predecessors | 19.093 | 190.565 | 17.887 |
| DAG Join, 10,000 predecessors | 242.753 | 18,576.090 | 245.714 |
| Fixed Context loop, 1,000 rounds | 81.219 | 50.869 | 70.656 |
| Fixed Context loop, 10,000 rounds | 810.929 | 506.619 | 701.386 |
| Fixed Context loop, 100,000 rounds | 8,125.431 | 5,078.131 | 7,014.522 |
| Parallel loop, 32 branches and 24 rounds | 49.595 | 41.944 | 38.865 |
| Parallel loop, 256 branches and 24 rounds | 1,089.656 | 1,035.972 | 292.756 |
| Sync Map, 100,000 units | 324.488 | 192.303 | 270.276 |
| Async immediate Map, 100,000 units | 309.289 | 167.312 | 243.251 |
| Async suspending Map, 100,000 units | 435.844 | 279.836 | 372.209 |
| Pydantic chain, 1,000 nodes | 60.392 | 22.779 | 36.125 |
| TypedDict chain, 1,000 nodes | 50.233 | 18.920 | 26.873 |
| Pydantic conversion, 1,000 values | 8.497 | 6.116 | 11.391 |
| TypedDict conversion, 1,000 values | 5.764 | 4.080 | 5.694 |
| Context mapping, 100 updates | 265.739 | 56.799 | 80.902 |
| Context list, 100 local writes | 3,161.843 | 65.564 | 86.930 |
| Context list, 100 reads | 3,143.175 | 37.347 | 56.834 |
| Eight concurrent 1,000-node chains | 196.807 | 100.578 | 127.238 |

Context cases include initial capture of 20,000 nested values. Raw Map samples cover 1,000, 10,000, and 100,000 units per mode. The optimized 10,000-node sync chain took 46% less time than the original. The 256-branch loop took 73% less. Isolated Pydantic conversion rose from 8.497 to 11.391 ms per 1,000 values with revalidation. The end-to-end chain still improved through sharing already-validated edge snapshots and avoiding per-node tasks.

The concurrent run measured gaps between event-loop scheduling ticks. The p95 gap was 0.161 ms originally, 6.576 ms on the reference, and 0.553 ms after the change. The optimized batch traded a larger scheduling gap for higher throughput, and its largest observed gap was 0.832 ms. A single long-running synchronous handler remains cooperative only at the call boundary.

### Live allocations during downstream execution

| Scenario | Original | Reference | Optimized |
| --- | ---: | ---: | ---: |
| 100 MB upstream output projected to 1 KiB | 11,292 B | 9,012 B | 11,244 B |
| 100 MB first Map input before the final unit finishes | 100,013,907 B | 100,013,250 B | 14,170 B |

These are Python allocations reported by `tracemalloc`, measured inside the downstream operator. Each scenario generated the large value inside the workflow. Map peak memory stayed near 100 MB because inputs are validated and prepared before dispatch. The successful unit releases its payload as soon as it has no remaining consumer.

## Remaining limits

- A Join across sibling-loop exits can still have a predecessor whose route never resolves. The regression makes this case return `WORKFLOW_STALLED` if a selected input remains. There is no speculative skip to manufacture a complete result.
- Pydantic private state is initialized for materialized instances. Validators may run on an existing instance's field data again, so boundary validation can normalize that data. Ambiguous extras that shadow known field names are rejected. [Pydantic instance revalidation](https://github.com/pydantic/pydantic/blob/main/pydantic/config.py)
- Flat lists and mappings still copy their changed container layer. Appending to an ever-growing Context list retains the cost of copying the list layer.
- The reference is faster in the simple sync and Map workloads shown above. The existing task path remains in use for parallel nodes and arbitrary retry policies.

## Reproduction

From the workspace root, run the optimized harness at its recorded code revision.

```sh
uv run --no-sync python packages/autoagent-core/benchmarks/run_phase11.py \
  --revision f3309cc0213e08d61d19395583d5dba12d72162c \
  --output /tmp/core-gpt-optimized.json
```

For either other revision, export its `packages/autoagent-core` tree into a temporary directory and set `PYTHONPATH` to the exported `packages/autoagent-core/src`. Run the same script with that revision's SHA and a separate output path. The recorded `core_source` field identifies the imported implementation.
