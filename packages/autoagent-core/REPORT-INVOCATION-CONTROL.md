# Invocation control verification

Implementation baseline `00376df` on `core`.

- The caller drives one Invocation across execution segments. The first drive fixes event-loop ownership. Pause leaves ready work and committed state available for the next run. Cancel shares cleanup with native drive cancellation. Accepted control waiters receive their boundary outcome even when another caller drives the invocation again.
- Terminal results contain detached exit-keyed outputs and genuine errors in confirmation order. A paused result has empty outputs and errors. The invocation releases its execution state and owner when it terminates. The driver and an accepted cancel caller receive one materialized terminal result.
- The three failure policies keep their existing scheduling rules. Node failures are recorded independently of control admission. A real stall adds a diagnostic, and a normal run without an exit or earlier error reports `WorkflowNoOutput`. Core defects terminate execution, release resources and propagate to the driver and accepted control waiters.
- Runtime reuses the existing scheduler, task dispatch and node executor. The implementation adds 182 net lines of production Python. Public callers, tests, examples and benchmarks use `Invocation` and the plural result fields.

## Tests and build

Full workspace and isolated Core pytest each passed **280 tests**, with RuntimeWarning and unraisable exceptions treated as errors. Ruff lint, formatting and Git whitespace checks passed. Core wheel and source distribution built successfully.

The control tests cover every admission state, pause/resume, cancellation of controls and drivers, cancellation during fail-fast cleanup, publication races, shared compiled workflows across threads with separate loops, scheduler diagnostics and propagation of Core defects to accepted controls. Retention tests cover attempt payload release, paused outputs and terminal result ownership.

## Benchmarks

The existing full Core and data-processing benchmarks ran against `00376df` and the Phase 2 implementation using the same environment. Timings are medians of three samples. Failure comparisons used five samples in a separate run. [Core benchmark](benchmarks/run_phase11.py) · [Data benchmark](benchmarks/run_data_processing.py) · [Control stress benchmark](benchmarks/run_invocation_control.py)

| Workload | Baseline | Phase 2 |
| --- | ---: | ---: |
| Synchronous chain, 10,000 nodes | 289.91 ms | 293.02 ms |
| Async chain, 10,000 nodes | 312.93 ms | 317.74 ms |
| Wide DAG Join, 10,000 branches | 234.88 ms | 235.34 ms |
| Fixed loop, 100,000 iterations | 8,381.66 ms | 8,392.82 ms |
| Parallel loop, 256 branches | 309.03 ms | 309.34 ms |
| Synchronous Map, 100,000 units | 277.17 ms | 273.83 ms |
| Growing stream, 4,000 chunks | 4.75 ms | 4.73 ms |
| 10,000 independent failures | 281.11 ms | 286.75 ms |
| One failure with 10,000 blocked successors | 40.18 ms | 40.33 ms |

The median relative change across the full Core benchmark matrix was **−0.1%**. Event-loop latency p95 was 0.154 ms on both versions. TypedDict conversion measured 5.37 ms versus 7.28 ms in that run. Two alternating rechecks of 15 samples measured 5.41–5.44 ms on the baseline and 5.42–5.46 ms on Phase 2.

The independent failure workload recorded all 10,000 genuine errors, with about 40 MB of peak traced allocations on both versions. The failed path recorded one error and used about 3.6 MB at peak on both versions. The seeded stress case ran 32 concurrent invocations over up to 20 drive segments with randomized explicit, paused and native cancellations. It measured 13.56 ms with 424,064 B peak and 1,000 B retained after the batch.

A paused, partially failed invocation retained a 100 MB committed payload. Cancellation returned it alongside the original failure. Peak traced memory was 100,047,949 B. With the invocation still reachable and its returned result released, traced memory was 7,237 B. These figures describe Python allocations in the measured workloads.

Controls are cooperative and bound to the owning loop. Synchronous operators can delay control admission, and pause waits for the complete node occurrence. Cross-environment migration and durable suspension remain deferred.
