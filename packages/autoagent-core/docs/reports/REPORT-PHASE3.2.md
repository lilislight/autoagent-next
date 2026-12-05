# Phase 3.2 — Invocation Interaction 实现与验证报告

## 交付范围

在 `core` 的 `0a436a8` 上实现 Phase 3.2。公开变更为新增同步 `Invocation.respond()`、异步迭代 `Invocation.watch()`，以及允许从 `suspended` 显式 `run()`。源码改动集中在三个 Runtime 文件，增加 137 行、删除 23 行。Scheduler、Executor、Compiler、业务值契约和稳定边界的 Result 机制沿用 Phase 3.1。

- `respond` 和 `resume` 共用批次接受路径。先捕获并校验所有响应，再整体移除公开与内部等待关系，将响应保存在原 Unit 的续体进度中。自定义 Mapping 或值校验期间可能执行用户代码，因此提交前再次核对准入和目标，确保抢先接受同一 ID 时整个外层批次被拒绝。
- `respond` 在运行中唤醒现有 drive，在暂停收尾、已暂停或挂起时只暂存响应。`resume` 仍然负责驱动或等待稳定边界。`run` 从 `suspended` 走正常调度和结算，没有可推进工作时再次自然停驻。
- `watch` 从已提交的公开 Observation 读取最新状态。初次读取得到当前 Result，后续在生命周期、未解决挂起、出口或已确认错误提交时唤醒。每个正在等待的观察者使用独立 Future，观察进度用一个内部版本号判断。发布只完成当前等待，允许合并变化。没有观察者使用过 Watch 的 Invocation 不分配通知原语；终态释放通知入口。保持非终态 live view 与稳定边界 Result 的区别。
- Pause 保留待消费的响应数据，执行、失效和清理沿用既有 Unit 所有权。Watch 不参与稳定边界判定。内核缺陷继续传播给 drive 和等待中的已接受 Control，Watch 可读最终 `failed`，业务错误列表中没有缺陷的替代条目。

## 正确性验证

补充了原子批次、重复 ID、显式 `None`、响应隔离、停驻与分批再驱动、暂停收尾接受响应、取消和 fail-fast 失效、Map 失败清理期间的观察等测试。并发测试在普通和 eager Task Factory 下验证，另一个 Unit 仍然活跃时可通过 Watch 发现并回复挂起。另有测试覆盖四类公开变化、无伪通知、多个观察者独立等待、主动关闭与等待取消、慢消费者合并、终态订阅和内核缺陷。原有 Resume 行为测试保留，Retry、累计 Timeout、Stream 和 Loop 续体测试同时覆盖 Respond 路径。更新了旧版禁止从 `suspended` 运行的断言。

| 检查 | 结果 |
| --- | --- |
| Invocation、Interaction、Suspension、Loop 针对性测试，`pytest -W error::RuntimeWarning` | 154 通过 |
| Core 全量、工作区全量、隔离 Core，均使用 `pytest -W error::RuntimeWarning` | 各 391 通过 |
| `uv run ruff check .` | 通过 |
| `uv run ruff format --check packages/autoagent-core/{src,tests,benchmarks/phase3.2-invocation-interaction}` | 40 个文件通过 |
| `uv run ruff format --check .` | 两处基线代码块格式差异，位于现有 DESIGN 和 Phase 3.1 Review |
| `uv build --package autoagent-core` | sdist 和 wheel 均构建成功 |

隔离命令为 `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest -W error::RuntimeWarning -q packages/autoagent-core/tests`。全仓格式检查报出的两份文件与同步后的 `core` 一致，保持原样。

## Watch event loop 边界修复

在 `da026f4` 上用两个线程各自运行 asyncio event loop，复现了首次 Run 发布通知时跨 loop 唤醒导致的 `RuntimeError`，以及该异常让 Invocation 停留在 `running` 的问题。

发布时从 Observation 移出本批等待者，只唤醒发布所在 loop 的 Future。在另一 loop 上等待的 Watch 由调用方在原 loop 取消等待。首次 Drive 前在同一 loop 上等待仍可正常接收通知，首次 Run 继续决定 Drive 的所有权。将 `running` 发布纳入已有 Drive 异常清理路径。若发布发生内核缺陷，Invocation 结算为 `failed`，异常向驱动方传播，Watch 可读取最终结果。

- 新增三个回归用例，在原始提交上均复现缺陷，覆盖首次 Run、直接 Cancel，以及发布 `running` 发生内核缺陷后的终态。Interaction 和 Invocation 定向测试 52 项通过，Core 全量测试 394 项通过，均启用 `-W error::RuntimeWarning`。
- 另用两个线程的 debug event loop 验证了 Run 正常完成、直接 Cancel 正常取消，以及在注册 loop 上取消外部 Watch 等待。
- 全仓 Ruff lint 通过，Core 源码、测试和本报告的 Ruff 格式检查通过。本次验证聚焦 Watch 发布与 Drive 启动，历史 Benchmark 矩阵沿用原始测量。

## 性能与驻存

测量基于同一台 Linux x86-64 主机，Intel i5-1135G7，环境可见 4 个逻辑 CPU，Python 3.12.16，Pydantic 2.14.4。基线由 `git archive` 提取并通过 `PYTHONPATH` 导入。原始候选基于 `0a436a8`，测量时的源码差异 SHA-256 为 `168af0401bb684d5d39663fefbb3e47dd42b1403b11b4abd99735c1f6d95714b`，与随后提交 `da026f4` 的源码差异一致。两者使用同一 uv 环境。每个计时场景预热一次后记录五次，用中位数比较。

以下 Git tree SHA 对应 `packages/autoagent-core/src`。

| 版本 | Git tree SHA | 测量状态 |
| --- | --- | --- |
| Phase 3.1 验收基线 `6de6b9aba882876ec1082cbc05834e4609f87150` | `24bf9b23176120a47007e3d8b6efb55318ab2bb2` | 原始基线 |
| Phase 3.2 候选 `da026f4` | `d20906ab2b0b7333d1d1556a4957b0f5c52763bc` | 原始候选 |
| Watch event loop 修复后 | `21aa14f59ccab28f92d6d1dbc1f89c610e13bf9b` | 本次仅执行行为与工程检查 |

核心矩阵使用 Phase 3.1 原脚本，完整矩阵分两轮测量，顺序分别为基线→候选、候选→基线。新增交互脚本覆盖 1,000 轮稳定边界和 2,000 个 Map Unit，容量为 8，并用一个活跃分支阻止提前自然停驻。基线可执行 Resume、轮询加 Resume 两个共有场景。其余交互场景用于衡量候选版本中的用法差异。原始 JSON 保留每次计时、调度计数和测量命令。

### 不使用 Watch 或 Respond 的核心矩阵

| 场景 | 首轮基线 → 候选，中位数 ms | 复测基线 → 候选，中位数 ms |
| --- | ---: | ---: |
| 10,000 节点同步链 | 338.359 → 338.447（+0.03%） | 341.951 → 346.901（+1.45%） |
| 10,000 节点异步链 | 361.697 → 362.521（+0.23%） | 366.461 → 371.878（+1.48%） |
| 10,000 节点 DAG Join | 255.351 → 249.940（−2.12%） | 250.629 → 258.999（+3.34%） |
| 100,000 轮 Loop | 8,926.885 → 8,879.951（−0.53%） | 8,966.704 → 9,092.645（+1.40%） |
| 100,000 Unit 同步 Map | 263.162 → 266.326（+1.20%） | 264.888 → 262.384（−0.95%） |
| 100,000 Unit 异步 Map，Handler 立即返回 | 267.565 → 273.568（+2.24%） | 271.253 → 269.300（−0.72%） |
| 100,000 Unit 异步 Map，Handler 主动让出 event loop | 382.452 → 393.061（+2.77%） | 386.417 → 389.900（+0.90%） |
| 8 个并行 Invocation，每个 1,000 节点 | 212.611 → 213.062（+0.21%） | 211.308 → 218.360（+3.34%） |

最大的异步让步 Map 在两轮均小幅变慢，幅度为 0.90%–2.77%。同规模同步 Map、立即返回的异步 Map、DAG Join 和 Loop 在两轮的变化方向不同。主机频率和任务调度未固定，这些数据反映该机器上的实测波动。并行 Invocation 探针的 event loop 延迟 p95 首轮为 0.183 → 0.182 ms，复测为 0.181 → 0.196 ms。原矩阵的 100 MB 中间输出与 Map 输入驻存测量中，候选采样点分别为 15,234 B 和 15,624 B，两项均比基线多 8 B。

### 交互方式对比

| 场景 | Phase 3.1 基线，中位数 ms | Phase 3.2 候选，中位数 ms |
| --- | ---: | ---: |
| 1,000 轮 Resume | 36.587 | 37.810（+3.34%） |
| 1,000 轮 Respond 后 Run | — | 39.139 |
| 并行 Map，轮询加 Resume | 21.376 | 21.846（+2.20%） |
| 并行 Map，轮询加 Respond | — | 21.638 |
| 并行 Map，Watch 加 Respond | — | 21.808 |

并行样本每次以三批回复全部 Unit。候选的 Watch 加 Respond 记录五次迭代交付，外部轮询次数为零，也无需为各批次创建 Resume 等待任务。这组负载的轮询次数本来就少，只能说明几种交互方式在该负载下耗时接近。

### 驻存与观察者释放

- 16 MiB 响应在停驻后仍可被续体正确消费。五次测量中，挂起接受响应后活跃分配均为 16,778,561 B，运行并消费后降至 1,208–1,622 B。
- 已暂停时接受相同大小的响应，观察到 16,778,561–16,778,721 B 活跃分配。取消后降至 784–944 B。两组采样均保留最终 Result。
- 慢观察者在 Invocation 创建时读取一次，跨 1,000 次交互停顿至终态。请求大小为 128 KiB，第 10 轮和第 999 轮采样分别约为 132 KiB 和 133 KiB。每次运行两点相差 1,007 B，终态为 2,380 B，观察者直接取得最终 Result 后结束。
- 同一未结束 Invocation 上依次创建、取消等待并关闭 512 个 Watch，回收检查时仍存活的观察者为 0。

驻存指标为 `tracemalloc` 跟踪的 Python 活跃分配及峰值。结果验证本次工作负载下响应的保留与释放，以及通知未随历史累积。进程 RSS、跨进程观察和真实外部服务延迟未测量，跨进程支持也不属于本阶段。

## 归档

- 核心矩阵 [原脚本](../../benchmarks/phase3.1-resumable-execution/run_phase11.py)，[首轮基线](../../benchmarks/phase3.2-invocation-interaction/phase31-baseline.json)，[首轮候选](../../benchmarks/phase3.2-invocation-interaction/phase31-candidate.json)，[复测基线](../../benchmarks/phase3.2-invocation-interaction/phase31-baseline-reverse.json)，[复测候选](../../benchmarks/phase3.2-invocation-interaction/phase31-candidate-reverse.json)。
- 交互和驻存 [脚本](../../benchmarks/phase3.2-invocation-interaction/run_interaction.py)，[基线数据](../../benchmarks/phase3.2-invocation-interaction/interaction-baseline.json)，[候选数据](../../benchmarks/phase3.2-invocation-interaction/interaction-candidate.json)。
