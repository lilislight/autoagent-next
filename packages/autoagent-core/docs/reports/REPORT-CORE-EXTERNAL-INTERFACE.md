# Core External Interface Simplification 实现与验证

## 1. 基线与范围

本次按照 DEC-038 实现公开原生数据边界，交付待 Review。需求提交 `728febe55853bc23595ccb653a2343b85bac6093`，其生产源码树 `74e915a661b8d49068db6dc1bf6935be16dd42e0` 与指定 main 基线相同。实现提交 `44651b09c791acb8ead9838cf2a06140c28eaa78`，生产源码树 `ec05c7d30edd9eec011702876da0b17705e85dca`。候选原始基准使用暂存前生产补丁的 Git blob ID `d1bc8f290313157269120fd36192443fe9b99ec3` 标记，提交前已核对补丁一致。 [维护需求](../requirements/CORE-EXTERNAL-INTERFACE.md) · [DESIGN](../DESIGN.md) · [DEC-038](../DECISIONS.md)

## 2. 实现

- `checkpoint()` 直接返回带 `version=1` 的 `dict`；`load()` 和 `from_checkpoint()` 校验结构及引用后重建 RuntimeState。字典以 Node ID 和 Scope 组成的元组为复合键，复用公开 `LoopIteration` 和 `ErrorInfo`。未设置的 Invocation Input 或单 Unit 输入用字段缺席表达。Map 维护显式总长度和有值的槽位索引，已完成的 `None` 作为真实槽值保留；Map 聚合所需的 list 子类及其内容以原引用恢复。私有 Occurrence、Unit、WaitingSegment、边界与计时状态在提取时投影，在恢复时重建。 [Checkpoint 实现](../../src/autoagent/core/runtime/checkpoint.py)
- Core 通过引用交付业务对象，含请求、响应、输入、Context 值及输出等。支持循环、共享及不可序列化业务值；结构校验只检查 Core 自己的字段与一致性。框架只在转换及重建可写状态时进行必要结构分离。调用方需在继续执行前自行处理需长期保存的 Checkpoint，外部持有的原生 Checkpoint 可以继续拥有业务对象，即使 Invocation 已卸载。`CheckpointError` 表示非法结构、身份冲突或重建失败；Invocation 仍以稳定停驻点、同对象加载原子提交和原有管理准入为准。 [Invocation 实现](../../src/autoagent/core/runtime/runtime.py) · [恢复回归](../../tests/test_checkpoint.py)
- 构造、Load、from_checkpoint 采用独立 `runtime_event_handler`、`user_event_handler` 和默认 `standard` 的 `runtime_event_level`。未绑定的类别保持关闭，Level 在未绑定 Runtime Handler 时忽略。支持函数、绑定方法、Callable 对象及 partial；同步交付、Level 内容、重入、错误隔离、两类序号及保存的 Timing 沿用原语义。原 Mapper Context 的 Handler kind 以 `UserEventHandlerKind` 导出，`UserEventHandler` 表示交付 Callable。 [Runtime Event](../../src/autoagent/core/events.py) · [User Event](../../src/autoagent/core/user_events.py)
- Event 直接交付公开对象。Runtime Event 的公开 `has_data` 区分缺失与显式 `None`，关闭数据的 Event 对外读取 `data` 为 `None`。Runtime payload 中入边、路由 Resolution 和 Loop boundary 转为具名原生字典，保留 Edge、Scope、Activation 和失败等事实。两个同步日志函数保留原默认 Logger、INFO、外部可选 Logger/级别及 structured `extra`。Codec、事件编解码、复合 Sink 与类式日志接口已移除，旧 JSON 由新加载入口明确拒绝。 [Recorder](../../src/autoagent/core/_event_recording.py) · [日志示例](../../examples/logging_events.py)

Workflow、Compiler、Scheduler、Executor 的执行代码保持原样。当前分支的 workspace 只有 Core。扫描现有开发分支引用时，发现 `agent-rebuild` 的 `packages/autoagent-agent/examples/file_tools_core_workflow.py:277` 仍传入旧 Sink 参数，采用本版 Core 时需迁移；已扫描的 `host` Python 源码没有匹配的旧调用。这两个分支未纳入本轮改动或功能验证。

## 3. 验证结果

旧 Codec 专属用例退役。业务值身份、缺失数据和 `None`、失败回滚、时钟、重入、原有执行顺序与恢复场景仍有测试。原跨进程试验由测试进程用标准库 `pickle` 搬运自己的可信 fixture，再将公开原生结构交给 `from_checkpoint()`。Core 和 wheel 不包含这段测试搬运逻辑。 [Checkpoint 回归](../../tests/test_checkpoint.py) · [跨进程 Loop 回归](../../tests/test_correctness_scheduler.py) · [Runtime Event 回归](../../tests/test_events.py) · [User Event 回归](../../tests/test_user_events.py) · [日志回归](../../tests/test_logging_events.py)

CPython 3.12.16、uv 0.13.12、Linux 7.0.0-44-generic x86-64。命令从仓库根执行。所有 `pytest` 运行均附 `-q -p no:cacheprovider -W error::RuntimeWarning`。

| 命令或范围 | 结果 |
| --- | --- |
| `uv sync --offline --locked --all-packages` | 通过 |
| `uv run --offline --locked --no-sync pytest` 定向 `test_{checkpoint,events,user_events,logging_events,correctness_scheduler,correctness_runtime,subworkflow,stream,native_data_model,retention}.py` | 354 passed |
| `uv run --offline --locked --no-sync pytest packages/autoagent-core/tests` | 796 passed |
| `uv run --offline --locked --no-sync pytest` | 796 passed |
| `uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests` | 791 passed、5 skipped（可选 Pydantic） |
| 同一隔离命令，在 `pytest` 前加 `--with 'pydantic>=2.11,<3'` | 796 passed |
| `uv run --offline --locked --no-sync ruff check .` | 通过 |
| `uv run --offline --locked --no-sync ruff format --check` 指定改动文件 | 通过 |
| `uv run --offline --locked --no-sync ruff format --check .` | 既有 9 个 Markdown 文件的代码块格式差异，涉及 DESIGN、五份需求及本维护需求、两份历史评审。 |
| `git diff --check` / `git diff --cached --check` | 通过 |
| `uv build --offline --package autoagent-core --out-dir <临时目录>` | sdist、wheel 构建成功；wheel 含 `py.typed`，旧 Codec 模块不在其中 |
| `uv run --offline --locked --no-sync python packages/autoagent-core/examples/logging_events.py` | 两类日志正常，结果为 42 |

## 4. 性能对照

固定 `PYTHONHASHSEED=1`，用 `git archive 728febe packages/autoagent-core` 提取基线原脚本和源码，并通过 `PYTHONPATH` 选定各侧源码。同机使用既有 v2 执行负载（1 次预热、5 次计时）、User Event 矩阵 `--quick`（1 次预热、7 次计时）、Checkpoint Map（1 次预热、7 次计时，Map 并发 16）。v2 共 33 组，User Event 矩阵共 24 组，两侧业务摘要、输出断言及 Runtime/User Event 分类计数一致。v2 的 2,000 轮驻存用例两个版本释放后均为 0 个历史对象，跟踪驻存均为 176,766 B。 [执行脚本](../../benchmarks/core-simplification/run_simplification_bench_v2.py) · [User Event 脚本](../../benchmarks/phase4.3-user-event/run_user_events.py) · [原始数据](../../benchmarks/core-external-interface/)

代表用例的中位耗时单位为 ms。

| 工作负载 | 基线 | 候选 | 变动 |
| --- | ---: | ---: | ---: |
| Chain 2k，Off | 63.88 | 63.75 | −0.2% |
| Chain 2k，Basic | 90.85 | 94.85 | +4.4% |
| Chain 2k，Standard | 113.67 | 117.35 | +3.2% |
| Chain 2k，Full | 112.80 | 117.40 | +4.1% |
| Map 10k，Standard | 61.94 | 63.58 | +2.6% |
| Map 10k，User | 50.05 | 49.72 | −0.7% |
| Stream 1k Chunk，User | 4.596 | 4.653 | +1.3% |
| Stream dict 100k，Off | 82.24 | 82.21 | <0.1% |
| Loop 2k，Off | 170.63 | 170.80 | +0.1% |

Chain 的 Runtime Event 开启档位有小幅耗时增加，包含把调度事实投影为公开原生结构的成本。测试未对投影做独立剖析。低于 1 ms 的 `--quick` 用例采用绝对值和原始样本解读，不据百分比外推。生产执行 Off 的代表负载没有出现同等级的系统偏移。

Checkpoint 表中基线时间含历史 JSON，候选时间均为原生接口。单位为 ms，`tracemalloc` 峰值单位为 B。

| Map 规格 | Capture（基线 / 候选） | Load（基线 / 候选） | Unload（基线 / 候选） | 峰值（基线 / 候选） |
| --- | ---: | ---: | ---: | ---: |
| 100 × 256 B | 1.197 / 0.067 | 1.797 / 0.177 | 0.0163 / 0.0097 | 509,803 / 156,589 |
| 5,000 × 1,024 B | 94.602 / 3.310 | 118.861 / 8.500 | 0.925 / 0.424 | 37,572,367 / 11,046,589 |

另在归档基线的公开 Capture/Load 内单独计时旧编解码入口，各 7 次，100 Unit 的编码/解码中位为 1.144/1.627 ms，5,000 Unit 为 93.709/112.429 ms。旧 JSON 分别为 59,894 B 和 8,112,296 B；候选未预编码，不能按同一字节量比较。新方案测量终点是原生结构，不包含外部持久化开销。卸载后 benchmark 仍持有待恢复的 Checkpoint；5,000 Unit 的跟踪驻存为 8,115,986/9,264,453 B（基线/候选），候选保留原始业务对象及原生结构，独立的卸载测试验证了放弃外部引用后业务对象可释放。 [Checkpoint 脚本](../../benchmarks/phase4.4-stable-checkpoint/run_checkpoint.py) · [旧编解码拆分样本](../../benchmarks/core-external-interface/checkpoint-baseline-codec-breakdown.json)

复跑方式为 `uv run --offline --locked --no-sync python <脚本> ...`。v2 用 `--label`、`--sha`、`--src-tree`、`--repeats 5` 和 `--output`。User Event 矩阵在归档基线运行 `user-event-simplification/run_comparison.py`、候选运行 `phase4.3-user-event/run_user_events.py`，参数为 `--quick --repeats 7 --source-tree <ID> --output <文件>`。Checkpoint 两侧使用对应版本的 `phase4.4-stable-checkpoint/run_checkpoint.py` 及 `--repeats 7 --source-tree <ID> --output <文件>`；旧成本拆分在隔离基线进程里用 `perf_counter_ns` 包住归档脚本调用的旧编解码入口。其他迁移后的历史 benchmark 未全部重新计时，历史原始结果保留。

另对 Phase 4.2 Runtime 矩阵及其两个 profile 入口、Phase 5 SubWorkflow 组合 benchmark 做了缩小参数的冒烟，均完成。Phase 4.3.2 历史 benchmark 的 `structured_chain_2k/off` 对 `StepRecord` 的输出断言在归档基线和候选上均失败；保留旧工作负载与其预期，未把这个用例纳入本次性能结论。 [Phase 4.3.2 脚本](../../benchmarks/phase4.3.2-live-context-patch/run_phase432_bench.py)
