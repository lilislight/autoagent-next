# Core — Invocation Result Context

## 1. 背景与目标

2026-12-16 负责人选择方案 A：默认返回 Context。基线 main `6a65cb760bd8b81e1f41d2e0693cbaea4b4a0283`，开发分支 core-dev。遵守根 AGENTS.md 与适用 Package 规范；不合并 agent-rebuild/host。

现有 Invocation 接收初始 Context，执行中由 OutputBinding 的原子 Patch 更新；非终态可由 Checkpoint 提取，终态却仅保留 Outputs/Errors/State。Context 是本次执行的公开业务状态，不应要求开发者增设出口 Node 才能获取。补充统一 Result 的 Context 观察与产物生命周期，不扩展执行模型。

依据 DESIGN §11、§12、§12.1、§12.4，DEC-041（补充 DEC-007、016、020、028、031）。

## 2. 公开契约

```python
invocation = Invocation(workflow, input=value, context={"messages": []})
result = await invocation.run()
result.outputs
result.context  # Mapping[str, Any]
result.errors
result.state
```

InvocationResult 增加只读 context 属性，始终提供 Mapping[str, Any]，没有初始或最终数据时为空 Mapping（不是 None）。保持既有构造签名、outputs、errors、state、控制 API；不增加 return_context/retain_context、Context key 筛选或独立查询接口。Context 与出口 Outputs 独立，不将 Context 混入出口映射。

| 读取方式 / 边界 | Context 语义 |
| --- | --- |
| created 的 invocation.result | 初始已提交 Context |
| resident 非终态 invocation.result / watch | 当前 Live Context，只读视图；已取得的 live Result 随该次驻存的已提交更新变化 |
| run/pause/resume 返回 paused/suspended | 当时稳定边界的独立顶层 Mapping 快照 |
| completed/failed/cancelled | 最终已提交 Context；终态 result、控制返回值和 watch 一致 |
| unloaded | invocation.result / watch 按既有规则不可读；外部已持有 Result 不失效 |

非终态稳定快照只隔离 Core 自己会修改的顶层 Mapping，原生业务子值共享引用，不递归复制、冻结、编码、校验或转换。调用方遵守语义只读；公开顶层禁止直接修改。开发者主动作为业务值传入的动态对象仍保留其行为，不因快照递归冻结。

## 3. 提交与观察

- 只返回实际已提交 Context：初始未删除键、成功 OutputBinding 的 Set/Delete，保留 None 与键缺失的区别。Patch 原子性、同 key set/delete 错误、删除不存在键幂等、Binding 失败不发布、Condition 失败不回滚已提交 Patch、失败/取消时不提交被放弃工作均保持现有语义。不新增外部 Context 修改接口。
- 复用现有 Live Context 的唯一权威顶层容器，使 Observation/Result 读取同一数据，而非每次 Patch 同步两份 dict；不在每次 result 查询、watch 交付、Operator 或 Hook 调用复制 Context。内部字段布局由 Coding Agent 选择最简单正确实现。
- Context 成为公开 Result 字段后，其变化纳入现有 Watch 语义：完成整个合法 Patch 的同步提交后，可通知观察者。非空 set（不比较值是否相等）或实际删除键为有效提交；None、空 Patch、仅删除不存在键、拒绝/失败的 Patch 不产生 Context 通知。不得调用任意业务对象的 __eq__、递归扫描或序列化来判断变化。其他公开变化仍按既有规则通知，允许合并，不承诺逐 Patch 交付，不引入历史队列、公开 revision、事件、外部回调、新 Task 或强制让步；没有 Watch 消费者不积累变化历史。保持原有通知、重入及驱动准入语义。

## 4. 生命周期、所有权与恢复

- 终态 completed、failed、cancelled（含未启动 Cancel、运行 Cancel、native cancellation、Core defect 导致的失败）均保留此前真实已提交 Context。不得因为终态清理顺序丢失 Context，亦不得阻止既有协作清理或改变原异常优先级；原先抛出的异常仍抛出，终态可按既有 result 接口查询。没有未提交工作正常发布。
- 保留最终 Context 与 Outputs 同等地位：Invocation 可持有最终 Result，Result 持有 Context 业务值，因此相比旧设计有意延长这些值的生命周期。终态无需复制整个 Context，可直接保留/移交现有容器；不得清空外部已发布映射。释放完整 RuntimeState、IR、挂起请求、调度、Task/Timer、无需求中间数据及其他非产物资源，Result/Observation 不得反向持有完整执行状态。不增加结果清理配置、终态 Unload 或专用 release API；外部管理引用寿命。
- Checkpoint 已包含当前 Context，维持原字段、版本、结构、校验与捕获/恢复规则；Load 从该 Context 恢复唯一 live 数据和新 Observation。无重复 Context 字段，不新增终态 Checkpoint 或历史 Context。Unload 继续释放 Invocation 对旧 RuntimeState/Observation/Context/Result 的持有，不缓存数据；外部保留的旧 Result/稳定快照可以独立存活，不因 Unload 被清空或被后续 Load 重绑定；新状态只影响新 live Observation。旧视图无外部引用时可释放。
- Runtime Event/User Event 继续独立：InvocationCreated/OutputBound/终态事件的数据与级别保持原契约，不自动附加完整最终 Context，不新增类型或字段；不开 Event Handler 仍可正常读取 Context。Host/应用自行选择是否保存、编码或传递下一次 Invocation，不属于 Core Session、Storage 或 Host 设计。

## 5. 实施范围与验证

仅修改必要的 Observation、InvocationResult、Context 状态持有、提交通知及生命周期/恢复接线和相关测试，不借机重构 Runtime/Scheduler/Executor、Checkpoint 格式、Event 或业务协议。不引入通用快照管理器、Context 历史、双份 live 状态、第三方依赖、新配置或新权限限制。保留旧行为测试，原来要求终态释放 Context 业务值的断言仅按本次明确变更调整，仍验证非产物资源释放及最终产物引用生命周期。

新增有意义的回归（可复用原测试）：
1. 无 Context、初始 Context、显式 None、Set/Delete、输出与 Context 独立、公开 Mapping 顶层只读且业务值身份不变；旧 InvocationResult 构造兼容。
2. Created、running 的 live Result，多个读取者观察同一已提交状态；中间节点 Patch 在没有出口、错误或状态变化时也能唤醒 Watch，None/空/无实际删除/拒绝 Patch 不产生 Context 专用通知；任意业务值不做相等比较；通知完整提交、允许合并，Event Off 可用。
3. Pause、自然 Suspension、Resume 的稳定返回值顶层快照独立于后续 Set/Delete；保留子对象引用；既有 live view 随驻存执行更新。
4. Completed、业务失败、Binding 失败、Condition 失败、Created/Paused/Suspended/Running Cancel、native cancellation、内核异常的终态 Context 与既有控制/异常语义；确认先前提交保留、无迟到/放弃工作提交。复用覆盖这些分支的现有生命周期测试，不要求无意义组合爆炸。
5. Checkpoint/Unload/Load：原生结构和版本不变；外部旧快照/视图不被清空或重绑定；恢复的 Context 与当前 Observation 一致；保留跨进程及 Event/Timing 回归。Unload 后没有外部引用时可释放；终态只保留公开产物而非完整执行状态（可用现有 weakref/生命周期测试覆盖），外部释放最后引用后 Context 业务值可回收。
6. 并行/Map/Loop 等现有合法提交与结果保持一致；无新增每 Node/Attempt/Result 查询 Context 复制、递归数据访问或未启用 Watch 的后台开销。

按 AGENTS.md 执行 Core 定向与全量、Workspace、适用隔离测试、lint、相关 Python format、diff check、现有三平台 Core CI。验证实际热路径开销与驻存/释放边界；使用代表性 Context Patch、Result 查询、稳定边界快照/终态及有无 Watch 的小规模对照，记录真实结果与限制，不强制全面重跑无关历史基准，不以性能优化破坏已确认语义。

## 6. 交付

实现报告 docs/reports/REPORT-INVOCATION-RESULT-CONTEXT.md：记录数据持有与共享方式、各边界语义、Watch 通知、终态/卸载资源释放、验证结果、性能及限制。遵守 Coding Agent 文档权限，不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews、AGENTS.md。

提交 core-dev，等待 Review 和负责人验收；不自行合 main，不修改/合并 Agent 或 Host。
