# Phase 4.2 — CommandTools 最终验收

- 日期：2026-12-14；负责人明确确认独立验收。
- 分支：agent-rebuild；最终生产/测试/CI 基线 `999e00c3564a7ebe9d0cd79c0f409d5bb4604d42`；实现报告基线 `7c551a206280e09f584031c291e15676b053f6c4`。
- 依据：[正式需求](../requirements/PHASE4.2.md)、[审查与复审](PHASE4.2-REVIEW.md)、[实现报告](../reports/REPORT-PHASE4.2-COMMAND-TOOLS.md)、AD-013/014/015。
- **结论：Phase 4.2 CommandTools 已验收；整个 SDK 的 Windows Core 兼容性尚未验收。**

## 1. 功能与架构

两个 FunctionTool、str/argv、独立 cwd/env、Shell 选择、yield 与硬超时、合并管道、有界输出、非消费 Cursor、stdin、read/wait/write/terminate/list、实例资源关闭均符合设计。复用 V2 成熟逻辑并删除旧架构；无额外依赖、Host/Session/Core Runtime 耦合、Rule/Resolver、PTY、Backend/Service 或日志引擎。F1（路径与链接语义）、F2（Windows 有效 cwd/PATH/PATHEXT）、F3（初始 stdin 引用）经源码复审及真实回归通过。生产源码净增导出计 1348 行；保留现有实现，不要求进一步重构。

## 2. 验证证据

Review Agent 已在复审时直接核对 [Run 49245841179](https://github.com/lilislight/autoagent-next/actions/runs/49245841179) 的实际 Job 和日志：

| 平台 | Agent 包 | Core 包 | 五个独立示例 |
| --- | --- | --- | --- |
| Linux | 84 passed, 1 skipped | 826 passed | 通过 |
| macOS | 84 passed, 1 skipped | 826 passed | 通过 |
| Windows | 84 passed, 1 skipped | 824 passed, 2 failed | 通过 |

Python 3.12；Agent 跳过项仅平台专属测试，Linux 隔离包 84 passed, 1 skipped、全仓 910 passed, 1 skipped，lint、指定 Python 目录 format、构建通过。FileTools 既有测试也在三平台通过。性能复测见报告：16 MiB 输出 47.568 ms，8 并发 37.209 ms，分页 17.564 ms；峰值基本不变或略降。16 MiB 单项比初版慢约 15%，样本不足以认定稳定退化，不要求优化。此处沿用已核查 CI 和报告数据，不声称本次重新运行本地测试或基准。

## 3. 验收范围调整与待办

负责人确认按 AD-013 独立验收 Agent 基础组件；此前审查 §4.3/§6.3 的整个 SDK 三平台全绿阻塞条件，仅对 CommandTools 独立验收解除，不取消整个 SDK 的跨平台要求，不豁免 Core 缺陷，不改变 PHASE4.2 功能契约。跨平台工作流保留；Windows Core 的三个累计问题（elapsed_ns=0、Operator 超时迟到结果、Stream 超时后 finish）由 core-dev 独立调查，验收合 main 后同步 agent-rebuild 并重新验证整个 SDK。不得通过 skip/xfail、放宽语义或虚构正耗时掩盖失败。

Windows 进程清理仍为 best-effort；现有 Windows 测试实际触发清理路径，但未直接断言孙进程退出，不能宣称完整进程树清理已充分证明。PowerShell 测试按解释器可用性运行，日志未分别列出两者实际执行状态。主动逃逸进程、非 UTF-8 原生输出及 Windows 非 subprocess 事件循环等边界按原需求保留。以上限制不阻塞本次独立验收。

## 4. 后续

Phase 4.2 结束；按需继续其他 Built-in Tools 或进入 MCP 设计。Rules、内置 OperationResolver、独立 Environment 仍暂缓。未合并 main，未修改生产代码或 Core 验收状态。
