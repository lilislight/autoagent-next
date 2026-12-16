# Invocation Result Context — 最终验收

## 1. 基线与结论

2026-12-17 负责人确认正式验收并授权合入 main、随后经 main 同步 agent-rebuild 与 host。开发分支 core-dev，需求提交 `2d9ec621d2a8d92325bfef36835e13cfafd1a464`，实现及测试提交 `b53e5c02a8ba6aca75f42b067f427f4da1251a21`，报告提交 `30408e0f7a6ad169c57ef370165d504aed2459f5`，生产源码树 `773db43b1061b767d4c5b88676fc46ab7a676b1d`，测试源码树 `94e027271d01d96c44abbdaec23577428790e2e3`。验收通过，不新设 Phase，不扩大修改范围。

依据：[专项需求](../requirements/INVOCATION-RESULT-CONTEXT.md)、DESIGN §11–12、DEC-041、[实现报告](../reports/REPORT-INVOCATION-RESULT-CONTEXT.md)。

## 2. 功能、所有权与生命周期

- InvocationResult.context 为只读 Mapping，默认提供（无数据为空 Mapping），保留原构造、outputs、errors、state 与 Control API；不增加可选配置。
- RuntimeState 唯一可写 Context dict；原 MappingProxyType 由 Hook 与 Observation 共享，Result 直接读取，不建立镜像、不复制业务子对象。Observation 不反向持有 RuntimeState。终态可复用原 Observation 和 Context 视图，无须遍历 Context。
- created 返回初始 Context，resident result/watch 为当前 live view；paused/suspended 的控制返回独立顶层浅快照。completed/failed/cancelled 均保留实际提交 Context，Binding 失败不发布、Condition 失败不回滚、取消及放弃工作不追加迟到提交。native cancellation 与内核异常沿用原异常及终态查询契约。
- 移除旧 clear_context 与不再使用的 EMPTY_CONTEXT；_finish 继续释放 RuntimeState、IR 和执行资源。弱引用回归确认删除的旧值可释放，终态 Context 随最后 Result 引用释放，不保留完整执行状态。终态保留业务数据的成本属于已批准的方案 A。
- Patch 完整提交后，非空 set 或实际删除调用现有 publish；不比较业务值相等性；None、空 Patch、仅删除缺失键及拒绝 Patch 不产生独立 Context 通知。已有通知可合并，不新增队列、任务或 Event；测试覆盖中间节点仅 Context 更新时唤醒 Watch 及无效操作不唤醒。
- Checkpoint 捕获/恢复的格式、结构、版本保持不变，恢复通过 RuntimeState 创建新的观察及 live 视图；Unload 释放 Invocation 内部引用，外部旧 Result 与快照可存活，不绑定新驻存期。事件级别、数据、序列及原有控制和调度不变。
- 生产改动限 4 个文件，新增 10 行、删除 10 行，无新增依赖，符合最小实现原则。新增及扩展的测试覆盖并行、Map、Loop、任意业务值、快照、终态、Watch、恢复和引用寿命。

## 3. 验证证据

Review 核对生产及测试差异，并直接读取 [Core CI 49839537362](https://github.com/lilislight/autoagent-next/actions/runs/49839537362) 三个 Job 原始日志，确认 checkout `b53e5c02a8ba6aca75f42b067f427f4da1251a21` 与最终报告提交的生产及测试树一致。

| 环境 | 结果 |
| --- | --- |
| [Linux Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569095033) | 864 passed，4.84s |
| [macOS Intel Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569095073) | 864 passed，15.67s |
| [Windows Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569094251) | 864 passed，9.72s；既有 Timing 专项五轮各 25 passed |
| 实现方本地 | 277 定向（RuntimeWarning 视为错误），Core/Workspace 各 864 passed |
| 实现方隔离与构建 | 859 passed/5 skipped（可选 Pydantic），sdist/wheel 成功 |
| 实现方静态检查 | Ruff lint、Python format、diff check 通过；9 份既有只读 Markdown 格式差异保留 |

Review 未独立重跑本地完整测试、探针或基准；macOS ARM 与合并后 Agent/Host 集成尚未验证。

## 4. 性能与限制

实现方同环境微基准（基线→候选，μs）：单节点无 Patch 53.62→55.55；20 节点无 Patch 677.06→670.15；20 节点 Patch 无 Watch 768.80→764.94；有 Watch 770.35→776.01。普通执行未观察到明显退化，小幅波动不作为确定加速或回退。Result 查询 4096 键 0.490→0.497，稳定边界 0.519→12.125，预构造 Invocation 终态结算 52.09→44.08。稳定边界按 Context 键数浅复制，是已批准语义的必要成本；实时读取及终态移交无需遍历 Context。未独立复测，不声称终态确定加速；未测峰值内存、高并发 Watch 逐次消费或完整历史 Benchmark。不为无关优化扩大本次范围。

## 5. 集成授权

负责人授权 Core 合 main，并由 agent-rebuild、host 通过 main 同步，保留各自独立开发成果。Host 后续 Invocation/Task/Result 功能设计将 Context 纳入可消费原生产物，与 outputs/errors/state 一同考虑；外部持有、投影、编码、保存及释放策略在 Host 后续阶段确定，不提前批准物理 Storage/DTO/Session 或生产实现。Core 不新增结果释放 API、终态 Checkpoint 或 Context 历史。
