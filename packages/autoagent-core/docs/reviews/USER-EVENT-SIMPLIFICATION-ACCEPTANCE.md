# User Event Simplification — Review 与验收

## 1. 基线

- 需求：`1f81f7dd46a97576a91ff556a8fea6a35c47d883`，见 [维护需求](../requirements/USER-EVENT-SIMPLIFICATION.md)、DEC-037。
- 实现：`518fed6b87d0405e9ad32ede22ea091690a1c5af`。
- 审查 HEAD：`e0193126c4a9613a1268d1507d5ccea456e40ce4`；生产源码树 `74e915a661b8d49068db6dc1bf6935be16dd42e0`。
- 实现方证据：[报告](../reports/REPORT-USER-EVENT-SIMPLIFICATION.md)、[原始 Benchmark](../../benchmarks/user-event-simplification/)。

## 2. 审查结论

未发现阻塞性问题。生产变更仅涉及 user_events.py、_user_event_recording.py、events.py 的 User Event 路径。

- Spec 和 Event 精确收敛为已批准的 2/5 字段；保留 frozen/slots、type 的非空校验与字符串子类规范化，data 原生引用直接交付，无附加来源或包装。
- Context、触发位置、运行时执行身份、控制与 Checkpoint 实现未修改；Recorder 保留同步即时交付、独立序号及错误隔离；日志继续提供 structured user_event，Runtime Event 路径不变。
- 沿用 Core Codec 的 user-event envelope；旧布局因字段数量不符被拒绝，保留 LoopIteration、ErrorInfo 和已注册业务值编码能力。旧 User Event JSON 不迁移，属于已确认的局部破坏性变更。
- 回归差异将执行来源断言移至 Mapper Context 或显式业务 data，保留 Map、Loop、Retry、Stream、SubWorkflow、Suspend/Respond、Continuation、错误、重入及恢复序号覆盖。没有删除其他已确认运行语义。

## 3. 验证证据及限制

实现方报告：定向 337 passed；Core/workspace 各 819 passed；隔离无 Pydantic 814 passed/5 skipped，含 Pydantic 819 passed；lint、变更 Python 格式、diff check、sdist/wheel 构建及日志示例通过。全仓 format 仍报告 8 处 Markdown 代码块格式差异，保留原文，非阻塞。

Review Agent 核对生产差异、回归测试差异、实现报告及原始 Benchmark。两轮各 24 个用例的计时中位数重新计算与记录一致，两类 Event 分类计数逐项一致。Map/User 耗时分别降低 15.20%、13.85%；Stream Chunk/User 分别降低 14.75%、13.73%。完整矩阵 large_output/Off 两轮分别增加 14.06%、23.52%；实现方报告独立交错新进程对照 0.854/0.855 ms，未复现明显退化，原因未确定。计数 Sink 不衡量长期保留所有 Event 的内存，不代表 Host Storage 性能。

Review Agent 未独立运行测试、构建或 Benchmark。合并后下游 Workspace 测试需在实际开发环境执行；不将 Core 验证结果视为下游集成实测。

## 4. 验收

负责人明确授权审查、验收及合并。基于上述源码与证据接受本次实现，Core 继续处于稳定维护阶段。按独立 Package 分支规则先合并 core-simplification 至 main，再由 main 同步 host 和 agent-rebuild，保留其他分支及其开发内容。合并状态以实际远端提交为准。
