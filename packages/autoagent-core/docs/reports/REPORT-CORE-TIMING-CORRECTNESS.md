# Core 跨平台时钟与 Timeout 正确性修复

## 基线与复现

开发分支为 `core-dev`。需求基线为 `73909bf079d06056b00ef6c3fb646c60d5804c9b`，Core 源码树为 `95dd3d50c355d5ee1d1e04a58f5539b1317d8c5f`，测试树为 `9083c9022e7de806323593adf665fb76ca06e602`。实现及初始 CI 提交为 `98a418d1e3e2151ccfdbc0cc6a02dc593bf0e960`，Core 源码树为 `45c03d22073ea56d245176a97a9a34cab746d206`。实现依据为 DEC-039、DESIGN §6.5、§12.2、§12.4 和 [专项需求](../requirements/CORE-TIMING-CORRECTNESS.md)。

| 问题 | 基线实际现象 | 修复后 |
| --- | --- | --- |
| C1 Event Timing | 既有 Windows 日志记录嵌套 SubWorkflow 恢复后的 `elapsed_ns == 0`。CPython 3.12 Windows 的 `monotonic` 粒度为 15.625 ms，无法区分同一 tick 内的读数 | Event 实际耗时使用 `perf_counter_ns`。原嵌套恢复用例验证恢复后的 elapsed 至少包含完整保存值及测得的停驻间隔，其他定向用例验证精确累计 |
| C2 同步迟到结果 | 既有 Windows 日志中迟到同步 Output 得到 completed。本地固定 loop 时钟并推进实际时钟后，基线分别接受 Output 和 Suspension | 两种返回值都按 `UnitTimeoutError` 结算，输出、绑定和挂起均未提交 |
| C3 Stream 超时边界 | 基线在提前触发 timer 时取消了仍能及时返回的 Operator。在已届实际期限的受控场景中，异步生成器捕获取消并结束后基线仍调用 `finish` | 提前唤醒重新等待，实际到期才请求取消。吞取消后仍阻止后续规约，并完成迭代器清理 |
| Stream 规约和拉取 | 基线在 `initial` 或 `add` 耗尽期限后仍开始拉取。在主动推进 loop 时钟的对照中，Chunk Mapper 到期后，基线仍调用 `add` 并再次拉取 | 拉取前检查期限。Mapper 和交付完成后再次确认期限才开始 `add`。已开始交付的 Chunk 保留其已发生行为 |
| Retry 提前准入 | 控制 loop 唤醒时，基线在实际仅过 10 ms 时准入配置为 100 ms 的 Retry | 首次唤醒只重新等待，在实际经过 110 ms 的第二次受控唤醒后准入 |
| Checkpoint 采样 | 模拟结构提取耗时 3 s 时，基线墙钟采在提取前，Event elapsed 采在提取后。实际经过 5 s，恢复后累计报告 8 s | 保存和加载各自配对采样墙钟与高精度时钟，恢复后准确累计 5 s |

历史 Windows 证据来自项目 [首轮 SDK CI](https://github.com/lilislight/autoagent-next/actions/runs/49245429187/job/151502024980)、[第二轮 Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414047) 和 [第三轮 Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49246285931/job/151504943766)。实现前在 Linux 对基线执行了 9 个确定性负例，均出现预期差异。历史 Windows 日志没有记录失败瞬间的双时钟读数。标准库机制可见 [CPython 3.12 时钟实现](https://github.com/python/cpython/blob/v3.12.10/Python/pytime.c)、[事件循环](https://github.com/python/cpython/blob/v3.12.10/Lib/asyncio/base_events.py) 和 [Timeout](https://github.com/python/cpython/blob/v3.12.10/Lib/asyncio/timeouts.py)。

## 实现

- Timeout 在执行边界使用高精度单调期限。内部等待使用 asyncio，提前唤醒后依据实际剩余时间重新挂 timer，并留出一个 loop 时钟刻度，避免粗粒度时钟下反复立即唤醒。确认到期后由公开的 `asyncio.Timeout.reschedule` 触发原生取消管理，退出时清理等待句柄。同步 Handler 沿用直接执行，返回时按实际期限判定。Attempt 预算按 Segment 实际耗时扣减，Retry 开启新预算。业务异常、契约错误、Core 缺陷和 native cancellation 沿用既有分类及优先级。见 [unit.py](../../src/autoagent/core/executor/unit.py) 和 [_timing.py](../../src/autoagent/core/_timing.py)。
- Stream 在 `initial`、pull、Chunk Mapper、`add` 和 `finish` 的实际消费边界检查期限。失败及取消继续关闭迭代器。没有 Timeout 策略的路径无期限读时钟和 timer。见 [unit.py](../../src/autoagent/core/executor/unit.py)。
- Retry heap deadline 与 CallTrace 的就绪时间使用同域整数纳秒。保留到期顺序、零 Backoff 语义及迟到后的 queue age。Checkpoint 保留公开相对时间与秒数预算，按 `max(0, load_wall - saved_wall)` 恢复。测试覆盖墙钟前跳、回拨和已具备资格的队列年龄，恢复过程没有从 Attempt budget 扣除停驻时间。Event 绝对 timestamp 和 Checkpoint wall time 继续采用 `time_ns`。见 [runtime.py](../../src/autoagent/core/runtime/runtime.py)、[checkpoint.py](../../src/autoagent/core/runtime/checkpoint.py) 和 [_event_recording.py](../../src/autoagent/core/_event_recording.py)。

Checkpoint 公开结构及版本、事件交付及数据所有权沿用既有契约。修改范围为 Core 源码、测试、性能证据及 Core-only CI。

## 本地验证

环境为 Linux 7.0.0-44-generic x86_64、CPython 3.12.16、uv 0.13.12。新确定性用例共 11 个。C1 原用例保留并验证确定性停驻累计，C2/C3 原用例及其结果和副作用断言保留。见 [定向回归测试](../../tests/test_timing_correctness.py)。

```bash
p=packages/autoagent-core
opts=(-q -p no:cacheprovider -W error::RuntimeWarning)
uv sync --offline --locked --all-packages
uv run --offline --locked --no-sync pytest "${opts[@]}" "$p/tests/"test_{timing_correctness,policy,stream,checkpoint,execution,events,suspension,subworkflow}.py
uv run --offline --locked --no-sync pytest "${opts[@]}" "$p/tests"
uv run --offline --locked --no-sync pytest "${opts[@]}"
uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio pytest "${opts[@]}" "$p/tests"
uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio --with 'pydantic>=2.11,<3' pytest "${opts[@]}" "$p/tests"
uv run --offline --locked --no-sync ruff check .
uv run --offline --locked --no-sync ruff format --check "$p/src" "$p/tests" "$p/benchmarks/core-timing-correctness"
uv build --offline --package autoagent-core --out-dir "$(mktemp -d)"
git diff --check
```

| 项目 | 结果 |
| --- | --- |
| 定向 Timing、执行及恢复 | 352 通过 |
| Core 全量 / Workspace 全量 | 各 837 通过 |
| Core isolated，无 Pydantic | 832 通过，5 个可选类型测试跳过 |
| Core isolated，含 Pydantic | 837 通过 |
| Lint、相关 Python 格式、diff | 通过 |
| Core Build | sdist 和 wheel 生成成功 |

## 三平台 CI

实际三平台通过的运行基于提交 `a7675c9a847e1bba75903a5db74682264e06ead9`，其生产及测试源码与实现提交 `98a418d` 完全一致。通过 `gh api repos/lilislight/autoagent-next/actions/jobs/<job>/logs` 核对全部 Job 原始日志。见 [三平台 Core CI](https://github.com/lilislight/autoagent-next/actions/runs/49268577662)。

| Runner | Python | Core 全量 | 定向重复及诊断 |
| --- | --- | --- | --- |
| Ubuntu x86_64 | 3.12.16 | 837 通过 | 两种时钟均为 CLOCK_MONOTONIC，报告分辨率 1 ns。[Job](https://github.com/lilislight/autoagent-next/actions/runs/49268577662/job/151580619993) |
| macOS 15.8.3 Intel | 3.12.10 | 837 通过 | 两种时钟均为 mach_absolute_time，报告分辨率 1 ns。[Job](https://github.com/lilislight/autoagent-next/actions/runs/49268577662/job/151580620506) |
| Windows Server 2025 AMD64 | 3.12.10 | 837 通过 | 五轮各 17 通过，零失败。GetTickCount64 报告分辨率 15.625 ms，QueryPerformanceCounter 为 100 ns。[Job](https://github.com/lilislight/autoagent-next/actions/runs/49268577662/job/151580620538) |

最初两次运行的 `macos-latest` Job 持续排队，Linux 和 Windows 已完成。矩阵随后使用 GitHub 提供的标准 `macos-15-intel` runner，保留三平台及相同测试命令。此次 macOS 验证结果适用于 Intel runner。见 [首次运行](https://github.com/lilislight/autoagent-next/actions/runs/49267160419)、[第二次运行](https://github.com/lilislight/autoagent-next/actions/runs/49268312843) 和 [GitHub runner 标签](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)。

## 性能对照

同一台 Linux x86_64 主机（Intel Core i5-1135G7、CPython 3.12.16、uv 0.13.12）运行相同脚本。每个用例预热 1 次，保留 9 个样本。第一组按基线、候选顺序运行，第二组固定 CPU 1 并反转顺序。测量前核对 Core 实际导入路径。两组的全部业务输出检查及 Event 类型计数在基线和候选之间一致。原始结果和配置见 [衡量脚本](../../benchmarks/core-timing-correctness/run_timing.py)、[首轮基线](../../benchmarks/core-timing-correctness/baseline-73909bf.json)、[首轮候选](../../benchmarks/core-timing-correctness/candidate-98a418d.json)、[固定核基线](../../benchmarks/core-timing-correctness/baseline-73909bf-pinned-cpu1.json) 和 [固定核候选](../../benchmarks/core-timing-correctness/candidate-98a418d-pinned-cpu1.json)。

固定核复测的中位数，单位为 µs。其他 Event 级别及原始样本见 JSON。

| 工作负载 | Off，基线 → 候选 | Standard，基线 → 候选 |
| --- | ---: | ---: |
| Chain，150 节点 | 4799 → 4882（+1.7%） | 8901 → 9047（+1.6%） |
| Map，1000 Units | 829 → 845（+1.9%） | 6279 → 6325（+0.7%） |
| Stream，20000 Chunks | 14362 → 14433（+0.5%） | 15452 → 15534（+0.5%） |
| 带 Timeout 的 Stream，20000 Chunks | 16552 → 18823（+13.7%） | 17972 → 19829（+10.3%） |
| 带 Timeout 的 Map Retry，32 Units 各重试一次，1 ms Backoff | 1959 → 2403（+22.7%） | 2523 → 2855（+13.2%） |
| 原生 Checkpoint capture，500 个已挂起 Map Units | 308 → 302（−1.9%） | 302 → 303（+0.4%） |
| 原生 Checkpoint unload | 29.1 → 28.3（−2.9%） | 29.0 → 28.5（−1.6%） |
| 原生 Checkpoint load | 869 → 874（+0.5%） | 931 → 919（−1.3%） |

固定核复测中，无 Timeout 策略的三类工作负载在各级别变化为 +0.1% 至 +4.6%，首轮为 −3.2% 至 +4.3%。带 Timeout 的 Stream 在两轮各级别均变慢，固定核增加 10.3% 至 13.7%，与新增的逐次拉取期限检查一致。带 Timeout 的短 Backoff Retry 固定核增加 13.2% 至 23.3%，该端到端数据包含实际等待及期限校验，未拆分 timer 成本。固定核原生 Checkpoint 三步变化在 −2.9% 至 +0.5% 之间。这些测量为单机微基准，涵盖原生转换和恢复，未测历史 JSON 编码成本及其他平台的性能。

复现脚本接受 `--revision` 和 `--output`。用 `git archive 73909bf packages/autoagent-core/src` 提取基线并将其 `src` 置于 `PYTHONPATH`，候选用工作区 Core 源码。通过 `uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/core-timing-correctness/run_timing.py` 运行。固定核组在 uv 前使用 `taskset -c 1`，两组均使用默认 9 次样本。

## Review 补丁 · 已到期 Stream 的异步清理

基线为 `c83ee3d48c9acf7fb03353e2599cd8ccf3d558ea`，修复及 CI 提交为 `097aaa10ba245cd2cc8ad06a341e6d9260dfadff`。

使用完整 Core Workflow 复现。设置 10 ms Attempt Timeout，让同步 Reducer 在 `add` 中阻塞 20 ms，异步迭代器的 `aclose()` 等待 30 ms。基线 Invocation 以 `UnitTimeoutError` 失败且没有输出，清理只记录 `close started`。修复后仍以 `UnitTimeoutError` 失败且没有输出，清理记录 `close started`、`close completed`。

确定性回归使用受控时钟和事件，在 pull 已排队超时取消、同步 `add` 耗尽预算、同步 `finish` 返回迟到结果三个场景下，验证必要的清理均完成，迟到结果和 Output Binding 均未提交。另有一个对照先进入异步清理，再耗尽预算，验证现有 timer 仍能触发 Timeout。相同的四个用例在基线为 3 个失败和 1 个通过，在候选均通过。单独保留唤醒句柄的取消并去掉 `reschedule(None)` 的临时对照也验证了 pull 场景会重现中断。见 [定向测试](../../tests/test_timing_correctness.py)。

进入异步 Stream 清理时，若实际期限已到，取消 Core 的待执行唤醒和已排队但尚未发出的 Timeout 取消。已发出的取消由原 `asyncio.Timeout` 上下文处理。迭代器仍由原任务直接关闭，native cancellation 仍走现有路径。Attempt 预算、迟到结果判定、异常分类和 Retry 沿用原逻辑。见 [_timing.py](../../src/autoagent/core/_timing.py) 和 [unit.py](../../src/autoagent/core/executor/unit.py)。

| 验证 | 实际结果 |
| --- | --- |
| Timing 文件 | 15 项通过 |
| Timing、Stream、Policy、Execution、Suspension、Checkpoint、SubWorkflow、Runtime Event、User Event | 412 项通过 |
| 本地 Core 全量、Workspace 全量 | 各 841 项通过 |
| Ruff、Core Python 格式、diff 检查 | 通过 |
| Linux、macOS Intel、Windows Core CI | 各 841 项通过 |
| Windows 五轮定向 | 每轮 21 项通过，零失败 |

各平台已核对实际 Job 日志。见 [三平台运行](https://github.com/lilislight/autoagent-next/actions/runs/49274494698)、[Linux](https://github.com/lilislight/autoagent-next/actions/runs/49274494698/job/151600972475)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/49274494698/job/151600972816) 和 [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49274494698/job/151600972866)。

本地使用 `uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning`，分别选择上述文件、Core 测试目录及 Workspace。此次补丁以正确性验证为范围，性能数据沿用前次报告，未重跑基准。

## Review R1 · 统一保护 Stream 的异步清理入口

基线为 `4d43d3da6424374c04b48e90cfecbde194fb323c`，修复及验证提交为 `39592d1a81343cd89e3eaf6c136bd18272443a36`。

在基线使用完整 Core Workflow 复现。Attempt Timeout 为 10 ms，异步迭代器的同步 `__aiter__()` 阻塞 20 ms 后抛出 `ValueError`，`aclose()` 需要等待 30 ms。修复前后 Invocation 均以 `UnitTimeoutError` 失败且无输出。修复前只记录 `init` 和 `close started`，修复后额外记录 `close completed`。另用仅匹配 `UnitTimeoutError` 的 RetryPolicy 验证，第一次 Attempt 的清理完成后才开始第二次 Entry，最终输出为 7。

`_invoke()` 的初始化异常、初始化取消、未声明返回值处置，以及 `_reduce()` 的结束处理，均进入同一个 `_close_stream()`。现有 `stop_timeout_if_due()` 统一在实际调用 `aclose()` 之前执行，撤销已到期 Attempt 尚未发出的 Core 超时取消。同步 `close()` 仍按既有协议选择。清理开始时若期限未到，原 Timeout 仍可触发。沿用原任务与资源所有权，外部取消仍按原路径传播。见 [unit.py](../../src/autoagent/core/executor/unit.py)。

新增 4 个完整 Workflow 回归。在基线为 3 个预期失败和 1 个通过。初始化业务异常触发超时且清理中断，初始化协议错误和未声明的异步生成器返回值也会因清理被打断而被误报为超时。修复后，三种已到期的清理都完成，后两者恢复为 `operator_contract / ContractError`。外部取消对照保持原生 `CancelledError` 及 Invocation 的 cancelled 状态。保留原 C1–C3 测试、尚未到期的异步清理对照，以及同步与双协议流选择测试。见 [Timing 回归](../../tests/test_timing_correctness.py) 和 [Executor 回归](../../tests/test_correctness_executor.py)。

| 验证 | 实际结果 |
| --- | --- |
| Timing 文件 | 19 项通过 |
| Timing、Stream、Executor、Policy、Execution、Event、Suspension、Checkpoint、SubWorkflow 定向回归 | 442 项通过 |
| 本地 Core 全量、Workspace 全量 | 各 845 项通过 |
| Ruff、Core Python 格式、diff 检查 | 通过 |
| Linux、macOS Intel、Windows Core CI | 各 845 项通过 |
| Windows 五轮定向 | 每轮 25 项通过，零失败 |

本地运行参数仍为 `uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning`。已核对实际 Job 日志。见 [三平台运行](https://github.com/lilislight/autoagent-next/actions/runs/49277907860)、[Linux](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822361)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822994) 和 [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822925)。本轮保留原有性能证据，未重跑基准。
