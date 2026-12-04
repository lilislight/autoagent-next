# Failure policy and occurrence lifecycle

`Workflow.failure_policy` is validated by the compiler and carried through `WorkflowIR`. The default `fail_fast` cancels ready work and outstanding tasks, including tasks whose results are awaiting commit. `continue_running_node` lets submitted tasks finish and commit while stopping downstream scheduling. `continue_running_branch` lets independent paths keep scheduling and propagates failed dependencies. All three report the first node failure after the applicable work and cleanup settle. Scheduler failures retain their own diagnostics, and external cancellation propagates to the caller.

Occurrences move from ready to running to completed after Runtime commits the result. Operators that exhaust retry and nodes that fail in mapping, execution or finalization become failed. A dependent Join becomes failed without executing. Occurrences prevented from executing or committing by cancellation become cancelled. Routing still produces skipped occurrences. A successful Context binding publishes before condition evaluation, so its writes remain visible to surviving branches if a condition fails.

The schedulers reuse edge resolution to distinguish failed dependencies from rejected routes. A failed Join releases buffered activations and discards late inputs. An affected loop allows independent work in its current iteration to settle, closes that scope with failure and publishes failed exits. Shared-header alternatives settle with the failed loop family. A small record of outstanding inputs protects a retired failed entry from being reactivated by late arrivals.

Runtime owns failure-policy decisions and task cleanup. Runtime state owns terminal transitions, scope counts and payload release. Scheduler deltas include failure metadata only on the failing path. Executor retry, Map, Stream and cancellation cleanup use their existing execution path. The implementation reuses the existing modules and grows production Python by 413 lines.

## Verification

The full workspace and isolated Core pytest suites each passed 251 tests, including 19 additional cases for the failure policies and occurrence lifecycle. Runtime warnings and unraisable exceptions were treated as test errors. Ruff lint and formatting passed. The Core wheel and source distribution built successfully.

The complete benchmark suite and the data-processing benchmark ran against `4641f5d` and the updated implementation on the same environment. Each measurement is the median of three timed runs. [Core benchmark](benchmarks/run_phase11.py) · [Data-processing benchmark](benchmarks/run_data_processing.py)

| Workload | Baseline | Updated | Change |
| --- | ---: | ---: | ---: |
| Sync chain, 10,000 nodes | 283.50 ms | 289.41 ms | +2.1% |
| DAG Join, 10,000 branches | 228.72 ms | 234.15 ms | +2.4% |
| Fixed loop, 100,000 iterations | 8,105.36 ms | 8,371.76 ms | +3.3% |
| Parallel loop, 256 branches | 294.39 ms | 309.66 ms | +5.2% |
| Sync Map, 100,000 items | 275.45 ms | 277.90 ms | +0.9% |
| Growing stream, 4,000 chunks | 4.68 ms | 4.78 ms | +2.2% |
| DTO Map, 4,000 items | 153.80 ms | 155.34 ms | +1.0% |

Across the Core benchmark matrix, the median relative time change was +1.4%. Two alternating nine-sample rechecks of the 10,000-branch DAG Join measured +3.6% and +4.1%. The Core retention benchmark increased peak traced memory by 1.2 KiB for a 100 MB output and by 0.5 KiB for a 100 MB Map input. The event-loop latency p95 moved from 0.146 ms to 0.155 ms.
