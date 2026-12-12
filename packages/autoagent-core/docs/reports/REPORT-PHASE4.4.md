# Phase 4.4 实现报告

## 实现与公开接口

- 开发基线为 `d3a8b36557b54cb041fcf38ea626848d34277fca`，Core 源码树为 `cd63a6eae8f82cf5bead0d1ee100e2b08111a280`。本报告验证的候选源码树为 `f1010105510569f769f63dd90ee07ec70bb3404a`。阶段契约见 [Phase 4.4 需求](../requirements/PHASE4.4.md)。
- `Invocation.checkpoint(*, codec=None) -> str` 生成独立的 JSON 字符串。`unload()` 释放驻存状态，结束旧观察流。`load(data, *, workflow=None, event_sink=None, codec=None)` 恢复同一对象，`Invocation.from_checkpoint(workflow, data, *, event_sink=None, codec=None)` 构建新的驻存对象。两种加载都将运行交还给调用方。原对象可复用已绑定的 IR，Sink 由调用方在加载时重新提供。
- `Workflow.version` 与 `WorkflowIR.version` 使用非空字符串，默认 `"1"`。Checkpoint 校验 Workflow ID、Version 与必要记录引用。同对象加载额外校验 Invocation ID 及绑定的 Workflow 身份。`SerializationError` 表示编码、记录或兼容性错误，非法状态管理使用 `InvocationControlError`。
- 默认 `Codec` 提供 `dumps`、`loads` 和按精确 Python 类型及稳定 `type_id` 的双向注册。JSON 记录包含独立的格式版本与记录种类，类型标记对用户字典做转义。默认业务值采用值语义。日期时间支持朴素时间、固定偏移及本机具有相容时区信息的 `ZoneInfo`。Runtime Event 和 User Event 均提供按需 `to_json`、`from_json`，保留缺失 data 与 `None` 的差别。调用示例见 [checkpoint_workflow.py](../../examples/checkpoint_workflow.py)。

## 状态与时间

Checkpoint 直接从稳定 `RuntimeState` 提取。持久字段包括 ready/runnable 顺序、Occurrence 和 Scope、仍有消费者的输出、固定 mapped input、Map 槽位、原子接受的响应、Retry 期限和执行预算、已确认的出口与错误。Load 由 Resolution、Activation 等事实重建依赖计数、消费者计数及 Scope 索引。同步响应结算、边界交付及编解码设置对象级准入约束。失败的解码和重建在发布前结束。

挂起来源与后续 Segment 编号由执行进度保存。Runtime Event 和 User Event 分别恢复自己的序号，变更采集配置后仅记录新事实。完整时间依据缺失的字段为空。Checkpoint 至 Load 以非负墙钟差估算，已具备准入资格的等候纳入 queue，Attempt Timeout 保留原预算；重新 Drive 前把 Retry 期限换算到实际 owning loop 的单调时钟。已过期 Retry 保留原期限次序。

## 功能验证

所有测试将 `RuntimeWarning` 视为错误。新增 28 个验收用例，涵盖 JSON 往返与异常、稳定和非法管理状态、同对象及两进程文件加载、弱引用释放和 Watch 结束、编解码与 Event 回调重入、分支 Join、Live Context、并行 Map、Stream、嵌套 Loop、失败策略、部分和已接受响应、采集配置切换、Retry 与 Timeout。

| 检查 | 结果 |
| --- | --- |
| 工作区 pytest | 697 passed |
| Core 包 pytest | 697 passed |
| Core 隔离环境，无 Pydantic | 692 passed，5 个 Pydantic 用例按预期跳过 |
| Core 隔离环境，含 Pydantic | 697 passed |
| Ruff lint、Core Python 范围格式与 Git diff check | 通过 |
| Core sdist 和 wheel | 构建成功 |
| Checkpoint 示例 | 输出 `42` |
| 全仓 Ruff format | 提示六份未修改 Markdown 中的历史代码块，包含 Phase 4.4 已提交需求中的 Codec 示例 |

在仓库根执行的验证命令如下。Core 单包测试使用工作区命令并指定 `packages/autoagent-core/tests`。

```sh
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio --with pydantic pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --offline --locked --no-sync ruff check --no-cache .
uv run --offline --locked --no-sync ruff format --check --no-cache .
uv run --offline --locked --no-sync ruff format --check --no-cache packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/examples packages/autoagent-core/benchmarks/phase4.4-stable-checkpoint
uv build --offline --package autoagent-core --out-dir /tmp/autoagent-phase44-build
uv run --offline --locked --no-sync python packages/autoagent-core/examples/checkpoint_workflow.py
git diff --check
```

## 性能与驻存

同一台 Linux x86-64、4 个逻辑 CPU 的 Intel i5-1135G7 环境，Python 3.12.16、uv 0.13.12。复用 [Core Simplification v2 runner](../../benchmarks/core-simplification/run_simplification_bench_v2.py)，基线源码以 `git archive` 提取并由 `PYTHONPATH` 指向该源码，候选使用工作区。基线和候选顺序执行，各负载预热一次、计时五次，业务摘要与驻存另行验证。33 项负载的业务摘要及两类 Event 数量均相同。

普通执行的逐负载耗时变化中位数为 **−0.38%**。其中 Off 的 17 项中位数为 **+0.19%**，Basic、Standard、Full 各为 −0.85%、+0.03%、−0.38%。最大正向变化是 Full 的 32 路 Fanout，1.52 → 1.61 ms（+5.53%）。全组峰值 RSS 为 142.11 → 142.02 MiB，2,000 次驻存检查均无已消费对象残留。结果来自单机单轮顺序比较，微小正负变化可能来自测量波动。 [基线原始数据](../../benchmarks/phase4.4-stable-checkpoint/baseline-d3a8b36.json) · [候选原始数据](../../benchmarks/phase4.4-stable-checkpoint/candidate-f101010.json)

专项使用真实 Map 挂起，最大并发 16。每个 Unit 的 Segment Output 为独立字节载荷，保存、卸载、加载后接受所有响应并校验顺序与输出。下列延迟为五次中位数，含内存 JSON 编解码，文件 I/O 不在计时内。内存单独使用 tracemalloc 采样，Unload 后保留 JSON 字符串。

| 挂起规模 | JSON | Checkpoint | Unload | Load | Unload 后净释放的 Python 内存 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 100 × 256 B | 58.49 KiB | 1.19 ms | 0.015 ms | 1.75 ms | 137.66 KiB |
| 5,000 × 1 KiB | 7.74 MiB | 99.59 ms | 0.856 ms | 118.90 ms | 8.53 MiB |

专项最大负载的 Checkpoint 生成分配峰值为 35.83 MiB，包含原驻存、JSON 输出及编码临时对象。该结果反映当前同步 JSON 的开销，未测跨机器时钟偏差和第三方存储。 [专项脚本](../../benchmarks/phase4.4-stable-checkpoint/run_checkpoint.py) · [专项原始数据](../../benchmarks/phase4.4-stable-checkpoint/checkpoint-f101010.json)

可使用 baseline/candidate JSON 内的源码树、参数与下列命令复现。基线运行的 `PYTHONPATH` 指向对应基线归档中的 `packages/autoagent-core/src`。

```sh
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/core-simplification/run_simplification_bench_v2.py --label "<label>" --sha "<revision>" --src-tree "<source-tree>" --output "<new-output>.json"
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/phase4.4-stable-checkpoint/run_checkpoint.py --source-tree "<source-tree>" --output "<new-output>.json"
```
