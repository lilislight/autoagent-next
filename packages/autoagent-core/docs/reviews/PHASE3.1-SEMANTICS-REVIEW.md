# AutoAgent Core — Phase 3.1 Design Semantics Preservation Review

## 1. Scope and precedence

- Branch: `core`.
- Reviewed source baseline: `a9591bf098008b38d8131f0909581364de863769` (source unchanged at review-document commit `d86066b60ab1aa18943c589d33a00008573109d9`).
- Read [AGENTS.md](AGENTS.md), [PHASE3.1.md](PHASE3.1.md), and [PHASE3.1-REVIEW.md](PHASE3.1-REVIEW.md) together with this supplement.
- This document supplements the existing Phase 3.1 consolidated review; it does not replace all R1–R8 requirements. Where this document explicitly withdraws or narrows a previous review suggestion, use this newer direction.
- The project owner has confirmed the general principle: do not narrow the agreed design merely for implementation convenience, logical closure, or performance. Keep the existing supported semantics and legitimate validation boundaries. This is a correction and clarification of the current milestone, not Phase 3.2 or a request to implement new capabilities.

Evidence: the additional Compiler issue was identified by static inspection of the reviewed source and requirements. It has not been independently executed in a local test environment. Other items below distinguish corrections to earlier review suggestions, implementation safeguards, and test-coverage follow-up. The current coding work may already address some of these items; verify against the latest working version instead of duplicating fixes.

## 2. Summary

| ID | Item | Classification |
| --- | --- | --- |
| S1 | Streaming continuation with an unannotated intermediate handler | New Compiler over-restriction; fix and test |
| S2 | Mandatory terminal paths and extra static rejection | Withdraw the earlier R8a rejection recommendation; preserve legal indefinite suspension |
| S3 | Runtime API availability versus continuation registration | Preserve existing behavior during R5 optimization |
| S4 | Error classification versus user-defined exceptions | Clarify R3/R7 repair constraints |
| S5 | Preservation of Phase 2 behavioral guarantees and graph/control semantics | Regression audit; no speculative redesign |
| S6 | Requirements and implementation alignment | Apply the new AGENTS.md principles to all current fixes |

## 3. S1 — Do not reject a valid streaming continuation because an intermediate return annotation is missing

Source: [compiler/compiler.py:263–325](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/compiler/compiler.py#L263-L325), [handler classification:345–410](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/compiler/compiler.py#L345-L410).

The existing compiler treats an unannotated ordinary handler return as `_MISSING` and includes it in `results`. When another handler supplies stream chunks, the following check rejects the entire Operator:

```python
if chunks and results:
    raise ContractError(
        "A streaming operator must finish with a streaming handler."
    )
```

The established streaming rule is valid: a Stream-configured Node completes through a terminal streaming segment, and a streaming segment cannot suspend. However, an unknown return annotation does not establish that the ordinary handler will return a normal terminal business value. Phase 2 permits explicit contracts to supply missing annotations; Phase 3.1 requires explicit contracts to support ordinary intermediate handlers followed by a streaming continuation.

Illustrative regression case (use the real public construction API and existing StreamReducer in the test):

```python
def entry(value: int):
    return RuntimeAPI.current().suspend(
        request="continue",
        output=value,
    )

def finish(output: int, response: int) -> Iterator[int]:
    yield output
    yield response

operator = Operator(
    id="stream_after_wait",
    handler=entry,
    continuations={"finish": finish},
    contract=OperatorContract(
        input=ValueContract(int),
        output=ValueContract(int),
        chunk=ValueContract(int),
    ),
)
```

With a compatible Stream/reducer configuration, this Operator should compile, suspend and resume into the streaming continuation. The example does not prescribe reducer implementation or change its contract.

### Required behavior

- Distinguish known incompatible declarations from missing or statically indeterminate annotations.
- Where an explicit contract supplies the necessary information, do not require an ordinary intermediate handler to annotate `-> Suspension` solely to satisfy Compiler classification.
- Preserve the established runtime checks: invalid returned values fail at their proper execution/contract boundary; do not silently accept an ordinary final result in place of the configured terminal stream or allow streaming segments to suspend.
- Keep the existing parameter contracts for continuation output and response. Do not remove unrelated type, arity, chunk or value checks, or add a new public contract mechanism just to solve this issue.
- Consider other statically indeterminate annotations (such as Any) under the existing explicit-contract rules rather than adding a blanket ban. Do not infer or introduce new guarantees beyond the agreed contract.

### Acceptance

Add a behavioral regression for the unannotated Entry with explicit input/output/chunk contracts and a valid streaming continuation, including actual suspend/resume and reduced final output. Cover an analogous ordinary intermediate continuation where relevant. Preserve rejection of a genuinely incompatible declared terminal return and runtime rejection of an actual invalid return, according to existing requirements. Preserve ordinary streaming Operators and existing inference behavior where no explicit contract is provided.

## 4. S2 — Withdraw unnecessary terminal-path and no-continuation restrictions (R8a/R8b)

**This section supersedes the earlier R8a recommendation to add a compile-time rejection for Entry annotated only as Suspension with no registered continuations.** Do not add that new prohibition merely because the declaration appears pointless. If already added in the current repair, remove the newly introduced restriction unless there is an independently established and approved contract requiring it.

The existing agreed rule is that an actual returned Suspension must identify a valid registered continuation: zero registrations cannot accept a suspension, a single registration may be implicit, multiple registrations require an explicit target. An invalid returned Suspension fails at runtime as a non-retryable contract error. Constructing a Suspension without returning it has no effect, subject to the existing API authorization and streaming rules.

There is no separate requirement that every Operator definition must have a statically demonstrable successful terminal path. A handler can fail, never terminate normally, or be cancelled; an explicitly contracted Operator may repeatedly suspend into itself or other registered handlers indefinitely.

Preserve:

- Operators with explicit final contracts whose handlers are all annotated Suspension and whose actual returned suspensions have valid targets.
- Repeated and self-directed continuations, with no artificial limit or compulsory normal terminal handler.
- Existing runtime rejection of invalid suspension targets and existing inference failure where no final contract can be determined.
- No new static rejection solely because the declared behavior has no apparent useful success path.

This does not require accepting an invalid actual suspension, weakening existing contract checks, or adding missing functionality. R8c remains a limited annotation inference usability item: common type aliases/explicit contracts remain acceptable; do not build a general schema-equivalence system merely to remove the inconvenience.

## 5. S3 — Runtime API is not conditional on having continuations (R5)

Current source creates a RuntimeAPI for the active Operator segment independently of its continuation registrations. This is appropriate. See [suspension.py](https://github.com/lilislight/autoagent-next/blob/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/src/autoagent/core/suspension.py).

Do not introduce any of the following as a performance optimization:

- Refusing RuntimeAPI.current() solely because an Operator has no continuations.
- Preventing a non-streaming, authorized handler from constructing an unused Suspension solely because no continuation is registered.
- Making a separate declaration of Runtime API usage mandatory for previously valid Operators.
- Disabling other ordinary supported operations or changing when actual suspension validation takes place simply to avoid allocating objects.

Runtime API access is a general segment capability; suspension acceptance is a particular operation with its own constraints. Future capabilities are not part of this milestone, but the API must not be made conditional on Suspend usage.

Lazy allocation and other low-cost internal representations are allowed if they preserve current observable semantics, same-task authorization, normal nested use, stale capability rejection, streaming restrictions, and the returned-control-result model. No new fast path is required if profiling shows little benefit.

Acceptance: verify ordinary Operators without continuations can access the Runtime API in an authorized segment and construct but discard a Suspension without causing suspension or an extra contract failure. A truly returned Suspension without a valid target must still fail. Keep existing task/segment isolation and performance tests. This is a regression safeguard, not an assertion that the reviewed baseline already contains the proposed restriction.

## 6. S4 — Fix error classification by origin, not by weakening user Retry contracts (R3/R7)

R3 and R7 remain valid repair items. Core-generated Runtime API authorization/contract violations must not become ordinary retryable operator failures. At the same time, the repair must not turn every user-raised ContractError (or every exception with a similarly named type) into a non-retryable error.

- Preserve the established RetryPolicy behavior for user business exceptions, including an intentionally raised ContractError, unless another established execution rule applies (e.g., timeout).
- Classify genuine Core API misuse and Core contract-validation failure according to their origin. The choice of internal exception type is left to implementation.
- Do not automatically fail an invocation because user code caught and handled an API error; settle the handler's actual result.
- Preserve native cancellation, genuine internal defect propagation, and R1/R7 timeout semantics. Where error precedence is genuinely ambiguous, report the case instead of inventing a restrictive policy.

Acceptance: add contrasting tests with a RetryPolicy for an uncaught Core Runtime API violation, a user-raised ContractError eligible for retry, and a caught Runtime API error followed by a valid ordinary result. Preserve the timeout/cancellation regression cases.

## 7. S5 — Preserve valid combinations and behavioral regression coverage

The preceding review did not identify a broad new graph-shape or lifecycle restriction in the reviewed baseline. Do not turn that into a claim that every edge case has been dynamically verified.

The change from Phase 2 to Phase 3.1 replaced many invocation tests, legitimately including obsolete result and pause contracts. Verify that still-applicable behavioral guarantees have not been lost in the rewrite, particularly:

- Legal controls during failure settlement (including Cancel while fail-fast cleanup is in progress, subject to the agreed admission rules).
- Loop back-edge and scope progress across pause/resume, including existing supported nested and shared-header loops.
- Map worker or segment failure/termination must not leave the Drive waiting indefinitely.
- Confirmed errors do not by themselves invalidate otherwise legal controls or healthy remaining work under the selected failure policy.
- Partial batch Resume, multiple suspended Map units, repeated suspensions, explicit Pause priority, and preservation of committed results.
- Preserve previously agreed publication semantics: a subsequent edge-condition failure must not roll back already committed node output binding/Context updates.

Check the Phase 2 test baseline `18567ffd8d5e88ac9a8f6870ee826eb17cef3da7` against the current tests. Replace obsolete expectations where Phase 3.1 explicitly changes them; preserve the behavioral substance of still-valid tests. Do not require the old test structure or a one-for-one count. If an uncovered behavior is correct, add a meaningful regression only where useful. If it fails, report and fix the actual issue rather than forbidding the supported workflow or control sequence.

No new graph restrictions, forced normal termination, new control states, or additional mandatory declarations are authorized by this review. Conversely, existing approved restrictions (e.g., actual invalid continuation targets, strict control admission, atomic response acceptance, and task-scoped authorization) remain in force.

## 8. S6 — Apply the project rules during the current repair

Read the new Design Semantics Preservation section in AGENTS.md before continuing. R1–R7 and the remaining valid portions of R8 remain the earlier review's scope; this supplement clarifies how to implement them without reducing the agreed behavior. S1 is the concrete additional compiler fix; S2 withdraws an earlier over-strict recommendation; S3–S6 are implementation and acceptance constraints, not an invitation to add new frameworks or redesign the kernel.

- Review changes already in progress against these rules. Revert any unapproved restriction introduced merely to satisfy the previous review or benchmark target.
- If a new restriction, changed exception policy, or changed timing/control contract seems necessary, report the concrete conflict and proposed trade-off to the project owner before implementing the semantic change.
- Do not rewrite PHASE3.1.md to justify an implementation decision. Correct documented deviations and record approved clarifications explicitly.
- Deliver a short S1–S6 disposition alongside the original R1–R8 follow-up, describing actual changes, preserved behaviors, test evidence, performance impacts where relevant, and unresolved questions.
- Run the appropriate project verification commands and report only tests actually executed. Do not treat this document as proof of a reproduced failure or a completed implementation.

The goal remains a minimal, high-performance, stable and extensible Core that implements the agreed semantics without arbitrary restrictions. Optimize the implementation, not the definition of valid behavior.
