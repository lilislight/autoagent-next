# Phase 5 编译期 SubWorkflow 实现报告

开发依据为 [Phase 5 需求](../requirements/PHASE5.md)、DESIGN §4.3 和 DEC-035。性能基线为已验收的 Phase 4.4 提交 `de6b4dc6183189da7c2c3f6a552379a1bfb93e3a`，生产源码树 `7fec57128492bedb7adef97d837d7bbbc87944ca`。本报告的候选生产源码树为 `8525090d5a7994060d4585c8ec86a4d31ae374a7`。参考了 [固定 V2 提交的展开实现](https://github.com/lilislight/AutoAgent/blob/a3e776207c0e676488ca5a00feb29d950860b45e/autoagent/core/compiler/expansion.py) 和对应测试。

## 实现范围

- `Workflow.nodes` 接受普通 Node 和 `SubWorkflow(id, workflow, entry_node_id=None, exit_node_id=None)`。Compiler 按实例路径展开嵌套图，独立处理同一 Workflow 的多次嵌入，检测祖先引用链上的递归。展开保持定义顺序、真实 ID 和 Operator/Handler 引用。
- 按结构入口确定可达范围，再选择外部连接的出口。保留其他可达出口，重写父边端点并保留 Edge ID 和 Condition。完整图沿用现有编译校验，重建 Join、Loop、控制边与公开边界。Scheduler 和 Checkpoint 仍使用普通 Node、Edge 及全局身份。
- InputMapping 的普通情况保留作者局部 Edge ID，Condition 使用作者所在定义层的原始源 ID。Hook、Map、Stream、Retry、Timeout、User Event 与 FailurePolicy 由已编译的普通执行路径处理。入口、Result、ErrorInfo、两类 Event 和 Checkpoint 采用展开后的真实 ID。 [组装及运行示例](../../examples/subworkflow.py)

### 实现时确认的 §4 补充契约

负责人确认，按 Node **编译期固定** Incoming 的键规则。若任何两条结构入边的作者局部 Edge ID 相同，该 Node 的整个 `incoming` 一律使用全局 Edge ID，即使某次执行只有其中一条边激活。其余 Node 继续使用作者局部 ID。测试验证了三条输入同时激活只公开三个唯一键，冲突边未激活时保留同一套全局命名，其他 Node 继续用局部键。该规则使用私有编译元数据，和已存在的 InputMappingContext 结构配合。

## 功能验证

新增 28 个测试用例，覆盖展开顺序和根边界、复用与多层嵌套、结构裁剪、递归和冲突、显式展开端点、Core 控制边与 Join、原生值和 Context Patch、内外 Loop、Map/Stream/Retry/Timeout、失败策略、共享 IR、事件及 JSON、数据释放、同对象和两进程 Checkpoint 往返。手工展开对照比对了最终输出、Loop Region、Runtime Event 和 User Event 的事实、顺序与身份。事件的实际时间戳和 Timing 依据各次运行分别采集。

| 验证 | 结果 |
| --- | --- |
| SubWorkflow 定向测试 | 28 passed |
| Core 全量、工作区全量 | 各 733 passed |
| 隔离 Core，无 Pydantic | 728 passed，5 个 Pydantic 用例按预期跳过 |
| 隔离 Core，含 Pydantic | 733 passed |
| Ruff lint、相关范围 Python 格式、Git diff check | 通过 |
| Core sdist 与 wheel | 构建成功 |
| SubWorkflow 示例 | 输出 `42` |
| 全仓 Ruff format | 7 份已有 Markdown 中的代码块有格式提示，含 Phase 5 需求的已有示例 |

全部 pytest 运行均将 `RuntimeWarning` 提升为错误。命令从仓库根目录执行。

```sh
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests/test_subworkflow.py
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio --with pydantic pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --offline --locked --no-sync ruff check --no-cache .
uv run --offline --locked --no-sync ruff format --check --no-cache packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/examples packages/autoagent-core/benchmarks/phase5-subworkflow
uv run --offline --locked --no-sync ruff format --check --no-cache .
uv build --offline --package autoagent-core --out-dir /tmp/autoagent-phase5-build
uv run --offline --locked --no-sync python packages/autoagent-core/examples/subworkflow.py
git diff --check
```

## 性能与驻存

同一 Linux x86-64、4 逻辑 CPU、Python 3.12.16 环境顺序运行基线和候选。基线生产源码以 `git archive de6b4dc packages/autoagent-core/src` 提取，基线运行通过 `PYTHONPATH` 加载该源码。

33 项普通执行基准复用 [Core Simplification v2 runner](../../benchmarks/core-simplification/run_simplification_bench_v2.py)，每项预热一次、计时五次。所有业务摘要与两类 Event 数量逐项一致，整体逐负载耗时变化中位数 **+0.15%**，其中 17 项 Off 为 **+0.43%**、Basic 为 +1.63%、Standard 为 −0.19%、Full 为 −0.45%。两组峰值 RSS 为 142.40 → 142.03 MiB，2,000 轮驻存检查均无已消费对象残留。 [基线原始数据](../../benchmarks/phase5-subworkflow/ordinary-baseline-de6b4dc.json) · [候选原始数据](../../benchmarks/phase5-subworkflow/ordinary-candidate-8525090.json)

首轮 Fanout Off 的五个候选样本较分散，中位数 0.901 → 0.996 ms（+10.53%）。按候选、基线、基线、候选顺序复测，每组预热三次并计时 30 次。两版各 60 个样本的合并中位数为 0.8954 → 0.89645 ms（+0.12%），首轮增幅未复现。 [复测脚本及原始样本](../../benchmarks/phase5-subworkflow/)

专项使用等价的 1,024 Node Chain，含 16 个同一 64 Node 子图实例。每组预热两次、计时七次，编译与已编译 IR 执行分开。三组输出均为 `{"box15/n63": 1024}`，Full 均交付 5,122 条 Runtime Event。

| 测量项 | Phase 4.4 手工图 | Phase 5 手工图 | Phase 5 SubWorkflow |
| --- | ---: | ---: | ---: |
| 编译中位数 | 4.20 ms | 4.31 ms | 9.86 ms |
| 已编译执行 Off 中位数 | 33.13 ms | 33.09 ms | 32.84 ms |
| 已编译执行 Full 中位数 | 57.83 ms | 57.77 ms | 57.41 ms |
| 编译 Python 分配峰值 | 1.17 MiB | 1.17 MiB | 1.48 MiB |

该负载的一次性展开和编译增加约 5.55 ms，已编译 IR 的两种执行时间接近。专项执行后 GC 的分配驻存均为 160 B。测试另以弱引用验证子图中间对象在真正的下游消费结束后释放。测量来自单机、代表性负载。 [专项脚本](../../benchmarks/phase5-subworkflow/run_composition.py) · [专项基线](../../benchmarks/phase5-subworkflow/composition-baseline-de6b4dc.json) · [专项候选](../../benchmarks/phase5-subworkflow/composition-candidate-8525090.json)

```sh
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/core-simplification/run_simplification_bench_v2.py --label "<label>" --sha "<revision>" --src-tree "<source-tree>" --output "<new-output>.json"
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/phase5-subworkflow/run_composition.py --source-tree "<source-tree>" --output "<new-output>.json"
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/phase5-subworkflow/run_fanout_recheck.py --source-tree "<source-tree>" --output "<new-output>.json"
```

本轮实现与验证完成，交付 Review，最终验收由负责人确认。
