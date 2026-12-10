# Phase 4.2 — Runtime Event 实现与验证

## 接口与执行边界

`Invocation(..., event_sink=sink)` 启用同步 Runtime Event。Sink 提供 `level` 和同步 `append(event)`。Core 在构造时读取一次 Level。公共类型为 `RuntimeEvent`、`RuntimeEventTiming`、`RuntimeEventLevel`、`RuntimeEventType` 和 `RuntimeEventSink`。

- Off 通过可选 Recorder 入口跳过采集。Basic 记录 Invocation、Node、Routing、真实 Edge/Scheduler 错误与外部挂起和响应。Standard 增加实际 OperatorCall、已调用的自定义 Hook 和内部计时。Full 进一步在相同记录边界采集业务数据。
- 事件包含 Invocation 内从 1 开始的序号和 Unix epoch 微秒时间戳。适用的 Timing 字段使用单调时钟的纳秒差。序号在交付前生成，Sink 普通失败可能留下间隙。Node 和 Call 各自使用实际 Scope、Unit、Attempt 和 Segment 身份。Segment 从 1 开始，Retry 的新 Attempt 重置 Segment。
- 在 Node 的有效输出与 Binding 提交后、Condition 前发送 `NodeCompleted`。Routing 的 `evaluated` 只有实际成功求值的布尔判断，`committed` 表示结算是否提交，`resolutions` 和 `boundaries` 是当次结算中实际记录的正向选择，可包含延迟传递的激活。真正执行的下游由后续 `NodeStarted.incoming` 定位。Condition 失败即时发 `EdgeFailed`，调度错误仍使用既有 Invocation 错误路径。
- 每条 Event 在事实发生时同步交付。Core 捕获 Sink 的普通异常，用独立 Logger 尽力报告类型和消息，然后继续尝试后续事件。执行状态按原清理路径更新，真实控制信号继续传播。互相嵌套的同步交付只累计一次重叠的日志开销。
- Full 数据使用现有只读业务快照，`event.has_data` 区分业务 `None` 与缺失。Binding 的 Data 由 `set` 与 `deleted` 组成，使用本次事务修改的顶层键和对应提交值，嵌套变化以该键的新快照表示。Map 整组数据需要保存已验证槽位时，Full 对这些槽位建只读容器。既有值继续共享。
- Recorder 只保留在途 Node 与必要的 Ready 时间和稀疏续体或 Retry 计时。取消结算清理执行数据，Stream 计数不保留 Chunk，Sink 自行决定保留哪些 Event。`ErrorInfo` 仅共享安全诊断字段，用户异常携带的非字符串错误码从事件诊断中省略。

## 行为验证

测试覆盖 Off 的时钟和对象构造、共享 Sink 序号、各级别字段、Hook 与契约错误、空 Map 和有界 Map、Stream 计数、真实重试与超时、普通及 eager Task Factory 的取消、原子响应、暂停与停驻、嵌套共享 Header，以及 Phase 4.1 混合失败与真实调度错误的顺序。驻存验证复用了正在等待的 Join、失败分支和 Map/Stream 等引用检查，并单独检查 Full 的响应在消费及取消后释放。

| 验证 | 结果 |
| --- | --- |
| Core 全量、隔离 Core、工作区全量，使用 `pytest -W error::RuntimeWarning` | 各 512 项通过 |
| `uv run ruff check .` | 通过 |
| Core 源码、测试、新 Benchmark 与本报告的 Ruff 格式检查 | 44 个文件通过 |
| `uv run ruff format --check .` | 原有 DESIGN、PHASE4.2 需求和 Phase 3.1 Review 的代码块被报为未格式化 |
| `uv build --package autoagent-core` | sdist 与 wheel 构建成功 |

三个格式差异文件均与同步后的 `core` 相同。完整验证使用仓库规定的 uv 命令。

## 性能与驻存

正式结果使用相同的 uv 环境和工作负载。基线为 Phase 4.1 验收提交 `4c84005eab623511b5075eff570bf9a7f03b8292`，`packages/autoagent-core/src` 的 Git tree 为 `60b238f47b3a7547220eebaa2374cbc68dc4e73d`。候选源码树为 `663b7f025dbebdadc14acfaa3a33fdcf8a372acb`。原始 JSON 包含脚本 SHA-256、运行环境、命令、参数、逐样本耗时、事件数量及 Python 内存追踪。计时和 `tracemalloc` 分开运行。

每个计时场景预热一次并测量五次。大 Map 按 50,000 Unit、并发上限 16 运行。Stream 消费 100,000 Chunk。大输出场景用 16 MiB 字符串作为中间值，最终出口只返回长度。低开销 Sink 仅计数，慢 Sink 每次同步休眠 0.1 ms，异常 Sink 每四条失败一次。测试脚本关闭异常场景的日志输出，以便将外部日志 I/O 排除在比较之外。

### 耗时

表中为候选先跑的复测中位数，单位 ms。首测的数据和逐样本分布见归档。

| 负载 | Phase 4.1 | Off | Basic | Standard | Full |
| --- | ---: | ---: | ---: | ---: | ---: |
| 同步链，2,000 节点 | 67.030 | 68.470 | 97.999 | 122.092 | 122.269 |
| 异步链，2,000 节点 | 71.324 | 73.295 | 103.439 | 128.337 | 128.815 |
| Join，2,000 支路 | 39.756 | 41.555 | 64.897 | 87.111 | 86.891 |
| Loop，2,000 轮 | 166.309 | 170.075 | 201.910 | 231.648 | 232.582 |
| Map，50,000 Unit | 131.687 | 133.322 | 133.237 | 488.757 | 502.813 |
| Stream，100,000 Chunk | 116.280 | 116.763 | 116.912 | 122.486 | 122.557 |
| 16 MiB 中间输出 | 0.877 | 0.870 | 0.943 | 0.920 | 0.916 |

Off 在两轮的长同步链、Loop 和 Map 分别慢 1.57%–2.15%、1.84%–2.26% 和 1.24%–1.40%。Join 和异步链在两轮的变化方向不同。16 节点短链两轮慢 0.028 ms 和 0.046 ms（5.07% 和 8.25%）。Off 的定向测试同时确认无 Event 构造和专用时钟调用。测量运行于 Linux x86-64、Python 3.12.16、Pydantic 2.14.4，环境可见 4 个逻辑 CPU，未固定频率与进程调度。

在 16 节点短链上，Full 低开销 Sink 的两轮中位数约为 1.018 ms。慢 Sink 时为 17.547–20.787 ms，其中 append 内测量的中位数合计为 15.452–18.085 ms。异常 Sink 每次在 82 次交付中失败 20 次，执行正常完成，中位数为 1.078–1.086 ms。这组异常数据包含 Core 的隔离和报告调用开销，排除了 Logger 外部输出开销。低开销 Sink 测量包含计数本身的成本。

### 事件规模与数据驻存

| 样本 | Off / Basic / Standard / Full 事件数 | Off / Basic / Standard / Full 峰值字节 |
| --- | --- | --- |
| 50,000 Unit Map | 0 / 5 / 100,005 / 100,005 | 1,263,117 / 1,264,413 / 1,265,245 / 1,265,245 |
| 100,000 Chunk Stream | 0 / 5 / 7 / 7 | 16,525 / 17,901 / 18,565 / 18,613 |
| 16 MiB 中间输出 | 0 / 8 / 12 / 12 | 16,793,958 / 16,795,510 / 16,796,046 / 16,796,302 |

两轮的计数型 Sink 在完成并释放 Invocation 后，Map 和大输出场景的活跃 Python 分配均为 592 B，Stream 为 432–592 B。这里测量的是 `tracemalloc` 所见分配，进程 RSS 和外部持久化未测量。带挂起的 Map 回归另外验证 Basic 会保留实际外部等待记录。

在 16 MiB 场景中，示例 JSON Sink 按事件独立编码，Basic 为 2,043–2,044 B，Standard 为 3,891 B，Full 为 50,335,699 B。Full 的大对象出现在调用结果、Node 输出和下游调用输入三个实际边界。Core 共享只读载荷，JSON Sink 付出独立编码成本，Full 该样本的外部编码耗时中位数为 108.325–109.500 ms。

## 原始数据

- [Benchmark 脚本](../../benchmarks/phase4.2-runtime-event/run_events.py)
- [首测基线](../../benchmarks/phase4.2-runtime-event/baseline.json) · [首测候选](../../benchmarks/phase4.2-runtime-event/candidate.json)
- [复测基线](../../benchmarks/phase4.2-runtime-event/baseline-reverse.json) · [复测候选](../../benchmarks/phase4.2-runtime-event/candidate-reverse.json)
