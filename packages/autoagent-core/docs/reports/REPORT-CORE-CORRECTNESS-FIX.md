# Core 正确性维护修复报告

## 1. 范围与基线

按维护需求修复 10 个确认项，涉及 Scheduler、Runtime、Compiler/Executor。R4 的三个 FailurePolicy 对照已完成，父 Scope 直接 False 的归属留待负责人裁定。R7 和 R13 按 DEC-036 保持。当前结果提交 Review。 [维护需求](../requirements/CORE-CORRECTNESS-FIX.md) · [DECISIONS](../DECISIONS.md) · [DESIGN](../DESIGN.md)

| 对象 | Git 提交 | Core 生产源码树 |
| --- | --- | --- |
| 已验收基线及维护需求 | `c1d5386a410c2e67215054be0ed4a9dea6385fd8` | `8525090d5a7994060d4585c8ec86a4d31ae374a7` |
| 修复及正式回归 | `d4d6da8d9347cac83779e0827a66c98ec0ed2638` | `5bf9bb9b298e30db39e9fcfa7d454edab0098d16` |

环境为 CPython 3.12.16、uv 0.13.12、Linux 7.0.0-44-generic x86-64、Intel Core i5-1135G7。功能测试使用 uv 工作区与独立环境。原始问题和当时的可执行探针见两份输入报告。 [原始审查](../reviews/CORE-FULL-MODULE-REVIEW.md) · [实际复现](REPORT-CORE-FULL-MODULE-REPRODUCTION.md)

## 2. R1–R16 最终处置

| 编号 | 处置及实测 |
| --- | --- |
| R1 | 已修。失败 Scope 在同一深度先于休眠兄弟结算，两种 Back Edge ID 命名均只保留 `to-b` Condition `ValueError`，Join 无准入。 |
| R2 | 已修。用实际已准入工作辨认独立兄弟。第二轮失败与计划切换相遇时，结果只有 `to-a` Condition 错误，静止检查入口无 Boundary 或 Resolution 残留。 |
| R3 | 已修。失败的 Loop 入口继续记录其逻辑依赖，迟到的 Selected/Skip 不再重新准入。七组图的健康出口、B 执行次数和 seed 顺序通过，`next` 从未执行，无额外 Stall，静止检查入口没有 Boundary 或 Resolution。 |
| R4 | 已验证，父 Scope 直接 False 的归属仍待确认。无语义修改，观察矩阵见 §3。 |
| R5 | 保留原复现边界。未确认合法的外层 Back 已选与跨层冲突漏报组合。 |
| R6 | R6a 重复 Delta 属可选优化。R6b 静止期表示差异及 R6c `revived` 路径暂无独立公开错误。维持现有行为。 |
| R7 | 按 DEC-036 保留同步重入和独立序号。User Event 仍按实际生成及时交付，允许同一挂起先交付 responded 后交付 suspended。 |
| R8 | 已修。停驻 Resume 在批次校验后建立唯一 drive，再调用响应通知。eager Pause 与 Resume 同时返回 paused，可继续 Run。eager Cancel 同时返回 cancelled。嵌套 Run 拒绝，续体只执行一次。Runtime Sink 和 User Mapper 均验证，非法批次及同步 respond 对照通过。 |
| R9 | 已修。停驻 Invocation 在无 running loop 或跨 owning loop 响应时均抛 `InvocationControlError`，挂起保持。 |
| R10 | R10a Chunk 消耗真实时间预算。R10b 已修，自取消被 Operator 捕获后抛出的 ValueError 正常失败或重试，`uncancel()` 对照一致。R10c 扫描及非活跃取消释放时点保持。 |
| R11 | 已修。保留 `inspect.signature` 对原始绑定后 Handler 的检查，沿 partial 到底层函数/实例 `__call__` 做协议和注解识别。直接、单层及实际保留嵌套的 partial、同步/异步生成器、异步 Hook 拒绝均有覆盖。 |
| R12 | 维持已批准的调用协议，未放宽关键字绑定。 |
| R13 | 按 DEC-036 保留有效流式 Segment 的 RuntimeAPI 可见性及 Suspend 限制。 |
| R14 | R14a 已修，同步流仅用同步关闭协议，异步流优先 `aclose()`，保留既有 `close()` 回退。R14b 已修，有 Python 初始化执行帧的业务 TypeError 与 ValueError 都走原 Retry；缺失协议或错误返回仍是 `operator_contract`。原生初始化 TypeError 的局限见 §4。 |
| R15 | 已修。`call_hook` 辨识框架确认的同步结果违规，公开错误仍为 `ContractError/stream_reducer`。期限内外各尝试一次，动态协程被关闭；同样越期的业务 ValueError 和用户抛出的 ContractError 均按 Timeout 重试。 |
| R16 | R16a 编译诊断、R16b 迭代调用次数继续留作可选改进；未要求关闭成功返回独立 Cursor 的 Wrapper。 |

## 3. Scheduler 行为、驻存及恢复

Condition 错误仍归属实际 Edge，已完成 Source 的状态保持 completed。原 FailurePolicy 分支继续决定是否评估后续 Edge 和准入工作。R1 先结算失败边界，避免同一合法图仅因 Back ID 排序就提前发布永久 Skip。R2 只以已存在或真正计划 ready 的 Scope 承担兄弟边界。单纯选中且仍由失败边界拥有的切换边不会给兄弟准入。 [loop.py](../../src/autoagent/core/scheduler/loop.py) · [runtime.py](../../src/autoagent/core/runtime/runtime.py) · [Scheduler 回归](../../tests/test_correctness_scheduler.py)

R3 在已有 `loop_failed_entries` 中，按完整 OccurrenceKey 保留失败入口的待消费集合。空集合表示所有预期输入都已消费，迟到的同一入口 Resolution 仍应丢弃。它不持有输出、Activation 或执行历史。静止期只把尚缺输入的记录视为等待事实，也不将已失败入口纳入潜在可执行路径。嵌套图中记录在 parent Scope 关闭时释放，根层在调用清理时释放。普通成功路径不增加此类记录。实测嵌套图先保留一条空集合记录，关闭父 Scope 后该记录、Boundary 和 Resolution 均为空，独立 peer 仍处于 suspended。响应 peer 后，独立循环正常多轮推进并输出 `done=4`。既有嵌套共享 Header 用例也继续跨不同外层 Scope 执行同一组兄弟节点。 [state.py](../../src/autoagent/core/runtime/state.py) · [quiescence.py](../../src/autoagent/core/scheduler/quiescence.py) · [Scheduler 回归](../../tests/test_correctness_scheduler.py) · [既有 Loop 用例](../../tests/test_loops.py)

R4 验证了共享 Header/单循环、直接出口 True/False 和三种 FailurePolicy 的 12 项组合。`fail_fast` 和 `continue_running_node` 都在 `fail-a` 后停止评估 `direct`，Join 不运行。`continue_running_branch` 在两种拓扑都评估 `direct`。单循环中 Header 位于失败 Scope 内，True/False 的 Join 均不运行。共享 Header 位于父 Scope，当前判据将该次直接评估视为已独立结算。True 的 Join 收到 `seed` 与 `direct`，输出 8。False 的 Join 只收到 `seed`，输出 4。请负责人确认共享 Header 的这个 `direct=False` 是否属于父 Scope 独立结算。若它应随失败兄弟结算，预期是 `direct` 失败且 Join 不运行。本次保持现有结果；其余确认项已独立修复。 [Phase 4.1](../requirements/PHASE4.1.md) · [R4 对照](../../tests/test_correctness_scheduler.py)

Checkpoint 沿用现有记录字段、JSON 格式版本、Workflow ID/Version 和 Scope 身份。现有字段的空集合值现在代表已消费的失败入口。两种停驻态均验证 resident、Unload/Load、`from_checkpoint` 和全新 Python 进程恢复，保留原 Condition 错误、B 只运行一次、无 Stall。另实测旧版的普通 Checkpoint 可由候选读取并完成。旧版若已漏写 R3 失败事实，候选可以读取，但受影响图仍可能报 Stall。基线旧 reader 会拒绝候选含空集合记录的 Checkpoint，因此这类待恢复执行不支持直接降级给旧 reader。未引入自动迁移或从历史错误反推丢失状态。 [Checkpoint 代码](../../src/autoagent/core/runtime/checkpoint.py) · [Phase 4.4](../requirements/PHASE4.4.md) · [跨进程回归](../../tests/test_correctness_scheduler.py)

## 4. Runtime、Compiler/Executor 边界

Resume 批次仍先完整校验并复核准入，之后进入 drive，再提交并交付响应。保留 Responded 在该次 Resumed 之前发送，也保留 active drive 的共享边界。同步 `respond()` 依旧只暂存响应。嵌套控制无需额外事件层。取消判断仍以 Runtime 正在取消或已弃置执行为准。普通 Operator 已处理自身取消后报告的错误按真实阶段处理。原有 native cancellation、显式 Cancel、Map peer cancel 及相关 Event 套件仍通过。 [Runtime 回归](../../tests/test_correctness_runtime.py) · [既有控制](../../tests/test_invocation.py) · [既有 Event](../../tests/test_events.py)

Executor 保留 `iter`/`aiter` 的原生调用及序列协议，不重放初始化。用原生迭代开始时是否有额外 Python traceback 帧区分用户代码的 TypeError 与迭代协议拒绝。实测 `class Native: __iter__ = staticmethod(partial(int, object()))` 中 `int` 在原生层抛出 TypeError，没有额外 Python 帧。这类原生回调错误与协议本身的 TypeError 在此边界无法无损区分，仍按 `operator_contract`，未扩充协议限制。失败初始化仍按实际选定协议尝试关闭旧对象。同步 Hook 的框架错误辨识限于框架检测到的违规；调用者自行抛出的同名异常仍使用既有业务路径。 [Compiler/Executor 回归](../../tests/test_correctness_executor.py) · [Executor](../../src/autoagent/core/executor/unit.py)

## 5. 功能验证

将基线 `c1d5386` 的 `packages/autoagent-core/src` 用 `git archive` 解包到临时目录，经 `PYTHONPATH` 指到该目录后运行相同的 77 项正式回归，得到 **47 failed、30 passed**。先前正常的对照包括另一种 R1 排序、R4 全矩阵、普通/嵌套函数 partial、异步正常关闭、期限内 Hook 违规、越期业务错误、非法 Resume 批次和 `uncancel()` 下的常规错误归属。基线的 ValueError 迭代初始化本可重试，失败的是新增的旧流关闭断言。R3 部分对照的公开结果原本正确，但正式回归还验证了终态清理前没有遗留 Resolution。候选跑过全部 77 项。

以下命令在仓库根运行。`pytest` 命令均使用 `-q -p no:cacheprovider -W error::RuntimeWarning`。定向范围为三个 `test_correctness_*` 及 Loops、Checkpoint、Events、Suspension、Stream、Retention。

| 命令 | 实际结果 |
| --- | --- |
| `uv run --offline --locked --no-sync pytest`，基线仅 `test_correctness_*` | 47 failed、30 passed，预期复现 |
| `uv run --offline --locked --no-sync pytest`，候选定向套件 | 416 passed，含两项跨进程恢复 |
| `uv run --offline --locked --no-sync pytest packages/autoagent-core/tests` | 810 passed |
| `uv run --offline --locked --no-sync pytest` | 810 passed |
| `uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests` | 805 passed、5 skipped |
| 同一隔离命令，在 `pytest` 前加 `--with 'pydantic>=2.11,<3'` | 810 passed |
| `uv run --offline --locked --no-sync ruff check .` | 通过 |
| `uv run --offline --locked --no-sync ruff format --check` 指定 11 个修改或新增的 Python 文件 | 11 个文件通过 |
| `uv run --offline --locked --no-sync ruff format --check .` | 7 个既有 Markdown 代码块格式差异，涉及 DESIGN、PHASE4.2、PHASE4.3.1、PHASE4.4、PHASE5 及两份历史 review |
| `git diff --cached --check` | 通过 |
| `uv build --offline --package autoagent-core --out-dir /tmp/core-correctness-build` | sdist 和通用 wheel 均成功 |

## 6. 性能与内存

复用既有 33 组 Core 基准和两组稳定 Checkpoint Map 基准。所有配对使用相同的 Python 环境、`PYTHONHASHSEED=1`、业务负载和档位。Core 为 1 次 warm-up、5 次计时；Checkpoint 为 1 次 warm-up、7 次计时，Map 并发 16，内存另测。基线从 Git 源码树解包，候选加载工作区的对应源码树。对所有 33 组逐项检查业务摘要、Runtime Event 和 User Event 数量，全部相同。 [Core 脚本](../../benchmarks/core-simplification/run_simplification_bench_v2.py) · [Checkpoint 脚本](../../benchmarks/phase4.4-stable-checkpoint/run_checkpoint.py)

首轮代表性工作负载，中位时间单位为 ms。32 路扇出耗时低于 1 ms，另行反序跑全组观察变化。

| 工作负载 | 基线 | 候选 | 变动 | Runtime / User Event 数 |
| --- | ---: | ---: | ---: | ---: |
| Scalar chain 2k，Off | 65.44 | 64.62 | −1.2% | 0 / 0 |
| Scalar chain 2k，Standard | 113.42 | 111.71 | −1.5% | 10,002 / 0 |
| 大对象扇出 32，Off | 0.916 | 0.971 | +6.0% | 0 / 0 |
| Map 100k，Off | 149.26 | 149.28 | +0.01% | 0 / 0 |
| Stream dict 100k，Off | 80.70 | 82.00 | +1.6% | 0 / 0 |
| Stream DTO 100k，Off | 146.92 | 146.68 | −0.2% | 0 / 0 |
| Retry/Suspend/Respond 500，Off | 48.41 | 49.41 | +2.1% | 0 / 0 |
| Retry/Suspend/Respond 500，Standard | 96.36 | 91.37 | −5.2% | 7,000 / 0 |
| User mapper Map 10k，User + Standard | 114.00 | 112.07 | −1.7% | 20,005 / 10,000 |
| Loop 2k，Off | 169.11 | 170.77 | +1.0% | 0 / 0 |

首轮进程峰值 RSS 为 142.12/142.14 MiB（基线/候选）。既有 2,000 轮驻存探针中，两个版本在出口和释放后都没有存活的历史对象，`tracemalloc` 最终驻存同为 176,766 B。DTO Map 10k Off 的首轮某个 post-GC 样本为 224/4,320 B，单列至复测对照。

反序复测仍有 33 组业务摘要和两类 Event 数量全部一致，耗时中位变化落在 −2.78% 到 +2.40%。扇出 32 为 0.934/0.933 ms，DTO Map 10k Off 驻存均为 224 B，两处首轮差异未重现。Loop 2k 为 168.71/172.49 ms（+2.24%），Retry/Suspend/Respond 500 Off 首轮和复测分别增加 2.1% 和 2.4%，如实保留这个小幅耗时差异。复测的 RSS 为 142.04/142.13 MiB，2,000 轮驻存仍为 176,766 B，历史对象存活数仍为 0。

| Checkpoint Map | Checkpoint 中位 ms | Unload 中位 ms | Load 中位 ms | JSON B | 停驻 / Unload 后跟踪 B |
| --- | ---: | ---: | ---: | ---: | ---: |
| 100 × 256 B | 1.168 / 1.195 | 0.0146 / 0.0157 | 1.735 / 1.810 | 59,894 / 59,894 | 两侧均为 204,536 / 63,664 |
| 5,000 × 1,024 B | 93.634 / 94.224 | 0.883 / 0.869 | 117.903 / 118.812 | 8,112,296 / 8,112,296 | 两侧均为 17,059,046 / 8,115,986 |

两组回放均校验完整 Map 输出，Unload 后测量仍持有待 Load 的 JSON。该 `tracemalloc` 数据仅包含跟踪的 Python 分配；跨进程和失败 Scope 释放另由 §3 的回归直接验证。以上样本不涵盖所有工作负载或系统条件。

反序复测中，小 Map 的 Unload 为 14.56/14.59 µs，首轮约 1.1 µs 差异未重现。大 Map 的 Checkpoint/Load 分别为 93.07/94.69 ms 和 118.50/118.29 ms。两组 JSON 大小及驻存数据均再次相同。

复跑命令如下。基线使用同一命令，并将 `PYTHONPATH` 指向 `git archive c1d5386 packages/autoagent-core/src` 解包后的源码目录，传入对应版本、生产树及输出路径。随后交换两侧执行顺序再跑一次。

```sh
export PYTHONHASHSEED=1
export PYTHONPATH=packages/autoagent-core/src
core_bench=packages/autoagent-core/benchmarks
core_revision=d4d6da8d9347cac83779e0827a66c98ec0ed2638
core_tree=5bf9bb9b298e30db39e9fcfa7d454edab0098d16
uv run --offline --locked --no-sync python \
  "$core_bench/core-simplification/run_simplification_bench_v2.py" \
  --label candidate --sha "$core_revision" --src-tree "$core_tree" --repeats 5 \
  --output /tmp/core-correctness-candidate.json
uv run --offline --locked --no-sync python \
  "$core_bench/phase4.4-stable-checkpoint/run_checkpoint.py" \
  --source-tree "$core_tree" --repeats 7 \
  --output /tmp/core-correctness-checkpoint.json
```

原始样本和完整业务摘要均已保存在独立的维护基准目录。 [原始测量](../../benchmarks/core-correctness-fix/)
