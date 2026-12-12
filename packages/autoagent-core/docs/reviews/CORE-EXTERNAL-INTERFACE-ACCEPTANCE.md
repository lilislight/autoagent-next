# Core External Interface Simplification — 最终审查与验收

## 1. 基线

- 需求提交 `728febe55853bc23595ccb653a2343b85bac6093`；初次实现 `44651b09c791acb8ead9838cf2a06140c28eaa78`；初审基线 `6e26bae72d24770dc779e72abeab4d98cf2e1a62`。
- 最终审查源码 `08b1f077ba384cc2bf8a87bf596bff8fe36a0929`；生产源码树 `95dd3d50c355d5ee1d1e04a58f5539b1317d8c5f`。
- 依据 [维护需求](../requirements/CORE-EXTERNAL-INTERFACE.md)、DEC-038、[初版实现报告](../reports/REPORT-CORE-EXTERNAL-INTERFACE.md)、[复审修复报告](../reports/REPORT-CORE-EXTERNAL-INTERFACE-REVIEW-FIX.md)。

## 2. 审查结论

通过。Core Codec、EventSink、LoggingEventSink 与旧 JSON API 已删除；原生 Checkpoint、Runtime/User Event、独立同步 Handler、两个日志函数符合 DEC-038。Core 完成必要私有结构投影和恢复，不对业务值施加编码、深拷贝或可序列化检查。原有执行、控制、异常隔离、合法重入、事件序号及时间语义保持。未发现需要新增架构或功能的问题。

初审 R1：稀疏 Map Input Slot 缺失可被接受，后续 Entry/Retry 参数错误或 Stream 固定输入丢失。R2：顶层 Invocation Input 和普通 Node 固定 Input 缺失存在同类风险。最终修复检查尚未准入槽位、待执行 Entry/Retry、仍需原始 Input 的挂起/已接受 Continuation，并使用与 Runtime 相同的 retains_suspended_input 规则。核对 DAG/Loop Scheduler 初始入口与 Compiler 结构入口语义；零参、显式 None、已完成槽、合法释放的普通 Continuation、已耗尽 Retry 等继续允许。无新业务值验证、私有序列化机制或恢复框架；不改变 Checkpoint schema/version。R1/R2 关闭。

## 3. 验证证据与限制

实现方报告基线 17 个预期失败、13 个合法对照通过（另有聚合 Map 2 对照通过），最终 30 定向回归、160 相关回归、Core/workspace 各 826 passed；隔离无 Pydantic 821 passed/5 skipped、含 Pydantic 826 passed；ruff check、修改文件格式、diff check、wheel/sdist 构建通过。全仓格式检查仍有 9 份 Markdown 代码块差异。Review 核对源码、测试代码与报告；未独立运行测试或复现。

初版原始 Benchmark 33 项业务摘要和 Event 数量一致，24 项 Event 矩阵计数一致；逐项相对耗时中位数 +0.63%，Off −0.03%，RSS 142.10→142.09 MiB；Runtime Event 开启有小幅增加，接受该成本，不扩大优化。Map 5000×1 KiB 原生 Capture/Load 3.31/8.50 ms，旧含 JSON 94.60/118.86 ms；不同测量边界，不代表端到端持久化加速。最终 R1/R2 修复未重新测量性能。旧 Phase 4.3.2 benchmark 的一个断言在基线和候选均失败，不列入本次性能结论。

其他包未纳入本次功能验证；实现方报告 agent-rebuild 示例 file_tools_core_workflow.py 仍有旧 event_sink 调用，后续同步 main 时迁移。

## 4. 负责人验收与分支安排

2026-12-13 负责人明确确认验收并授权合并 main、删除已合入的 core-simplification 和 core-external-interface，随后从最新 main 创建 Core 开发分支。采用 core-dev 名称以保留历史 core 分支。Host / Agent 仍按独立开发分支原则经 main 同步；本次不授权其代码迁移或合并。分支操作实际结果以 GitHub refs 为准。
