# Phase 4.3.1 实现报告 — EventSink 与 UserEvents

## API 迁移

Invocation 通过 `event_sink` 接收一个 `EventSink`。两种 Event 分别使用 `append_runtime_event` 和 `append_user_event` 同步交付，在 Invocation 构造时读取各自的启用开关。Runtime Event 启用时才读取 `runtime_level`。两类 Recorder 各自生成序号，多个 Invocation 也可以共享同一个 Sink。

`LoggingEventSink` 默认开启两类 Event，Runtime Level 为 Basic，日志级别为 INFO。应用可以独立调整两类开关，并传入标准库 Logger。被 Logger 级别过滤的消息会跳过格式化。结构化 Handler 可通过 `LogRecord.runtime_event` 或 `LogRecord.user_event` 获取原始 Event。可运行的示例见 [logging_events.py](../../examples/logging_events.py)。

Node 的 `user_events` 使用冻结的 `UserEvents`，例如 `UserEvents(chunk=chunk_mapper, node_output=output_mapper)`。编译期校验配置类型以及所有已配置 Mapper 的同步性和调用签名。空配置按未配置处理。旧双 Sink、`user_event_sink` 参数和字典配置已替换，现有测试和可运行示例已迁移。Benchmark runner 保留读取历史源码所需的适配。

## R1–R3

| 项目 | 基线复现 | 改动与验证 |
| --- | --- | --- |
| R1 | 活跃 Driver 等待同级任务时，响应批次已提交，`SuspensionResponded` 的 Sink 抛出 `CancelledError`。控制异常传播到了调用方，Continuation 要等其他任务完成才获准执行。 | 将运行中 Driver 的唤醒移入原子响应提交，在事件回调前完成。回归覆盖 `respond`、`resume`、两类 Sink 单独及同时启用、并行挂起、同步重入和批次校验拒绝。Paused 与 Suspended 下的 `respond` 仍只接受响应。 |
| R2 | UserEventSpec 的 payload 通过 MappingProxy 调用用户提供的 `items()`，普通异常逸出，Invocation 失败。 | 在读取外部代理映射的范围内将普通容器异常转为契约错误，丢弃当前消息并尽力记录。Kind 和受支持值类型的判定避开自定义类型钩子。正常的不可变快照仍可复用。测试验证嵌套代理、畸形对象、后续消息、控制异常和真正的 Core 缺陷。 |
| R3 | 同步 Iterator 抛出同时继承 `StopIteration` 与 `StopAsyncIteration` 的结束信号。无 chunk mapper 时正常完成，绑定 mapper 时误报 Operator 错误，两边均有两次 `iter()` 与一次关闭。 | 映射路径按实际同步或异步协议捕获结束信号。对照 Off、未绑定 chunk mapper 和已绑定三种配置，验证迭代次数、契约与 Reducer 错误、Retry、Timeout、关闭异常优先级及原生取消。未绑定 mapper 的路径保持原有循环。 |

## 验证

- Core 全量、隔离及工作区测试均通过，各 611 项。三套测试均将 `RuntimeWarning` 提升为错误。
- 新增 39 项测试，覆盖独立启用、共享 Sink、Logger 过滤与结构化记录、配置校验和上述审查回归。Phase 4.3 的六阶段、Map/Stream、重入与数据释放断言继续通过。
- Ruff lint、改动文件格式检查、sdist 和 wheel 构建通过。运行了日志示例和三个仍可执行的 Phase 4.2 Benchmark 入口的缩小规模验证。
- 全仓格式检查报告拉取时已有的四份 Markdown 代码示例，位于 `DESIGN.md`、`requirements/PHASE4.2.md`、`requirements/PHASE4.3.1.md` 及 `reviews/PHASE3.1-SEMANTICS-REVIEW.md`。

## Benchmark

复用 [Phase 4.3 workload](../../benchmarks/phase4.3-user-event/run_user_events.py)，对比 `d0d0098` 与本轮候选的四种配置。Runtime Event 使用 Standard，Sink 只计数。每组预热一次并计时七次，另运行一次记录 Python 内存峰值和结束并 GC 后驻存。编译在计时区间之外，计时包含创建 Sink、Invocation、执行和结果校验。

环境为 Python 3.12.16、Pydantic 2.14.4、Linux x86-64。基线在候选测量前后各执行一次，表中基线使用合并后的 14 次采样中位数，单位为 ms。

- 基线 Core 源码树 `27950cff073b7d177bd6febf4cb582ed40d0ed0b`。[首轮原始数据](../../benchmarks/phase4.3-user-event/review-fixes/baseline-d0d0098.json) · [复测原始数据](../../benchmarks/phase4.3-user-event/review-fixes/baseline-d0d0098-after-candidate.json)
- 候选 Core 源码树 `24eaab19bddb8e0c6d0978ae155217cdc8a2cca2`。[候选原始数据](../../benchmarks/phase4.3-user-event/review-fixes/candidate.json)

| 工作负载 | Off 基线 → 候选 | 仅 Runtime 基线 → 候选 | 仅 User 基线 → 候选 | 两者基线 → 候选 | 两者开启时事件数 Runtime / User |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2,000 Node 同步链 | 69.70 → 70.15 | 117.57 → 118.34 | 86.82 → 86.91 | 133.72 → 134.32 | 10,002 / 2,000 |
| 2,000 Node 异步链 | 73.56 → 73.81 | 122.77 → 121.91 | 91.36 → 91.25 | 140.28 → 139.14 | 10,002 / 2,000 |
| 50,000 Unit Map，并发上限 16 | 134.44 → 134.37 | 401.94 → 397.51 | 411.40 → 409.29 | 693.57 → 694.35 | 100,005 / 50,001 |
| 100,000 Chunk，仅映射 Node 输出 | 116.24 → 116.68 | 121.81 → 125.94 | 116.15 → 116.71 | 122.04 → 125.95 | 7 / 1 |
| 100,000 Chunk，逐 Chunk 映射 | 116.08 → 116.61 | 122.52 → 125.63 | 615.18 → 634.19 | 630.81 → 637.80 | 7 / 100,002 |
| 16 MiB 中间文本输出 | 0.933 → 0.870 | 0.941 → 0.985 | 0.925 → 0.889 | 0.949 → 0.944 | 12 / 2 |

所有配置按事件类型和阶段统计的数量均与基线一致。同步链、异步链、Map 和两项 Stream 的 Off 中位数变化为 −0.05% 至 +0.66%。测得 Stream 的部分启用配置上浮约 2.5%–3.4%，逐 Chunk 映射的两者开启配置上浮 1.1%。16 MiB 文本用例的计时差均在 0.07 ms 内。

表中每项工作的 Off Python 分配峰值均与基线相同。两类 Sink 同时开启时，50,000 Unit Map 的峰值为 1,265,989 B，较首轮基线少 232 B。100,000 Chunk 逐条映射的峰值为 30,229 B，较首轮基线少 176 B。所有候选组结束并 GC 后的驻存在 432–640 B。

上述结果来自单机顺序测量，反映本次采样。内存统计覆盖 Python 分配。本轮未测量进程 RSS、实际日志写入、外部编码及保留历史的 Sink。

## 最后一轮审查修复 R4–R5

本轮以 `38e764af7ddc1541b87e38ee8adf977b58cc670c` 为复现基线。

- **R4**。用异步方法实现 `append_runtime_event` 时，基线允许构造 Invocation，运行 7 次 Runtime Event 交付并产生 7 条未等待协程警告。现在在首次交付前验证两个 Enable 都是布尔值，按启用类别检查 Runtime Level、交付方法及可检查的调用签名。支持结构化实现，关闭的类别跳过专属配置。Runtime Event 交付复用同步 Hook 边界，拒绝动态返回的 awaitable、generator 和 async generator，并关闭实际返回的 Coroutine 或同步 Generator。普通交付错误继续隔离，BaseException 和控制信号沿原路径传播。
- **R5**。基线在两个 Node 已挂起时，可以从 `NodeFailed`、`error` Mapper、User Event Sink、`EdgeFailed`、`SchedulerFailed` 以及 Loop 路由失败后的 `RoutingResolved` 同步接受整批回复，随后清理这些回复。现在 fail-fast 的最终 Node/Edge 失败先提交错误并失效挂起，再交付事件。终止性 Scheduler 失败按相同原则结算，异常展开产生的 `RoutingResolved` 发出前也已失效挂起。失效同时清除全局索引、公开 Observation 和相关 NodeExecution 的挂起索引。两种继续执行策略仍可响应存活挂起，Call 和 Retry 的中间结果与 Node 最终结算保持各自的触发点。

新增 65 项回归用例，覆盖两类 Sink 独立启用与同时启用、无效方法、首次交付顺序、同步重入、批量接受或拒绝、三个挂起索引及取消清理。Core 全量、隔离和工作区测试各通过 676 项，均将 `RuntimeWarning` 提升为错误。Ruff lint、变更文件格式检查及 Core sdist/wheel 构建通过。

本轮未重跑全仓格式检查或 Benchmark 矩阵。上文 Benchmark 对应前一轮源码，保留其原始数据和结论。
