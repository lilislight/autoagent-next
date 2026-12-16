# Invocation Result Context 实现报告

分支 `core-dev`，基线 `2d9ec62`，实现与测试提交 `b53e5c0`。依据[专项需求](../requirements/INVOCATION-RESULT-CONTEXT.md)、DESIGN §11、§12 与 DEC-041 方案 A。待 Review 和负责人验收。

## 公开结果与所有权

`InvocationResult.context: Mapping[str, Any]` 为只读属性，沿用 `InvocationResult(invocation_id, state)` 构造签名。无数据时返回空映射，支持显式 None。出口值仍按出口 Node ID 在 outputs 中单独提供。

RuntimeState 保留唯一可写的 Context 字典。Observation 与 Hook 共享该字典已有的 MappingProxyType，Result 通过 InvocationState 直接读取同一视图。Observation 不反向引用 RuntimeState。所有视图都禁止顶层直接写入。业务值遵循原生对象所有权和语义只读约定，不深拷贝、不冻结、不比较业务值，主动传入的动态对象仍有其自身行为。

| 场景 | Context 生命周期 |
| --- | --- |
| created、驻存中的 result 与 watch | 展示初始及后续已提交内容。同一驻存期内，先前取得的 live Result 也可看到最新提交 |
| run、pause、resume 返回 paused 或 suspended | Observation.boundary 浅复制顶层字典并包装为只读映射。后续 Set/Delete 不会改变旧边界的键值绑定，子值共享 |
| completed、failed、cancelled | 沿用原 Observation 和只读视图。控制返回、终态查询和 Watch 一致，保留最后已提交状态 |
| Unload 和 Load | 卸载解除 Invocation 对原运行状态和观察的持有，外部旧视图与快照仍可读。恢复沿用 Checkpoint 中已有的 context，经 RuntimeState 构造新视图，后续提交仅更新新驻存状态 |

`_cleanup()` 仍丢弃执行数据并协作清理任务，移除原先重置 Context 引用的 `clear_context()` 和专用空映射。原 `_finish()` 在终态将 Observation 交给最终 Result，并释放状态、IR、驱动和 Watch 通知引用。取消和内核异常继续走原有异常处理路径。保留完整 Context 会延长其中业务对象的寿命，外部应按实际需要持有 Result 或视图。仅持有快照也可能延长其中旧值的寿命。

## 提交和 Watch

Patch 沿用原校验和同步提交过程。所有删除和写入完成后，若 set 非空或有实际删除，调用已有 Observation.publish。重复写入同一对象也通知。None、空 Patch、仅删除缺失键、验证失败或 Binding 抛错均不产生 Context 通知。错误和状态等其他公开变化仍可唤醒 Watch。没有观察者时沿用空分支，无额外任务或历史。通知可合并。

Condition 失败保留此前成功的 Binding，被取消分支的迟到结果不提交。未调整调度、执行、控制准入、异常分类、Event 或 Checkpoint 格式。原有 Checkpoint 捕获和恢复各自的结构复制、Full 级别 InvocationCreated 的顶层隔离保持不变。

## 本地验证

Linux x86_64、Python 3.12.16，使用 uv 从仓库根目录运行。

| 检查 | 结果 |
| --- | --- |
| Context、Invocation、Checkpoint、Retention、Interaction、Loops、Workflow 定向回归 | 277 通过，RuntimeWarning 视为错误 |
| Core 全量（与 CI 相同的 pytest 参数）及 Workspace 全量 | 各 864 通过 |
| 隔离 Core，仅附加 pytest 和 pytest-asyncio | 859 通过，5 项因缺少可选 pydantic 跳过，完整环境均已通过 |
| Ruff lint、Python format、git diff --check | 通过，Python 格式检查覆盖 95 个文件 |
| 全仓 Ruff format | 9 份既有只读 Markdown 的代码块仍有格式差异，位于 DESIGN、requirements 和 reviews，未修改 |
| uv build --package autoagent-core | sdist 和 wheel 均成功 |

回归覆盖中间节点单独唤醒 Watch、同值重复 Set、实际删除、无效操作、原子拒绝、并行与 Map、Loop、暂停和挂起、各类取消、业务失败、内核异常、同对象与新对象恢复、跨进程 Checkpoint 及 Event/Timing。额外用本地探针隔离调用 Binding 提交路径，确认同键 Set/Delete 冲突和 Binding 抛错均不改变 Context 或 Watch 内部通知计数，排除了后续错误通知的干扰。

弱引用检查确认终态不再持有 RuntimeState，Invocation 已解除 IR 引用，被删除的旧值可回收。最终业务值在 Invocation 或外部 Result 持有期间存活，最后引用释放后可回收。卸载后仅由外部 Checkpoint 持有的值也可随其释放。

## 编译后执行与观察成本

本机小规模对照使用相同预编译图与输入，按 perf_counter_ns 计时。每项 6 轮，去掉首轮后取单次平均耗时的中位数，单位为微秒。执行用例每轮 300 次，包含创建和运行，初始 Context 64 键，节点执行整数恒等操作。Patch 组每节点写同一个键，Watch 组订阅初始值并在运行结束后取最终值，允许中间提交合并。

| 用例 | 基线 | 本次 |
| --- | ---: | ---: |
| 单节点，无 Patch | 53.62 | 55.55 |
| 20 节点串行，无 Patch | 677.06 | 670.15 |
| 20 节点逐次 Patch，无 Watch | 768.80 | 764.94 |
| 20 节点逐次 Patch，有 Watch | 770.35 | 776.01 |
| result 查询，0 / 4096 键 | 0.487 / 0.490 | 0.481 / 0.497 |
| Observation.boundary，0 / 4096 键 | 0.508 / 0.519 | 0.614 / 12.125 |
| 单节点运行到终态，0 / 4096 键 | 41.66 / 52.09 | 41.64 / 44.08 |

查询和边界每轮各 3000 次，直接测量稳定边界的结构复制，未包含挂起与恢复调度。终态组每轮 100 个预先构造的 Invocation，排除初始 Context 采集。另用 timeit 直接测量 `inv.result.context`，每轮 10 万次，5 轮中位数在 0 和 4096 键时分别约 0.498 和 0.501 微秒。

本次抽查未见普通执行路径明显变慢。稳定边界顶层复制随键数增长，实时读取和终态移交无需遍历 Context。绝对时间受本机调度、内存分配和对象释放影响，小幅差异不代表稳定的加速或退化。未测高并发 Watch 逐次消费、峰值内存或完整历史基准。

## 三平台 CI

实现提交 `b53e5c0` 的 [Core Cross-Platform Tests #49839537362](https://github.com/lilislight/autoagent-next/actions/runs/49839537362) 已通过。Python 3.12 下 [Ubuntu](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569095033)、[macOS Intel](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569095073)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/49839537362/job/153569094251) 各 864 项通过，Windows 另有既定计时回归 5 轮，每轮 25 项通过。
