# Core Benchmark 归档索引

## 归档说明

本次仅整理历史 Benchmark 及其对应代码，不新增测量，不改变执行负载。整理前版本：`ea0219dcb347d2e44e28b3640534286e7c9325d1`。

按评估阶段保存脚本和原始数据。已有 8 份 JSON 原样保留（包含历史命令、路径与环境元数据）；旧脚本按可追溯的 Git 版本恢复，当前四个脚本独立保留在 Phase 3.1。历史结果没有足够证据时不补造 revision、样本或环境信息。历史报告中的旧路径保留原样，以下索引提供新的有效路径。

## 阶段归档

| 目录 | 对应脚本快照 | 原始结果与报告 |
| --- | --- | --- |
| [phase1-execution-kernel](../../benchmarks/phase1-execution-kernel/) | [86acfcb] (首次提交结果的版本) | [results.json](../../benchmarks/phase1-execution-kernel/results.json)，[基础报告](REPORT.md) |
| [phase1.1-core-optimization](../../benchmarks/phase1.1-core-optimization/) | [9ca8cc2] (对比结果归档版本，脚本与 f3309cc 相同) | [baseline-86acfcb.json](../../benchmarks/phase1.1-core-optimization/baseline-86acfcb.json)、[reference-89ac567.json](../../benchmarks/phase1.1-core-optimization/reference-89ac567.json)、[optimized-f3309cc.json](../../benchmarks/phase1.1-core-optimization/optimized-f3309cc.json)，[Phase 1.1 报告](REPORT-PHASE1.1.md) |
| [phase1-stabilization](../../benchmarks/phase1-stabilization/) | [decd810] | [core-decd810.json](../../benchmarks/phase1-stabilization/core-decd810.json)、[retention.json](../../benchmarks/phase1-stabilization/retention.json)，[整合报告](REPORT-CONSOLIDATION.md) |
| [phase1-data-processing](../../benchmarks/phase1-data-processing/) | [b4ac68a] | [baseline-9ea658a.json](../../benchmarks/phase1-data-processing/baseline-9ea658a.json)、[updated-b4ac68a.json](../../benchmarks/phase1-data-processing/updated-b4ac68a.json)，[数据处理报告](REPORT-DATA-PROCESSING.md) |
| [phase2-invocation-control](../../benchmarks/phase2-invocation-control/) | [18567ff]（已验收基线） | [控制报告](REPORT-INVOCATION-CONTROL.md)，历史初始 JSON 缺失；后续同环境复测已归档，见下文 |
| [phase3.1-resumable-execution](../../benchmarks/phase3.1-resumable-execution/) | [a9591bf]（当前脚本） | [可恢复执行报告](REPORT-RESUMABLE-EXECUTION.md)，历史初始 JSON 缺失；后续语义修复及最终优化测量已归档，见下文 |

[86acfcb]: https://github.com/lilislight/autoagent-next/tree/86acfcb72364f783b1bced807d25f66833de8a06/packages/autoagent-core/benchmarks/
[9ca8cc2]: https://github.com/lilislight/autoagent-next/tree/9ca8cc2b758272bacd20b790a3dea1d3f6679e29/packages/autoagent-core/benchmarks/
[decd810]: https://github.com/lilislight/autoagent-next/tree/decd8100182e3f244e5c706cee11eca8a2481549/packages/autoagent-core/benchmarks/
[b4ac68a]: https://github.com/lilislight/autoagent-next/tree/b4ac68aabd966d7944a5da1697d0e90369deb6ee/packages/autoagent-core/benchmarks/
[18567ff]: https://github.com/lilislight/autoagent-next/tree/18567ffd8d5e88ac9a8f6870ee826eb17cef3da7/packages/autoagent-core/benchmarks/
[a9591bf]: https://github.com/lilislight/autoagent-next/tree/a9591bf098008b38d8131f0909581364de863769/packages/autoagent-core/benchmarks/

脚本快照取自以上可验证的提交。Phase 1 初始结果、稳定性 retention 结果未在 JSON 内独立记录完整被测 revision；相应快照是基于提交及报告确定的归档依据，不代表已重新验证每次历史运行。Phase 2 目录是最终验收基线脚本，不保证与该阶段每一次早期测量的脚本完全相同。Failure Policy 是 Phase 1 后续修复，报告见 [REPORT-FAILURE-POLICY.md](REPORT-FAILURE-POLICY.md)，本次未发现单独提交的原始 JSON，不人为分配现有数据给该评估。

## Phase 3.1 最终验收测量

验收源码：[`6de6b9a`](https://github.com/lilislight/autoagent-next/commit/6de6b9aba882876ec1082cbc05834e4609f87150)。脚本及原始数据均保留，以下为后来提交的复测，不是补造初始缺失的 JSON。

- 语义修复：见 [REPORT-PHASE3.1-SEMANTICS-FOLLOWUP.md](REPORT-PHASE3.1-SEMANTICS-FOLLOWUP.md)；Phase 2 目录的 `semantics-review-core-18567ff.json`，以及 Phase 3.1 目录的 `semantics-review-*.json`。
- 最终性能对照：见 [REPORT-PHASE3.1-PERFORMANCE.md](REPORT-PHASE3.1-PERFORMANCE.md)。[Phase 2](../../benchmarks/phase3.1-resumable-execution/hotpath-core-18567ff.json) · [语义修复版](../../benchmarks/phase3.1-resumable-execution/hotpath-core-71cba5c.json) · [最终优化版](../../benchmarks/phase3.1-resumable-execution/hotpath-core-optimized.json)。
- 控制及驻存：[优化前](../../benchmarks/phase3.1-resumable-execution/hotpath-control-71cba5c.json) · [优化后](../../benchmarks/phase3.1-resumable-execution/hotpath-control-optimized.json)。
- Profiling：[优化前](../../benchmarks/phase3.1-resumable-execution/hotpath-profile-71cba5c.json) · [优化后](../../benchmarks/phase3.1-resumable-execution/hotpath-profile-optimized.json)，使用同目录 `profile_core.py`。

最终三版本使用相同环境，30 项负载各预热一次、测量五次；Phase 2 归档脚本与 Phase 3.1 脚本仅有 Result 状态查询适配差异。最终源码树 SHA 与测量记录一致。优化版相对 Phase 2 的逐项相对耗时中位数 +2.31%，相对 `71cba5c` -2.10%；接受剩余成本。具体样本和局限见报告，未重新运行测量。

## Phase 3.2 Invocation Interaction

验收源码：[`4892ff6`](https://github.com/lilislight/autoagent-next/commit/4892ff66e971eb66c59f6baa20a2b15babdcaddf)，Core 源码树 `21aa14f59ccab28f92d6d1dbc1f89c610e13bf9b`。原始测量候选为 `da026f4`（源码树 `d20906ab2b0b7333d1d1556a4957b0f5c52763bc`），基线为 `6de6b9a`。最终 Watch loop 修复仅重新执行行为及工程检查，未重跑 Benchmark，不将历史数字标记为最终源码的实测结果。

- [归档目录](../../benchmarks/phase3.2-invocation-interaction/) · [实现、测量及修复报告](REPORT-PHASE3.2.md)。
- 核心矩阵使用 Phase 3.1 的 `run_phase11.py`：[首轮基线](../../benchmarks/phase3.2-invocation-interaction/phase31-baseline.json) · [首轮候选](../../benchmarks/phase3.2-invocation-interaction/phase31-candidate.json) · [复测基线](../../benchmarks/phase3.2-invocation-interaction/phase31-baseline-reverse.json) · [复测候选](../../benchmarks/phase3.2-invocation-interaction/phase31-candidate-reverse.json)。
- 交互与驻存：[脚本](../../benchmarks/phase3.2-invocation-interaction/run_interaction.py) · [基线数据](../../benchmarks/phase3.2-invocation-interaction/interaction-baseline.json) · [候选数据](../../benchmarks/phase3.2-invocation-interaction/interaction-candidate.json)。

每轮 30 项核心负载各预热一次、测量五次；相对耗时变化中位数 +0.13%、+0.85%（正反顺序），未发现需扩大优化范围的性能问题。交互及驻存样本、限制以报告为准。

## Phase 4.1 Node & Edge Settlement Semantics

验收源码：[`4c84005`](https://github.com/lilislight/autoagent-next/commit/4c84005eab623511b5075eff570bf9a7f03b8292)，Core 源码树 `60b238f47b3a7547220eebaa2374cbc68dc4e73d`。最后一轮测量候选为 `a4e024494d4199fa3dbf30bb0960065afb8def10`（源码树 `179524317a05db3e7179c299650bef7073f6b0ea`），基线为 `4892ff6`。最终 R1 失败路径修复未重测。

- [归档目录](../../benchmarks/phase4.1-settlement-semantics/) · [比较脚本](../../benchmarks/phase4.1-settlement-semantics/run_comparison.py) · [实现与验证报告](REPORT-PHASE4.1.md)。
- 最新四批：[基线首批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase3-baseline-first.json) · [候选首批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase41-candidate-first.json) · [候选第二批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase41-candidate-second.json) · [基线第二批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase3-baseline-second.json)。

30 项 quick 负载每批预热一次、测量九次；合并每侧 18 个样本，逐项相对耗时变化中位数 -0.69%，22/30 降低。原始 JSON 已核对，未独立重跑；仅代表前一候选源码及指定环境，最终修复的性能接受基于变更范围和已有证据。

## Phase 4.2 Runtime Event / Phase 4.2.1

验收源码：[`3cded05`](https://github.com/lilislight/autoagent-next/commit/3cded05c08249308692c7c323a3e10eb76d4529a)，Core 源码树 `54b6c26f594ee19fc490e55f1ad6116eb08b8a2f`。初版 `1522c15` 源码树 `663b7f025dbebdadc14acfaa3a33fdcf8a372acb`，修复性能候选 `642aaff` 源码树 `06bff2e801f9354625591547b25406a82e899bee`。最终 `9b5cae0` 与 `3cded05` 小修复未重跑 Benchmark。

- [初版归档及脚本](../../benchmarks/phase4.2-runtime-event/) · [初版报告](REPORT-PHASE4.2.md)。
- [三版本对照、成本探针、原始数据与仅修复补丁](../../benchmarks/phase4.2-runtime-event/review-fixes/) · [最终修复报告](REPORT-PHASE4.2.1.md)。

同环境三版本正反两轮，每轮每个场景预热一次、测量五次。合并每侧十个样本，50K Map Standard 489.99→406.60 ms（-17.02%），Full 504.08→421.39 ms（-16.40%）；全部 44 项配置 Event 数量不变，指定驻存样例无明显退化。原始数据已核对，未独立重测。以上仅对应 `642aaff` 与历史基线；最终验收接受小修复范围及已有证据。

## 使用当前 Phase 3.1 脚本

从仓库根目录运行，根据需求选择工作负载，不需要每次修改都执行全部 Benchmark。以下使用新结果文件名，正式测量将 LOCAL 替换为实际 revision；Invocation Control 脚本的历史接口不接受 --revision，需另行记录 revision、环境和参数。

```bash
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_phase1.py --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/phase1-workloads-LOCAL.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_phase11.py --revision LOCAL --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/core-matrix-LOCAL.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_data_processing.py --revision LOCAL --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/data-processing-LOCAL.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_invocation_control.py --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/invocation-control-LOCAL.json
```

每次正式测量采用独立结果名，不覆盖旧数据。历史脚本面向对应版本的 Core API，不承诺在最新 Core 上直接执行；复现时应使用相应历史 checkout、依赖环境及报告参数。当前 Phase 3.1 脚本也未因本次目录整理而重新运行。

后续新 Phase 或重大架构变化应创建独立的明确命名目录。同一评估范围内小修复可沿用目录，但保留每次结果及对应代码版本。原始数据与脚本存于 benchmarks，中文分析及结论存于 docs/reports。
