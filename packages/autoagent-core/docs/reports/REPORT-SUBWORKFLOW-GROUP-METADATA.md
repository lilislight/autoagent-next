# SubWorkflow Group Metadata 实现报告

2026-12-16，`core-dev`，基线 `eb9619e`。依据[专项需求](../requirements/SUBWORKFLOW-GROUP-METADATA.md)、DESIGN §4.3、§4.3.1 和 DEC-040。已完成本地实现与验证，待 Review 和负责人验收。

## 编译结果与归属

- `autoagent.core.compiler` 与 `autoagent.core` 均导出 frozen、slots 的 `WorkflowGroupIR`。在 `WorkflowIR` 原有构造字段之后追加 `groups: tuple[WorkflowGroupIR, ...] = ()`。无 SubWorkflow 时仍跳过展开。
- 每段 placement 路径编码为十进制字符数、冒号和原始 ID，依次连接。读取长度即可确定每段边界，原文中的 slash、引号、数字、冒号及 Unicode 字符均可保留。路径 `("a", "b")` 与 `("a/b",)` 分别得到 `1:a1:b` 和 `3:a/b`。身份仅在所属 IR 内使用，与 Node ID 分开。
- 进入 Frame 时按声明顺序登记路径 ID、直接父 ID 和 placement。每个普通 Node 与其直接所属 Group ID 成对传递，根节点的归属为 None。原有逐层入口可达性筛选同时裁掉节点与归属。Exit 只决定外接端点，其他可达出口仍在图中。
- 按保留节点的顺序收集直接成员，逆序遍历 placement 补齐有效父链，再按原顺序输出有成员或有效后代的 Group。每项保存 `id`、`parent_group_id`、原始 `label`、引用定义的 `workflow_id` 和 `workflow_version`、直接成员 `node_ids`。子定义描述值直接保留，未增加校验或转换。编译临时数据不进入运行期。
- 生产改动限于 Compiler、IR 与公开导出。原有冲突检查、端点解析、Node/Edge/Loop ID、Hook 局部身份与执行路径保持原样。源码检查确认 Runtime 未读取或复制 Group，两个并发 Invocation 持有同一 IR 并得到各自预期输出。Checkpoint 仍使用根 Workflow 身份，更换子定义 ID 和版本后的等价图可加载原 Checkpoint。

## 代表性结果

无边图中，`a` 选择 `keep`，内部 `b/x` 被裁剪。根层另一个 placement `a/b` 引用含 `x` 的叶子图，输出如下。

| Group ID | 父 ID | label | 直接成员 |
| --- | --- | --- | --- |
| `1:a` | None | `a` | `a/keep` |
| `3:a/b` | None | `a/b` | `a/b/x` |

将第二个 placement 换成普通 Node `a/b/x` 后，最终两个 Node ID 不变，仅输出第一行。两种情况都没有 `1:a1:b`。

另一例中，外层入口直接连接 `kept/inner/end`。最终 `box` 直接拥有 `box/begin`、`box/finish`，`kept` 的成员为空，子 Group `inner` 仅有 `box/kept/inner/end`。同级不可达的 `removed` 及其子树全部消失。

## 本地验证

Linux x86_64，Python 3.12.16，使用 uv 从仓库根目录执行。

| 项目 | 结果 |
| --- | --- |
| test_subworkflow.py、test_compiler.py | 86 通过，覆盖重复引用、特殊路径、深层展开、裁剪复用、实际冲突、Loop、Hook、Event 与恢复 |
| Core 全量及 Workspace 全量 | 各 851 通过 |
| 隔离 Core，仅附加 pytest 和 pytest-asyncio | 846 通过，5 项因未安装可选 pydantic 跳过，已在全量环境通过 |
| uv build --package autoagent-core | sdist、wheel 成功。单独安装 wheel 验证两个导出及子定义 None ID、整数 0 版本原值保留 |
| Ruff lint 与 Python format | 全仓 lint 通过，排除 Markdown 后 95 个文件格式通过 |
| 全仓 Ruff format | 9 份既有 Markdown 的代码块需格式化，均位于只读 DESIGN、requirements、reviews，未修改 |
| git diff --check | 通过 |

## 编译成本与限制

本地用 timeit 做小规模抽查。同一环境下分别测量基线和本次实现，预建 Workflow 并预热一次，重复调用同一 Compiler 的 compile，取 5 轮单次平均耗时的中位数。叶子为单个整数恒等 Operator 节点，无边。宽图重复引用同一叶子，深图每层仅含一个名为 box 的 placement。

| 输入 | 每轮次数 | 基线 μs | 本次 μs |
| --- | ---: | ---: | ---: |
| 普通叶子 | 2000 | 24.9 | 25.1 |
| 并列 100 个 placement | 100 | 806.7 | 927.5 |
| 嵌套 1001 层 | 10 | 3873.4 | 6587.9 |

增量来自路径字符串、归属传递和只读结果构造。每个 Group 保存完整路径，固定段长的单链中路径总字符数随深度呈平方增长。展开与父链处理仍为迭代式。数据仅反映本机编译抽查，未测峰值内存或完整 Runtime Benchmark，未验证远端三平台 CI。

## Review 后续验证：Windows 异步 Stream 超时测试

### 失败与定位

[原始 CI](https://github.com/lilislight/autoagent-next/actions/runs/49809485679) 对应 `5ab5e52`。Ubuntu、macOS 通过。[Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49809485679/job/153462410097) 在 `test_sync_and_async_stream_parity_with_a_chunk_mapper[timeout-timeout-async]` 的 mapped 模式得到 completed。Python 3.12.10 日志显示 GetTickCount64 分辨率为 15.625 ms，QueryPerformanceCounter 分辨率为 100 ns。原日志未记录该次读取的实际耗时。

原测试假定 `asyncio.sleep(0.02)` 返回时 10 ms 预算必已耗尽。事件循环可在一个时钟分辨率内提前处理定时器，读取可能提前抛出 StopAsyncIteration。Core 使用 perf_counter_ns 核对截止时间，提前唤醒时重新安排超时，在调用 finish 前再次检查。若实际仍在预算内，正常完成符合契约。

### 受控复现与修复

在 Linux Python 3.12.16 上直接运行原参数化用例，用 perf_counter_ns 分别测量读取与 Invocation.run。以下探针仅用于本地诊断，未改动生产代码。

- 原生循环下，三种模式的读取均在约 10.3 ms 被取消，结果为 failed/timeout。
- 将循环时钟量化到 15.625 ms，让下一跳距起点约 4 ms，另安排 6 ms 空回调唤醒循环。原 20 ms 休眠实测 7.342 ms 返回，整次 run 为 7.624 ms，复现 completed 和原断言失败。此处在 off 模式即可复现，和原 CI 失败的模式不同。
- 对照组让读取先让出循环，再同步等待 12 ms 后耗尽，排除定时取消抢先执行的影响。实测 12.212–12.443 ms，三种模式均得到 failed/timeout，未调用 finish。实验支持提前唤醒导致测试前提失效，未发现 Runtime 超时缺陷。

修复提交 `236e435` 只改动 test_stream.py 的异步超时输入。读取等待一个不会被设置的 asyncio.Event，由原 10 ms Attempt 超时取消。保留失败阶段、禁止 finish、迭代和关闭次数、Chunk 事件及三种模式一致性断言。另有空 Stream 测试继续覆盖晚到耗尽和抑制取消。未修改 Group Metadata、Runtime 或 CI 配置。

修复后强制首个超时回调在 5.37–5.46 ms 唤醒，按 15.625 ms 分辨率预留重排时间，三种模式均在约 27 ms 以 timeout 失败并通过全部断言。本地 Stream、Timing Correctness 和 SubWorkflow 定向 101 项通过，Core 与 Workspace 各 851 项通过，Ruff lint、Python format 和 diff check 通过。

### 修复提交的三平台 CI

[Core Cross-Platform Tests #49810993783](https://github.com/lilislight/autoagent-next/actions/runs/49810993783) 已成功完成。Python 3.12 下 [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467698323)、[Ubuntu](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467698820)、[macOS Intel](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467699254) 各 851 项通过。Windows 另执行现有计时回归 5 轮，每轮 25 项通过。该重复选择集不含本次修复用例，修复用例由三平台全量测试覆盖。待负责人最终验收。
