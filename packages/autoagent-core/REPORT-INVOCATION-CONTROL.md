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

## Final review follow-up

Compared with `ee5c88b`. The existing public control and result contracts still apply.

### Map worker defects

The baseline could strand the Map when a worker failed in retry bookkeeping or exited with an unexpected cancellation. A worker defect during cleanup could also be lost behind a unit failure or native cancellation. Worker task completion now wakes an unsettled Map, and shared task cleanup propagates internal faults after the remaining tasks settle. Abandoned operator failures still leave cancellation intact, and a retryable cleanup error no longer installs a new retry timer. Regressions cover attempt and retry faults, failure of another unit, explicit cancellation, repeated native cancellation, and delivery of the defect to the driver and accepted controls. [Invocation tests](tests/test_invocation.py)

### Cancellation retention

Terminal cleanup releases buffered activations and their intermediate outputs before waiting for tasks to finish. A gated cancellation exercise used an unresolved Join with a 100 MB input, a separate committed 100 MB exit and one confirmed branch failure. The cleanup gate remained closed for 50 ms before sampling. Both versions returned the committed exit and original error.

| Traced allocation | Baseline | Follow-up |
| --- | ---: | ---: |
| Before cancellation | 200,050,954 B | 200,050,954 B |
| While cleanup is still blocked | 200,053,634 B | 100,052,865 B |
| With the terminal result held | 100,030,653 B | 100,030,661 B |
| After releasing the result while Invocation remains live | 9,729 B | 9,729 B |

Peak allocation occurred before cancellation. The regression test checks the two snapshot lifetimes directly using weak references. [Retention tests](tests/test_retention.py)

### Loop control errors

Both `LOOP_NO_ROUTE` and `LOOP_BACK_EXIT_CONFLICT` produce an invocation-level `LoopControlError` with phase `scheduler` under `fail_fast`, `continue_running_node` and `continue_running_branch`. In all six cases the invocation failed, cancelled and awaited the independent running branch, and kept the already committed exit. The healthy branch's successor never ran. This matches the baseline behavior for these scheduler errors. [Loop tests](tests/test_loops.py)

### Verification and timing

Full and isolated pytest each passed **294 tests**, with runtime warnings and unraisable exceptions treated as errors. Ruff lint and formatting passed, and the wheel and source distribution built successfully.

The existing quick Core benchmark ran seven samples per case on Python 3.12.16 with Pydantic 2.14.4. Its median relative change across cases was **−0.36%**. One synchronous 100-item Map took 0.399 → 0.424 ms. Alternating baseline and follow-up rechecks showed an extra 0.016–0.023 ms for that small Map and changes between −1.25% and +0.32% across the 100,000-item synchronous and yielding Maps. The added completion callback runs once per worker. [Core benchmark](benchmarks/run_phase11.py)

## Final Phase 1 and 2 correctness fixes

Map workers check the shared outcome before publishing a returned value. A worker that finishes during cancellation or after another unit fails discards its result even if its operator returned successfully. The Map still releases its buffers before waiting for workers, and genuine worker defects still propagate. Regressions cover explicit and native cancellation and another unit's failure, each with and without aggregation. They also verify that a genuine worker `IndexError` reaches the driver and pending controls during cleanup. [Invocation tests](tests/test_invocation.py)

A regular node with a pending task cancellation exits the retry loop when an operator raises a business exception during cleanup. Explicit cancellation, native cancellation and `fail_fast` all prevent another attempt and backoff. A timeout remains retryable under its existing exception filter, including when the operator raises a business exception while unwinding the timeout. [Policy tests](tests/test_policy.py)

`LoopControlError` remains an invocation-level scheduler error outside node failure policy. The invocation awaits outstanding task cleanup and retains already committed exits. [Failure policy](README.md#failure-policy)

The full suite and the isolated Core suite each passed **308 tests**, with runtime warnings and unraisable exceptions treated as errors. Ruff lint and formatting passed. Both the wheel and source distribution built.

Compared with `6fc98c0`, the existing quick benchmark ran seven samples per case on Python 3.12.16 with Pydantic 2.14.4. The median relative change across all 30 cases was **+0.34%**. The 500-node synchronous chain took 14.283 → 14.318 ms. The 1,000-unit synchronous Map took 2.892 → 2.920 ms and the yielding Map took 4.210 → 4.258 ms. [Core benchmark](benchmarks/run_phase11.py)

A single-worker Map retained one 100 MB completed output and one 100 MB input that had yet to run. The active worker held a small input and waited at a cancellation cleanup gate for 50 ms before being allowed to return. In the fixed version `tracemalloc` reported 200,025,945 B before cancellation, 33,119 B with cleanup still blocked, and 12,334 B after releasing the terminal result while retaining the Invocation. Both versions released the large buffers during cleanup. The baseline raised `IndexError` when the worker returned, and the fixed version returned a cancelled result with empty outputs and errors.
