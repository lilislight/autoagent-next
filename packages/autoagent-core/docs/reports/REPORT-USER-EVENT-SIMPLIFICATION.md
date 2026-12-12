# User Event Simplification 实现与验证

## 1. 基线与交付

在 `core-simplification` 实现 DEC-037。需求提交为 `1f81f7dd46a97576a91ff556a8fea6a35c47d883`，基线生产源码树为 `5bf9bb9b298e30db39e9fcfa7d454edab0098d16`。实现提交为 `518fed6b87d0405e9ad32ede22ea091690a1c5af`，对应生产源码树 `74e915a661b8d49068db6dc1bf6935be16dd42e0`。本报告待 Review。 [维护需求](../requirements/USER-EVENT-SIMPLIFICATION.md) · [DESIGN §12.3](../DESIGN.md#123-user-event) · [DEC-037](../DECISIONS.md#dec-037--user-event-仅表达开发者自定义业务事件)

## 2. 公开契约与变更范围

- `UserEventSpec` 仅含 `type`、`data`。`UserEvent` 仅含 `invocation_id`、`sequence`、`timestamp`、`type`、`data`。两者仍为 frozen、slotted dataclass。旧 `kind`、`payload` 和执行来源字段已移除。开发者可自行选择 `type`，将任何原生值（包括 `None`）用作 `data`，或显式放入所需的 Scope、Unit、挂起 ID 等信息。交付保留原始 `data` 引用。 [公开类型](../../src/autoagent/core/user_events.py)
- Recorder 仍按相同规则构造完整 `UserEventContext`，同步调用 Mapper、校验非空类型及隔离异常。字符串子类按其原始内容转为 `str`，保留非空内容两端的空白。User Event 在生成时递增独立序号，交付失败也消耗该序号，跳过或无效 Spec 则不推进。`timestamp` 仍为 Unix epoch 微秒。LoggingEventSink 输出五个字段，并保留 structured `user_event` 对象。 [Recorder](../../src/autoagent/core/_user_event_recording.py) · [LoggingEventSink](../../src/autoagent/core/events.py)
- JSON 沿用 Core Codec 和版本 1 的 `user-event` envelope，内部记录收敛为五字段。`LoopIteration`、`ErrorInfo` 保留在该 envelope 的类型表中，支持与原生和自定义注册值一样显式写入 `data`。读入校验拒绝字段数量不符、头部标量类型不符、空白消息类型和旧布局。验证了未注册类型在序列化时报错，以及旧 `UserEvent` JSON 无法按新格式读取。 [序列化回归](../../tests/test_serialization.py)
- 生产改动限于公开 User Event 类型、其 Recorder 及 LoggingEventSink 的 User Event 分支。六种触发位置和 Mapper Context、Runtime Event、Checkpoint、调度及执行控制沿用现有实现。日志示例使用 `UserEventSpec(type=..., data=...)`。 [日志示例](../../examples/logging_events.py)

## 3. 回归覆盖

| 行为 | 证据 |
| --- | --- |
| Map、Stream、Retry | 按 Mapper Context 断言 Unit Index、Attempt、Segment 和实际 Chunk/Call 输出。流关闭回归将 Attempt 显式写入 `data`，校验重试期间的真实 Chunk。 |
| Loop 与 SubWorkflow | Mapper 显式输出 Scope、Node ID 及值，核对每轮作用域、嵌套前缀及手工展开图等价；实际 Mapper 生成的 Scope 通过 JSON 往返。 |
| Suspend、Respond、Continuation | Mapper Context 保持挂起 ID、原 Call/续体身份及 Segment。用户 Sink 通过 Mapper 显式提供的 ID 响应；Runtime Sink 抢先响应时，User Event 仍可先交付 responded，再交付 prompt。批量响应校验、接受顺序及重入异常行为保留。 |
| 失败、取消和原生对象 | 核对真实 Node 失败及 FailurePolicy 下的输出，保留 ErrorInfo 身份。关闭开关、无 Mapper、返回 `None`、无效 Spec、Mapper/Sink 抛错、取消与超时均覆盖。原生可变对象和代理对象按同一引用交付。 |
| Checkpoint 与 Sequence | 保留不同 Sink/开关切换后的 Runtime/User 序号高水位；恢复后的 Mapper Context 断言原挂起 ID、续体和 Segment。既有稳定状态及跨进程 Checkpoint 回归通过。 |
| 公开结构与日志 | 冻结、slots、关键字构造、精确字段集合、独立时间与序号；日志保留 structured 对象并校验五字段文本。 |

执行身份断言已迁移至 Context 或由应用显式提供的 `data`，同期核对事件交付顺序和值。 [User Event 回归](../../tests/test_user_events.py) · [Checkpoint 回归](../../tests/test_checkpoint.py) · [日志回归](../../tests/test_logging_events.py) · [SubWorkflow 回归](../../tests/test_subworkflow.py) · [Stream 回归](../../tests/test_stream.py)

## 4. 功能验证

环境为 CPython 3.12.16、uv 0.13.12、Linux x86-64。下列 `pytest` 调用均附 `-q -p no:cacheprovider -W error::RuntimeWarning`，从仓库根运行。

| 命令或范围 | 结果 |
| --- | --- |
| `uv sync --offline --locked --all-packages` | 通过 |
| `uv run --offline --locked --no-sync pytest` 定向 `test_user_events`、`test_serialization`、`test_checkpoint`、`test_logging_events`、`test_subworkflow`、`test_events`、`test_contract`、`test_native_data_model`、`test_stream`、`test_correctness_runtime` | 337 passed |
| `uv run --offline --locked --no-sync pytest packages/autoagent-core/tests` | 819 passed |
| `uv run --offline --locked --no-sync pytest` | 819 passed |
| `uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests` | 814 passed、5 skipped（可选 Pydantic） |
| 同一隔离命令，在 `pytest` 前加 `--with 'pydantic>=2.11,<3'` | 819 passed |
| `uv run --offline --locked --no-sync ruff check .` | 通过 |
| `uv run --offline --locked --no-sync ruff format --check` 指定本次 Python 文件 | 通过 |
| `uv run --offline --locked --no-sync ruff format --check .` | 既有 8 个 Markdown 的代码块格式差异，包括本需求、DESIGN、Phase 4.2/4.3.1/4.4/5 和两份历史 review。保留原文。 |
| `git diff --check` | 通过 |
| `uv build --offline --package autoagent-core --out-dir <临时目录>` | sdist 和通用 wheel 构建成功 |
| `uv run --offline --locked --no-sync python packages/autoagent-core/examples/logging_events.py` | 输出 42；Runtime 日志正常，User 日志包含 `type=result.ready data={'result': 42}` |

## 5. 性能对照

改动位于每条 User Event 的同步生成路径，因此做定向对照。新脚本复用 Phase 4.3 的负载和结果断言，按 Mapper 写入的业务类型计数。两版都使用相同脚本、`PYTHONHASHSEED=1` 和同一台机器。每组预热 1 次，计时 7 次，另取 `tracemalloc` 样本。完整矩阵为链（2,000 节点）、Map（50,000 Unit 并发 16）、Stream（100,000 Chunk）及 16 MiB 大对象，分别运行 Off、User、Runtime Standard、Both。两版的 24 组输出校验及 Runtime/User Event 分类计数均相同。 [对照脚本](../../benchmarks/user-event-simplification/run_comparison.py) · [历史工作负载](../../benchmarks/phase4.3-user-event/run_user_events.py)

首轮代表样本的中位耗时（ms）。

| 工作负载 | 基线 | 候选 | 变动 | Runtime / User Event |
| --- | ---: | ---: | ---: | ---: |
| 同步链，User | 78.32 | 77.91 | −0.5% | 0 / 2,000 |
| Map，Off | 37.32 | 37.63 | +0.8% | 0 / 0 |
| Map，User | 286.63 | 243.08 | −15.2% | 0 / 50,001 |
| Map，Both | 563.96 | 523.49 | −7.2% | 100,005 / 50,001 |
| Stream Chunk，Off | 72.71 | 71.75 | −1.3% | 0 / 0 |
| Stream Chunk，User | 511.55 | 436.10 | −14.7% | 0 / 100,002 |
| Stream Chunk，Both | 517.47 | 438.35 | −15.3% | 7 / 100,002 |

计数 Sink 在回调结束后释放每条 Event。首轮 Map/User 的跟踪峰值从 848,441 B 到 848,281 B，Stream Chunk/User 从 28,477 B 到 28,317 B，两个用例回收后驻存均为 592 B。该测试衡量同步交付路径，不涵盖业务 Sink 长期保留所有 Event 的内存分布。

反序复测的 24 组输出及两类 Event 计数仍一致。仅开启 User Event 时，Map 中位耗时从 285.70 ms 到 246.14 ms（−13.9%），Stream Chunk 从 524.31 ms 到 452.30 ms（−13.7%）。Map 和 Stream Chunk 的跟踪峰值也与首轮一致。

完整矩阵中，16 MiB 字符串的 Off 用例两轮分别为 0.968/1.104 ms 和 0.870/1.075 ms（基线/候选），两轮首次计时均超过 5 ms。保留相同 Workflow 和 Mapper 配置，将该用例单独在新进程交错测量，每版 4 次独立进程，每个进程预热 8 次、计时 41 次。各进程中位数再取中位后分别为 0.854/0.855 ms，完整矩阵中的差异未在独立对照中复现。该对照可以复核 Off 路径，无法确定完整矩阵中首个样本变慢的具体原因。 [独立对照脚本](../../benchmarks/user-event-simplification/run_large_output_control.py) · [独立对照样本](../../benchmarks/user-event-simplification/large-output-off-control.jsonl)

复跑时从对应源码树加载 Core，传入该树 ID 以记录基线。以下为候选命令；基线使用 `git archive 1f81f7d packages/autoagent-core/src` 解包后的 `src`，以对应 `PYTHONPATH`、源码树和输出路径运行同一脚本。

```sh
PYTHONHASHSEED=1 PYTHONPATH=packages/autoagent-core/src \
  uv run --offline --locked --no-sync python \
  packages/autoagent-core/benchmarks/user-event-simplification/run_comparison.py \
  --source-tree 74e915a661b8d49068db6dc1bf6935be16dd42e0 --repeats 7 \
  --output /tmp/user-event-simplification.json
```

原始样本保存在新目录。历史基准脚本和测量保留其原始 API，例如 Phase 4.3 和 4.3.3 的旧计数 Sink 直接读 `event.phase`，须配合原源码使用。 [原始测量](../../benchmarks/user-event-simplification/)
