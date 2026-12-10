# Phase 4.4.0 实现报告 — Recovery Prototype & Benchmark

## 实验范围

实验分支 `core-recovery-prototype` 基于 `9dccabc64b96c0c6f229a3888cf801294c4e7819` 创建。原始 Off 使用验收提交 `1c573ae44df43a956c94ef61d0cc4348b7de6161`。三种记录模式共用真实 Invocation、Scheduler 和 Executor。测量时两个 Event 默认关闭，另对代表负载同时开启两种 Event 复测。

### 可恢复字段

| 类别 | 字段或等价逻辑数据 | 理由 |
| --- | --- | --- |
| 持久 | Invocation ID、Workflow 版本与结构指纹、入口、逻辑状态、提交序号 | 匹配兼容定义并保留身份和生命周期。 |
| 持久 | Context 顶层键、入口及准备好的固定输入、Stream/Aggregation 的 Context 快照、有消费者的输出、Map 已完成的 Unit 槽位 | 避免重新运行已提交的 Operator、InputMapping 或 Binding。值使用 canonical record。UNSET、None 和未写入的槽位可区分。 |
| 持久 | Occurrence 与 Loop Scope、仍有效的 Edge/Boundary resolution、失败作用域和待失败的依赖入口 | Scheduler 继续使用原先结算事实。`dag_failed_inputs`、`loop_failed_entries` 包含已从活跃 Resolution 消费的失败信息。 |
| 持久 | Ready、Runnable 及待结算次序、已领取 Unit、Attempt/Segment、Continuation 输出和响应、Suspension ID/Request、Retry 截止时间、执行预算 | 恢复时按实际逻辑顺序重新准入未提交的工作，保留已接受的数据。 |
| 持久 | 同步准备、聚合、Binding、路由中的待推进阶段、已评估的出边、累计退出 Outputs 与 Errors | 回调重入可以提交响应，恢复后从正确的同步阶段继续；终态只保留公开产品。 |
| 派生 | Consumer 引用计数、DAG/Loop 输入计数、活跃 Scope 计数、Scope 成员索引、Node 挂起索引、Retry heap | 根据保留的 Resolution、Occurrence、工作记录和阶段重建。 |
| 物理 | Task、Future、Coroutine、Timer、观察者等待队列、Event Loop、取消中的本地资源、Timing 采集状态 | 新 Driver 重新建立资源，原进程中的执行栈不进入记录。 |
| 历史 | Runtime Event、User Event、消费后的中间值、以前的完整 Checkpoint 和操作 | 历史由测试 Sink 或 SQLite adapter 保存。每类 Event 只保存提交点最近的序号。 |

### 实际提交点

| 逻辑事实 | 代码位置与边界 |
| --- | --- |
| 创建 | `Invocation.__init__` 捕获输入和 Context 后，首次 Event 交付前。 |
| Segment 成功 | `_run_slot` 接受有效输出、更新 Unit 和 Map 槽位后。最后一个 Unit 可留下独立待结算 Node。 |
| Segment 挂起 | `_suspend` 将 Unit、预算、request 和公开挂起一起登记，在外部回调前只提交一次。 |
| Segment 失败与 Retry | `_run_slot` 在局部放弃工作或安排 Retry 后分别提交。业务 Attempt 的 Retry 与进程内未提交 Segment 的重做可区分。 |
| 响应 | `Invocation._accept_responses` 完整接受批次、排入工作后且在 Event 回调前。拒绝的批次没有记录。 |
| Node 与 Scheduler | `_record_node_settlement` 记录聚合、Binding 和出边结算后的事实。Scheduler 错误另外记录终止意图。同步外部回调中的响应记录附带尚未完成的阶段及路由游标。 |
| 生命周期 | 显式 Cancel 记录请求。`Invocation._finish` 记录暂停、稳定挂起或终态。Native cancellation 在清理结束后记录终态。 |

### 三种记录及可靠性假设

- **Full Snapshot** 各 Commit 保留可独立读取的完整行集。不可变业务值可共享。编码和存储仍会为每条记录写入完整内容。
- **State Operation** 初始完整记录后，基于真实集合的修改和 Unit 结果写入捕获按键增删。运行时保留投影与已提交键集合，删除当前业务数据时放开值引用。Ready/Runnable 等有序队列仍按逻辑列表投影，Scope 小型汇总在 Scheduler 变更后重建。每个 Segment 都没有全量状态 diff。
- **Hybrid** 重用同一记录格式，按周期 10、100、1,000 生成完整记录。读取历史时从最近的完整记录开始，保留其后的连续增量。

实验用 canonical JSON 和 SHA-256 校验记录。Typed DTO 由外部提供的原 ValueContract 恢复，记录保留字段存在性信息。Workflow 调用方必须显式提供版本，结构指纹可拒绝明显不兼容的图；代码函数体、外部依赖行为和生产迁移策略仍需要外部版本控制。原 Invocation 恢复保持 ID，Fork 重新分配 Invocation ID 及未回答的 Suspension ID。终态 Fork 提供独立只读结果。历史运行点加载为停驻对象，开始运行仍由调用方触发。

在途工作以原 Attempt/Segment 与准入预算重做。Backoff 使用墙钟截止时间，加载后按新事件循环的单调时钟安排，包含经过的停机时间；墙钟校正可以改变等待长度。超时重做可以重新获得未可靠记录的 Segment 预算。Runtime 和 User Event 序号从存储过的值继续，Fork 从独立序号开始。已在外部交付但尚未进入可靠记录的 Event 可能重号或缺失。外部执行过的副作用也可能重做。

同步写入失败通过实验用 `RecoveryWriteError` 传播，普通 Event 异常隔离不会吸收它。已持久化记录与调用方确认通过实验存储区分。SQLite 每条同步事务的实验使用 WAL 和 `synchronous=FULL`，批量组单独测量 32 条阈值及停止时 flush。同步存储适配器只负责记录，不从自己的 append 回调重入 Invocation 控制。Event、Mapper 与业务 Hook 中的原有同步重入继续验证。

## 正确性与故障验证

回归覆盖逐提交跨模式重建、同步与异步 Chain、带在途工作的并行恢复、Map+Stream、稳定暂停、取消及异步流关闭、挂起和响应批次、可控跨时钟 Backoff、三种 FailurePolicy、嵌套和共享 Header Loop、DTO 字段存在性、释放中间值和同步 Hook 重入。

跨进程实验使用同一 Workflow 重新编译，SQLite writer 在 A 的 Node 结算后通过 `os._exit` 突然退出。当时 B 在执行、C 已挂起。新的进程读取已可靠记录的提交，接受 C 的响应，再执行剩余工作。截断字节和连续性破坏由对应实验及单元测试验证。

三种策略的逐条可靠写入组均恢复到 Commit 6。A 执行 1 次、B 执行 2 次、C 执行 1 次。四条一批组在同一退出点只能恢复到 Commit 4，A 与 B 各执行 2 次，C 仍只执行 1 次。样例跨进程恢复耗时为约 1.1–2.1 ms，含重新编译图之后的读取结果重建。三种策略均拒绝截断记录并产出相同结果。[跨进程原始结果](../../benchmarks/phase4.4-recovery-prototype/raw/crash.json)

## Benchmark 结果

已验收 Core 源码树为 `4c446db9833a13e4333b697521b3a62d69e2bda1`，主矩阵测量提交为 `099f070eadaa7a2987cb9ccc337dc5102556e727`，源码树为 `b57a383eaf207208b1ce9c19ca370cd84b707ded`。故障验证随后补齐稳定边界写入失败的清理分支，具体行为及最终校验见下文。

同机使用 Python 3.12.16、Pydantic 2.14.4 与 SQLite WAL。主矩阵每组预热一次，已完成组计时五次，按固定种子打乱模式排列后正反交替。主历史恢复每组在两次完整执行中另测四分位、中位和最新点，第一轮从这些点实际继续执行并计数。配置内的原始样本包含耗时分布、写入字节、Commit 计数和停止原因，表中只列中位数。测量先编码再储存时，独立记录 capture、encode、write，计时及百分位采样本身也有开销。

### 内存编码组

表中单位为 ms，`停@n` 表示预热达到实验预算前记录了 n 个 Commit，未把未完成执行的时间作为有效耗时。完整对照包含所有 21 项负载。[采集计数组](../../benchmarks/phase4.4-recovery-prototype/raw/capture-count.json) · [内存编码组](../../benchmarks/phase4.4-recovery-prototype/raw/memory.json)

| 工作负载 | 原始 Off | 原型 Off | Full | Delta | Hybrid 10 | Hybrid 100 | Hybrid 1,000 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 同步 Chain 2,000 | 69.62 | 73.06 | 250.53 | 247.14 | 247.62 | 249.43 | 249.23 |
| 异步 Chain 2,000 | 76.35 | 77.40 | 256.92 | 258.17 | 255.05 | 255.79 | 261.97 |
| Map 1K，并发 1 | 2.77 | 3.09 | 187.54 | 38.73 | 53.87 | 40.29 | 39.63 |
| Map 1K，并发 16 | 2.81 | 3.15 | 183.07 | 38.56 | 53.38 | 40.91 | 39.02 |
| Map 10K，并发 16 | 26.90 | 29.34 | 停@300 | 390.99 | 停@2979 | 548.05 | 417.77 |
| Map 100K，并发 16 | 268.45 | 293.49 | 停@30 | 4039.27 | 停@289 | 停@2899 | 停@27999 |
| Join 256 | 5.31 | 5.76 | 168.90 | 58.57 | 70.66 | 60.01 | 59.06 |
| 嵌套 Loop | 35.21 | 35.62 | 90.02 | 87.20 | 89.40 | 87.71 | 89.02 |
| 共享 Header Loop | 5.48 | 5.63 | 10.88 | 10.69 | 10.83 | 10.65 | 10.80 |
| Stream 100K Chunk | 122.33 | 125.03 | 125.95 | 126.72 | 127.44 | 127.16 | 126.06 |
| Map + Stream 100K Chunk | 121.60 | 125.48 | 128.03 | 126.67 | 127.29 | 127.08 | 127.54 |
| 16 MiB 未消费输出 | 1.87 | 2.04 | 停@14 | 94.32 | 324.75 | 95.17 | 96.03 |
| 64 MiB 未消费输出 | 25.81 | 4.29 | 停@5 | 440.03 | 停@9 | 437.50 | 443.83 |
| Suspension 10K | 111.65 | 116.91 | 停@300 | 856.69 | 停@2979 | 2056.93 | 978.87 |
| 长期 Context | 10.48 | 10.94 | 369.40 | 36.08 | 70.26 | 39.35 | 35.86 |
| Retry/Timeout | 13.46 | 13.42 | 14.54 | 15.05 | 15.26 | 14.99 | 15.06 |

- 100K Chunk Stream 只产生 4 个 Commit，三种模式没有逐 Chunk 记录。Map+Stream 按 16 个 Unit 的 Segment 提交。同步 Chain 的低热状态让 Full 和 Delta 成本接近，记录个数都是 4,002。
- Map 100K、并发 16 的 Delta 完成 100,003 个 Commit，编码约 55.0 MiB。纯采集约 3.24 s，内存编码约 4.04 s，说明在单位 Operator 很轻时，构造投影、键和排序的固定成本已显著。该负载在 25,000、50,001 和 100,003 点的首轮恢复分别约 1.28 s、1.72 s 和 1.77 s，继续运行剩余 Segment 分别为 75,001、50,000 和 0。
- Map 1K、并发 16 的 Full、Delta、Hybrid 100 分别编码约 31.7、0.53、0.84 MiB。首轮最新点恢复分别约 0.84、8.52、1.67 ms，分别读取 0、1,002、3 个增量。长期 Context 的三组对应编码为 128.5、0.51、1.76 MiB。Hybrid 的周期完整记录降低回放，但会按周期重新编码仍存活的大值。
- Suspension 10K 的 Delta、Hybrid 100 和 Hybrid 1,000 均完成 20,019 个 Commit，分别编码约 11.8、161.3、26.8 MiB。最新点首轮恢复约 334、14、15 ms。64 MiB 文本负载只有 56 个 Commit，两个较长周期均无需另做周期快照。Delta 仍写了约 128 MiB，反映值从 Segment 结果转交给有消费者的输出时被冗余编码。这是当前原型成本，可作为独立优化点验证。

### SQLite 逐条确认与物理批量

下表使用相同的编码、数据库及同步级别。斜线前后分别为单 Commit 提交和 32 条物理事务的执行时间中位数，单位为 ms。32 条组同时包含结尾 flush，其尚未确认的最大窗口为 31 条。原始文件记录每次执行的确认序号、含 WAL/SHM 的在途磁盘占用、捕获与写入时间、历史点读取及重建时间。[逐条 SQLite](../../benchmarks/phase4.4-recovery-prototype/raw/sqlite-full.json) · [32 条批量](../../benchmarks/phase4.4-recovery-prototype/raw/sqlite-batch32.json)

| 负载 | Full | Delta | Hybrid 10 | Hybrid 100 | Hybrid 1,000 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 同步 Chain 2,000 | 304.37 / 257.78 | 304.95 / 257.34 | 303.38 / 261.60 | 303.11 / 258.80 | 307.06 / 258.10 |
| Map 1K，并发 16 | 229.42 / 215.53 | 51.96 / 40.28 | 70.04 / 59.75 | 53.15 / 42.68 | 51.49 / 41.34 |
| 16 MiB 未消费输出 | 停@14 / 停@14 | 138.13 / 137.28 | 452.79 / 504.31 | 134.45 / 137.01 | 134.51 / 136.32 |
| Suspension 1K | 1315.50 / 1374.15 | 112.30 / 93.31 | 234.42 / 235.76 | 124.46 / 113.97 | 114.58 / 94.31 |
| 长期 Context | 506.65 / 512.89 | 45.31 / 37.68 | 91.29 / 85.57 | 50.56 / 42.44 | 44.21 / 38.45 |

Map 1K 并发 16 的逐条确认 Delta 达到约 19.2K Unit/s。其首轮逐 Commit 中位 capture、encode、write 分别为 7.77、6.09、8.45 µs。Full 的对应成本为 11.01、138.74、25.14 µs。该轮 Full/Delta 实际编码约 31.7/0.53 MiB，含 WAL/SHM 磁盘约 35.5/4.39 MiB。批量写入能减少同步次数，仍需为每个 Commit 生成记录和编码，因此无法抵消大状态的重复编码。个别批量配置的中位数略高，两组的原始样本保留了这些波动。

最终源码把补充矩阵的事务上限提高到 11,000，以验证 Map 10K 的逐条写入。并发 16 时，Delta、Hybrid 100 和 Hybrid 1,000 同样确认了 10,003 个 Commit，分别用时 508.24、726.62、534.48 ms，编码 5.39、38.09、8.66 MiB，最新点恢复中位数为 111.70、14.20、13.85 ms。并发 1 时三者也全部完成。Full 和 Hybrid 10 在两种并发度下都触及投影行预算，已确认前缀分别为 300 和 2,979 条。[最终源码 10K Map 持久化](../../benchmarks/phase4.4-recovery-prototype/raw/final-sqlite-map-10000.json)

### Python 分配与 Event 组合

分配组独立于计时组，区分只计数、保留编码历史、释放历史后再 GC。Map 1K 并发 16 的只计数峰值约 0.40 MiB。保留编码历史时，Full、Delta 和 Hybrid 100 的峰值约为 32.2、0.94、1.25 MiB。释放历史后的驻存分别为约 33、1.2、1.6 KiB。16 MiB 未消费输出的 Delta 峰值约 68.0 MiB，含原值、编码过程和保留字节。只计数 Sink 的业务快照释放另有弱引用回归验证。分配度量为 Python tracemalloc，不含 RSS 和 SQLite 原生分配。[内存保留分配](../../benchmarks/phase4.4-recovery-prototype/raw/memory-allocation.json) · [只计数分配](../../benchmarks/phase4.4-recovery-prototype/raw/count-allocation.json)

两类 Event 同时开启时，同步 Chain 的 Off/Delta 为 133.94/328.59 ms，Map 1K 并发 16 为 8.49/47.46 ms，Stream 为 125.91/126.44 ms。组合组也验证相同 Workflow 输出，Event 数和 Recovery Commit 数各自记录。[两类 Event 组合](../../benchmarks/phase4.4-recovery-prototype/raw/events-both.json)

### 最终源码 Off 与故障复核

最终 Core 源码树为 `df407a60df3e59a3cb95a2068167af4b20cf4780`。两轮纯 Core Off 共十个样本用于基线，每项负载用基线和最终原型 Off 的中位数比较。21 项相对变化的中位数为 **+1.49%**。同步 Chain、异步 Chain、Map 100K 并发 16 及 Stream 的变化分别为 +3.49%、+6.23%、+1.98% 和 −0.53%。1 MiB 与 16 MiB 的短负载各增加约 0.13 和 0.23 ms。主矩阵的 Off 与各策略交替运行，大载荷的结果受堆分配状态影响较明显。Off 单独复测下 64 MiB 用例为 25.84 → 27.84 ms。[基线首轮](../../benchmarks/phase4.4-recovery-prototype/raw/core-off.json) · [基线复测](../../benchmarks/phase4.4-recovery-prototype/raw/core-off-after.json) · [最终原型 Off](../../benchmarks/phase4.4-recovery-prototype/raw/final-off.json)

最终版本补齐暂停或稳定挂起的写入失败清理。复现中，旧实现可能留下已失败 Invocation 的公开挂起，或让直接暂停调用在写入异常后保留 paused。现在该路径清理运行态、同步失效挂起并传播写入错误，外部仍可从最后可靠记录继续。最终版本复跑了两种耐久性的进程退出用例，可靠前缀、任务重做和截断拒绝结果与主测量一致。四项代表负载补测五次历史还原。例如 Map 1K 并发 16 的 Full、Delta、Hybrid 100 最新点中位数为 0.85、8.50、1.42 ms。[最终故障复核](../../benchmarks/phase4.4-recovery-prototype/raw/final-crash.json) · [最终历史复测](../../benchmarks/phase4.4-recovery-prototype/raw/final-recheck.json)

### 实测限制与取舍

主矩阵每次运行的预算为 300 万投影行、192 MiB 编码数据与 9 秒，逐条 SQLite 主矩阵另外设 4,200 次事务上限。达到预算的模式归档已处理前缀，后续规模未外推。历史点继续执行只在各组第一轮测量，主矩阵重复读取和还原历史点两次。内存分配只测代表性用例。未测试 100K Map 下放开上限后的 SQLite 耐久写入、进程 RSS、整机断电、跨机器时钟偏移、真实生产依赖或第三方持久化。

候选源码在共享 Runtime 中增加可选 Commit、同步阶段游标及少量 Off 路径分支。增量投影和重建器占原型新增源码的大部分。三种模式共用记录接收与重建，独立差异集中在选择完整记录还是有序增删。Full 结构最直接，并能快速定位任意历史点，长期驻存状态会放大编码和磁盘成本。Delta 在本次 Map 100K 的预算内完成了执行，恢复长历史承担逐条阅读成本。Hybrid 在 1K Map 和 10K Suspension 降低历史恢复时间，其适用周期与热状态和恢复目标有关。

建议评审优先考虑移植已经验证的提交边界、同步阶段游标和恢复用例。要覆盖高频提交的大热状态，可将增量作为首个实现候选，并用策略性完整记录限制历史重建链。低热状态或需要单条独立重建的部署仍有保留 Full 的理由。优先重新验证原型 Off 成本，以及业务值转移时的重复编码。SQLite adapter、固定周期、实验线格式、时钟与故障策略应继续作为实验输入，交由后续评审决定正式契约及迁移范围。

## 最终检查与复现

- Core、隔离环境和工作区各通过 710 项测试，包含 34 项 Recovery 用例。三轮均将 `RuntimeWarning` 提升为错误。Ruff lint、改动文件格式检查、sdist 和 wheel 构建通过。
- 全仓格式检查报告四处实验外文档的旧代码示例，分别位于 `DESIGN.md`、`PHASE4.2.md`、`PHASE4.3.1.md` 和 `PHASE3.1-SEMANTICS-REVIEW.md`。
- Runner 编译 Workflow 后开始每组预热和重复计时，执行计时包含 Invocation 构造及结果校验。存储适配器打开与 Schema 创建、Python 进程启动及 Workflow 编译未计入该耗时。读取、重建、带重建的恢复和继续执行单独统计。各原始文件保留命令、参数、种子、样本及源码标识。

在仓库根目录运行以下命令验证最终源码的用例、完整内存矩阵及真实进程退出实验。输出路径使用临时目录。

```bash
uv sync --all-packages
uv run pytest -q packages/autoagent-core/tests/test_recovery_prototype.py -W error::RuntimeWarning
runner=packages/autoagent-core/benchmarks/phase4.4-recovery-prototype
src_tree=$(git rev-parse HEAD:packages/autoagent-core/src)
uv run --no-sync python "$runner/run_recovery.py" --backend memory --max-seconds 9 \
  --restore-samples 2 --source-tree "$src_tree" --output /tmp/recovery-memory.json
uv run --no-sync python "$runner/crash_recovery.py" --source-tree "$src_tree" \
  --output /tmp/recovery-crash.json
```

复现报告的原始对照组时，将验收版和主测量版的源码解包到独立临时目录。共用当前分支的 runner、Workflow 与环境。

```bash
runner=packages/autoagent-core/benchmarks/phase4.4-recovery-prototype
core_base=$(mktemp -d)
recovery_measure=$(mktemp -d)
git archive 1c573ae packages/autoagent-core/src | tar -x -C "$core_base"
git archive 099f070 packages/autoagent-core/src | tar -x -C "$recovery_measure"
PYTHONPATH="$core_base/packages/autoagent-core/src" uv run --no-sync python \
  "$runner/run_recovery.py" --base \
  --source-tree "$(git rev-parse 1c573ae:packages/autoagent-core/src)" \
  --output /tmp/recovery-core-off.json
PYTHONPATH="$recovery_measure/packages/autoagent-core/src" uv run --no-sync python \
  "$runner/run_recovery.py" --backend sqlite --modes full,delta,h10,h100,h1000 \
  --max-transactions 4200 --max-seconds 9 --restore-samples 2 \
  --source-tree "$(git rev-parse 099f070:packages/autoagent-core/src)" \
  --output /tmp/recovery-sqlite.json
```
