# Phase 4.4.0 — Recovery Prototype & Benchmark

## 1. 目标与分支纪律

以已验收源码 `1c573ae44df43a956c94ef61d0cc4348b7de6161` 为 Off 对照，从包含本文的最新 `core` 创建独立实验分支 `core-recovery-prototype`（若同名已存在，先检查，不覆盖他人工作；必要时使用唯一后缀并报告）。记录实际起点 SHA，全部原型、测试、测量和报告仅提交并 push 实验分支。不要直接在 core 开发、push core、自动 merge 或改写历史。最终由 Plan/Review Agent 审查、负责人选择方案及批准合并；可能直接合并、选择性移植或舍弃原型。遵守根 AGENTS.md；DESIGN、DECISIONS、ROADMAP、requirements、reviews 对 Coding Agent 只读。

目的不是交付生产 Recovery，而是以真实 Core 执行证明统一恢复边界可行，并比较三种记录方式的正确性、性能和实现复杂度，为 Phase 4.4 选型提供可复现实证。不得预设胜者。无需设计 Host、Session、Worker、数据库服务、通用 Operation Engine 或生产存储 API；允许测试专用 SQLite adapter。保留现有直接执行模型，尽量共用同一套提交与恢复语义，不开发三套业务 Runtime；必要的独立实现差异需解释。不要只做 dict 模拟、微基准或文档，必须运行可执行原型。

## 2. 已确认语义

### 2.1 最小可恢复状态

Checkpoint 表达一个 Commit Point 上整个 Invocation 的最小可恢复逻辑状态，而不是完整 RuntimeState 内存镜像或 Event 历史。保留继续执行及公开 Result 契约所必需的数据；能无损重建的索引/计数不保存，重建不得重新调用已提交的用户代码。

重点调查 runtime/state.py、runtime/runtime.py、runtime/result.py、scheduler/models.py、executor/unit.py、ValueContract 及现有调度实现。列出字段或等价逻辑数据的分类（持久、派生、物理、历史）及理由；验证 Context、固定 mapped input、必要 Context snapshot、未消费输出、部分 Map 结果、Unit 身份/Attempt/Segment、Continuation 参数、待消费 Response、Suspension ID/Request、Retry/Timeout、Join/Loop/Scope、真实调度顺序、失败策略和已累计 Outputs/Errors。区别 UNSET、合法 None、缺失/已释放值；恢复 Typed DTO 用原 ValueContract 与 canonical record，不保存任意 Python class、对象身份、Coroutine、Task、Future、Timer、Watch waiter、外部服务对象。外部提供兼容 Workflow/IR 和依赖。保存必要的准备/在途/待结算信息，不预分配全部 Unit 或保留不必要历史。允许共享安全不可变快照。记录交付后的所有权、释放和历史保留由外部消费方负责。

### 2.2 Commit Point

Recovery、Checkpoint、Fork 使用同一组合法逻辑提交点；任何已可靠记录的 Commit Point 都应能构建完整 Checkpoint、恢复原 Invocation、派生独立 Invocation。最小业务执行粒度为 Operator Segment（Entry 或一次 Continuation，Map 每个 Unit 同样适用，Stream 整段而非 Chunk）。统一有序的 Invocation-local commit identity；不依赖两类 Event sequence。

| 逻辑事实 | 提交边界 |
| --- | --- |
| Invocation 创建 | 初始完整状态 |
| Segment 有效成功、挂起、失败及 Retry 结算 | 每次独立逻辑提交，最终失败与中间 Retry 区分；挂起登记与对应 Segment 结果同一事实，不重复制造空提交 |
| Response Batch 原子接受 | 全批一个提交，不拆分，拒绝批次不提交 |
| Node/Scheduler 实际结算 | 可与相邻 Segment 提交合并（仅当实际原子）；否则独立必要提交，或在前一个提交保存待结算进度 |
| Pause/Suspend 等稳定边界、取消和终态 | 记录必要的生命周期变化及最终产品 |
| 普通 Ready、InputMapping/Prepare、Started、Aggregation、OutputBinding、Condition、逐 Chunk | 不强制单独提交；相关变化纳入下一合法提交，不丢失已提交事实 |

提交范围包括自上个提交以来整个 Invocation 已发生且需要保留的逻辑变化，不限触发该提交的 Node。必须在完整一致的逻辑状态上导出，不能记录半个 Response Batch、未结算的半个事务或虚构已提交事实。同步 Hook 可以与邻接结算合并；已提交的 Binding/Condition 不重跑；未进入可靠提交的 Prepare/Hook 可能重做。最后一个 Unit 的完成与 Node 最终结算可能跨 asyncio 调度边界，空 Map 无真实 Segment；不得为了合并提交而强行改变当前结算顺序。给出实际提交点清单与代码映射，记录任何发现的歧义；如需改变已批准语义，报告而不是自行修改。

### 2.3 并行、恢复与外部副作用

A 完成而 B 正在执行、C 挂起时，A 的 Commit 不等待 B，不全局 Pause；保存 A 已结算事实、B 可重新准入的在途描述、C 挂起及其余 Invocation 必需状态。需要时使 Task 局部持有的 Unit/续体描述在逻辑层可恢复，保留未消费的正确输入与上下文，不保存物理执行栈。恢复时将未提交在途 Segment 变成待执行工作，已提交 Segment 不重跑。保留现有并发、调度、控制、FailurePolicy、异常及数据所有权语义，不增加全局锁、串行化 Operator、强制 eager/lazy 执行策略或限制合法 Workflow。逻辑提交有序；记录捕获、外部回调重入及真实 Observation 发布不能暴露不可恢复的半状态。不得改变 Event 的触发语义来为原型制造方便的提交点。

逻辑提交、记录生成、持久化确认分别处理。可以物理批量写入多个有序 Commit，但每个独立逻辑边界仍须可重建；未可靠写入的记录不承诺宕机恢复，不能跳过缺失或损坏的 Delta。恢复只能保留可靠记录覆盖的事实；外部已发生但未可靠提交的副作用可能重复，Core 不承诺 exactly-once。实验必须明确同一持久化保证、写入失败及故障模型。

### 2.4 实验假设（不是生产契约）

为保证三方案可比，先采用共同的、可测试的实验策略，并在报告标明：
- 在途未提交 Segment 以原 Attempt/Segment 重新执行，不把 crash 人为计为一次业务 Retry；使用该 Segment 准入时的剩余预算。已完成 Segment 的预算结算不可丢失；明确这意味着重做期间可能重新获得未可靠记录的执行预算。
- Retry Backoff 包括停机经过时间，定义可跨进程记录的时间表示及可控时钟测试；原始 monotonic 值不能跨时钟域直接使用，报告墙钟变化/误差的限制。生产 Timeout/Backoff 策略待确认。
- 恢复 running 历史点先得到可继续 drive 的停驻对象，不自动启动后台执行；保留 created、稳定暂停/挂起、终态等实际逻辑事实，不能伪造悬挂或把终态强制改为可运行。恢复原 Invocation 保持 identity；Fork 生成新 identity 与独立可变状态，原实例保持不变。明确挂起 ID 的归属/路由隔离、Fork 终态只读语义以及兼容性检查的实验处理。生产公开 API 未定。
- Event 序号按已可靠记录的进度处理，Fork 使用独立序号；恢复不得重发已提交历史 Event，报告 Event 已交付而未可靠记录时可能重号/缺失的风险，不承诺独立外部日志全局 exactly-once 或无缺口。Event 不作为恢复数据来源。
- 外部持久化失败不得被普通 EventSink 隔离机制掩盖；同步可靠写入实验遇失败应明确停止/报告并只承诺最后可靠提交，不能伪报成功；若研究缓冲/异步写入，作为单独耐久性组，说明最后已确认点和丢失窗口。具体生产失败政策待确认。
- Workflow 版本先使用同版本、同契约的显式绑定，拒绝明显不兼容/缺失定义，报告无法自动检测的用户代码/外部依赖变化。不建设生产 Registry 或迁移协议。

如实验发现这些假设不足，记录现象和替代方案；三方案必须在相同假设下比较，不把实验选择写回正式 DESIGN。

## 3. 三种可运行记录方案

A. Full Snapshot：初始及每个 Commit 直接导出完整可恢复状态；独立记录可直接重建目标状态。不得用全量历史或每个 Commit 深拷贝无关业务数据替代最小状态。允许合理的不可变共享，但编码体积、实际持有引用和存储策略须如实计量。

B. State Operation：初始完整状态 + 每个 Commit 的有序增量（一次可以含多个状态修改）。从真实修改边界捕获或采用有明确成本的等价机制；不要默认每次全量扫描 diff，也不要为增量强制所有直接状态修改经过通用解释器。重放仅恢复逻辑数据，不运行用户代码。检测记录缺失、乱序、重复/不合法应用等，不制造成功恢复。

C. Hybrid：复用 A/B 的快照和增量能力，在指定周期保存完整状态、其余保存增量；测试 10/100/1000 Commit 周期（在短负载中可按实际规模调整并披露）。从最近不晚于目标的完整记录与连续增量恢复任意历史 Commit。记录周期是实验策略，不是 Core 公共契约；不得丢掉历史边界以换取性能。

三者使用相同真实提交语义、状态数据契约、编码/校验条件和同类持久化确认方式。可以优化各自实现但不得降低恢复精度；不得把不可比的额外历史保留或差异化 fsync 混进对照。保存统一可执行入口、模式开关及必要的序列化/反序列化、重放和 restore/fork 演示；公开生产 API 及内部类型布局不在本阶段锁定。

## 4. 正确性验证优先

- 普通同步/异步 Chain：已提交 Operator、Hook、Condition 不重复执行；中间值与最终 Output、Context、Errors 一致；覆盖 None/UNSET、Typed DTO、失效消费者释放。
- 可控并行 A/B/C：一个已完成、一个正在执行、一个已挂起；在 A Commit 捕获全局状态，原 Invocation 不暂停，恢复后只重新运行尚未提交工作。覆盖多个并发完成、准备阶段、最后 Unit 至 Node 结算间隙、空 Map、同步重入、合法 pause/cancel/respond、原子响应与失败清理。
- Map 部分完成/大 Map 并发，保留结果顺序、部分输出、必要输入及待处理 Unit；不重做已提交 Unit。Map+Stream、Retry、Timeout、Stream 关闭与取消、不同 FailurePolicy，Join/分支、共享 Header 与嵌套 Loop；检查已提交路由不会再次评估。
- 多 Segment Suspension，未响应、部分响应、整批已接受未消费、重复回复拒绝、继续挂起、重试及跨时钟域 Backoff；恢复前后身份、参数、状态与错误一致。
- 每个小型确定性用例逐 Commit 比较 A/B/C 重建的规范化逻辑状态，并从各类 Commit 恢复继续执行；非确定性并行用可控 barrier/输入与业务不变量验证，不要求实际 Task 调度或时钟采样完全相同。对历史点 Fork，证明原 Invocation 不被改变，双方状态不共享可变数据。
- 实际序列化到字节/文件，销毁原对象，在新进程重新编译同版本 Workflow 并恢复；注入进程突然退出/截断记录/持久化异常，明确最后可靠提交及预期重做范围；用测试 side-effect counter 验证已提交工作不重做，并展示未提交副作用不具 exactly-once。
- 保留现有 Core 全量回归（包括 Event Off/Basic/Standard/Full、User Event、合法同步重入、native cancellation、资源释放）；Off 不生成恢复专用历史/记录，不依赖 Event 开启。不要通过删除测试、缩小合法用法或吞掉真正缺陷获得通过。

## 5. Benchmark

优先复用现有真实 Core benchmark workload，并补充可控制并行恢复、历史恢复和故障注入。先小规模跑通、验证结果和记录数量，再扩展正式规模；不要求因明显超预算的 Snapshot 负载耗尽磁盘/内存。设置明确停止条件，保留实际完成规模和失败/截断原因，不填造数字；外推与实测区分。

| 工作负载 | 建议规模 | 目的 |
| --- | --- | --- |
| 同步/异步 Chain | 2,000 Node | 低热状态、固定成本 |
| Map | 1K / 10K / 100K Unit，至少并发 1 和 16 | 提交密度、部分进度、增长率 |
| 并行 DAG / Join | 多宽度、多并发度 | 全 Invocation 一致状态 |
| Loop | 含嵌套、共享 Header 代表例 | Scope/调度状态 |
| Stream | 100K Chunk，含 Map+Stream 代表例 | 无逐 Chunk Commit、热路径 |
| 大载荷 | 1/16/64 MiB、含长期未消费值 | 重复编码、内存与写入 |
| Suspension/Response | 1K/10K，批量及部分响应 | 挂起及在途恢复 |
| 长期 Context | 小变化、持续驻存 | 增量与全量差异 |
| Retry/Timeout | 含 Backoff、恢复注入 | 时间逻辑与重做成本 |

对照组：已验收 Core 源码 Off、实验源码 Off、A、B、C 多周期；主矩阵关闭两类 Event，选代表负载复测 Runtime/User Event 同时启用，验证独立性及组合成本。第一轮内存记录/计数 Sink，分别测量采集与实际编码（若不保留记录则单独标明，不能用于历史恢复比较）；第二轮同一 SQLite 测试 adapter，使用相同事务、同步级别、可靠确认条件、编码方式，逐 Commit 可靠写入为主要对照；物理批量写入另组测量并报告相同丢失窗口。SQLite 仅为测试，不进入 Core 生产依赖。

指标：总执行耗时、吞吐量、Commit 延迟分布、采集/编码/写入分项（说明计时开销）、记录数及实际字节、单条峰值、磁盘占用、Python 分配峰值与 GC 后驻存（能测 RSS 则另列），最新与多个历史点重建/恢复耗时、增量长度、重新执行的工作数量。区分 Core 与保留历史的测试 Sink 内存。记录工作负载结果校验、逻辑 Commit 数及覆盖范围，比较相同耐久性和恢复保证，不设任意性能通过阈值。

同机器、同 Python/依赖、同负载、同编码及存储配置；预热后每组至少 5 次有效计时（资源限制时说明），交错或正反顺序避免测量偏差；报告原始样本、中位数和离散程度，记录源码 SHA、环境、命令、参数、种子、存储设置、故障模型。区分冷启动、热执行与恢复成本；使用现有基线 runner 或等价共享 workload 验证对照公平性。分析实现侵入性、数据结构、不可重用代码、维护难度和 Off 热路径成本。

## 6. 交付与停止条件

1. 实验分支上提交共享原型、三种模式、测试、可复现 benchmark runner、原始数据；原始数据与脚本放在 `benchmarks/phase4.4-recovery-prototype/`。不覆盖旧 benchmark。
2. 新增 `docs/reports/REPORT-PHASE4.4.0.md`（中文），包含实际分支起点/测试源码 SHA、可恢复字段分类、实际提交点映射、各原型实现差异、正确性与失败复现、性能矩阵及原始数据链接、未跑项/失败项/资源限制、未决语义、推荐方案及替代方案理由、可合并/移植/需舍弃的代码范围。不要宣称未执行的测试或 Benchmark。
3. 按 AGENTS.md 使用 uv 执行 Core 全量、隔离、workspace、Ruff lint/format、build；实际运行并报告任何历史问题或未完成项。确保无真实外部业务请求、无遗留测试进程、无无关修改。
4. commit 并 push 实验分支，提交最终 SHA、报告和复现命令，停在 review。不得自行验收、修改规划文档、merge 回 core 或启动正式 Phase 4.4/4.5/4.6。正式方案由负责人基于证据选择，不因原型成功而自动采用。
