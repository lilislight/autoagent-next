# Phase 4.1 Node 与 Edge 结算验证报告

## 实现与兼容性

实现提交为 `3a1a1a6`、`7d267ed` 和 `a4e024494d4199fa3dbf30bb0960065afb8def10`。语义依据为 [Phase 4.1 需求](../requirements/PHASE4.1.md)与 [DEC-022](../DECISIONS.md#dec-022--node-完成与-edge调度结算语义分离)，含上游 `f9e4875` 确认的混合出边契约。

- 普通 Node、Map（含空输入）和流式 Continuation 共用完成路径。最终输出验证及 OutputBinding 成功提交后，Occurrence 标记为 completed，Condition 随后读取最终输出和已提交的 Context。Node 自身失败沿用原分类与 Retry；失败 Binding 的编辑丢弃。
- Condition 失败记录原异常类型、消息及定位信息，另以可选 `ErrorInfo.edge_id` 标识实际 Edge。已有七个位置参数仍有效，`node_id` 保留为来源定位。`fail_fast` 与 `continue_running_node` 遇首个失败后停止评估，并撤销本轮尚未结算的选边。`continue_running_branch` 继续按声明顺序评估，统一提交成功、正常不选及实际失败的出边，每条实际失败 Edge 各记录一次错误。源 Node 已确认的完成与 Binding 提交继续有效。
- Scheduler 将已完成的 Occurrence 作为即将离开 Scope 的工作来规划增量，提交时结算一次活跃计数、依赖、消费者和退役。失败依赖阻止受影响的 Join 与 Scope，依赖满足的同源分支可继续。共享 Header 保留父 Scope 已直接结算的决定，以及独立成功兄弟 Scope 未来经共享 Header 结算出口的权利。
- 受 Edge 失败影响的活跃 Scope 保留已成功选中的边 ID，用于关闭时校验真实 Back/Exit 冲突或关闭范围不一致。边界载荷随失败依赖及时释放，选择 ID 随 Scope 关闭回收。确认的 LoopControlError 沿用 Invocation 级终止路径。
- 已提交的结构出口和确认错误继续通过原有 Watch 与 Result 发布。失败路由上的未消费载荷随实际消费者释放。执行保持原同步结算与控制边界。

## 已完成验证

| 验证 | 结果 |
| --- | --- |
| 定向测试，覆盖 Workflow、Execution、Loop、Retention、Suspension、Interaction、Context、Invocation | 287 项通过 |
| Core 全量、工作区全量、隔离 Core（`--no-dev`，仅注入测试依赖） | 各 457 项通过 |
| `uv sync --locked --all-packages` 与原 `ErrorInfo` 七个位置参数兼容性检查 | 通过 |
| `uv run --locked ruff check .` 与全仓 Python 格式检查 | 通过 |
| `uv run --locked ruff format --check .` | 发现上游已有的 `DESIGN.md` 和 `PHASE3.1-SEMANTICS-REVIEW.md` 中代码块格式差异 |
| `uv build --package autoagent-core` | sdist 与 wheel 构建成功，wheel 的命名空间布局和 `py.typed` 校验通过 |

回归验证直接观察 Condition 执行前的 Occurrence 状态，包括最终聚合输出、流式 Continuation、已提交 Context 和后续 LoopControlError。普通与 eager Task Factory 均覆盖出边默认选中、True/False、首错前后评估顺序、多个实际失败、动态非 bool 和非法 deferred 返回。验证了 Operator 与 Binding 的调用次数，以及失败策略对应的后继准入。

三种 FailurePolicy 均覆盖并行分支、挂起与已接受 Response。continue 策略覆盖暂停后继续，另验证取消时保留已确认错误。Loop 用例覆盖嵌套 Scope、共享 Header 的直接出口与独立兄弟循环、失败 Exit、当前轮次合法分支、Join、剩余挂起工作和终态清理，并在全局清理前验证 Scope 和消费者计数已经结算。弱引用测试验证，成功同源分支可消费 2 MB 源输出，该值在消费后释放，失败 Join 缓冲的 1 MB 上游输出在最后一条入边抵达前释放。

第一轮审查复现了跨 Node 的真实 Back/Exit 冲突可能被 Condition failure 的清理掩盖。同期补测发现，未进入的失败兄弟循环可能提前关闭独立兄弟循环未来经共享 Header 使用的出口。修正后增加了多轮共享 Header 出口、两种出边评估次序、跨 Suspension 的真实冲突、嵌套 Scope 关闭范围冲突及失败边界载荷释放的回归。

Review Agent 独立复验了 Workflow、Loop、Interaction、Retention，153 项通过。另以 2 MB 弱引用载荷确认，Scope 仍挂起时已废弃的边界载荷可释放，恢复关闭后成功边标识也会清除。复验未发现新增可复现问题。

## 性能与驻存

以 Phase 3 验收源码 `4892ff66e971eb66c59f6baa20a2b15babdcaddf` 为基线，与实现提交在同一 Linux x86_64 主机和同一个 uv 环境中对比。使用 CPython 3.12.16、Pydantic 2.14.4、typing-extensions 4.16.0，环境可见 4 个逻辑 CPU。基线和候选源码均由提交归档提取，使用同一 [Phase 3.1 工作负载](../../benchmarks/phase3.1-resumable-execution/run_phase11.py)。依次执行基线、候选、候选、基线，每批每个工作负载预热 1 次，采集 9 次。下表为每侧合并 18 个样本后的中位数。

| 工作负载 | 基线（ms） | Phase 4.1（ms） | 耗时变化 |
| --- | ---: | ---: | ---: |
| 同步链，500 个 Node | 16.843 | 16.715 | −0.76% |
| 异步链，500 个 Node | 17.926 | 17.881 | −0.25% |
| DAG Join，500 个分支 | 9.630 | 9.692 | +0.64% |
| 固定 Loop，1,000 轮 | 90.237 | 89.120 | −1.24% |
| 并行 Loop，32 个分支 × 24 轮 | 44.602 | 43.828 | −1.73% |
| 同步 Map，1,000 项 | 2.790 | 2.796 | +0.20% |
| 异步让步 Map，1,000 项 | 4.016 | 4.005 | −0.26% |
| 8 路并行 Invocation，各 1,000 个 Node | 215.088 | 213.713 | −0.64% |

表中负载的合并中位数变化在 −1.73% 至 +0.64% 之间。DAG Join 在两批均增加，幅度为 0.52% 至 1.40%；并行 Loop 的批次方向不同。使用 `tracemalloc` 对两个 1,000,000 字节载荷样例测量，四批输出投影后的实时驻存均为 15,074 字节，峰值从 1,012,878 增至 1,012,918 字节。Map 输入消费后的实时／峰值均为 15,784／1,015,873 字节。

复现实验时从仓库根目录运行以下命令，并为新样本指定一个空目录。

```bash
uv run --locked python packages/autoagent-core/benchmarks/phase4.1-settlement-semantics/run_comparison.py \
  --candidate a4e024494d4199fa3dbf30bb0960065afb8def10 \
  --output-dir /tmp/phase4.1-settlement-comparison --quick --repeats 9
```

审查修复后的原始样本及参数见[基线首批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase3-baseline-first.json)、[候选首批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase41-candidate-first.json)、[候选第二批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase41-candidate-second.json)及[基线第二批](../../benchmarks/phase4.1-settlement-semantics/review-fixes/phase3-baseline-second.json)。较早两轮的原始样本保留在[同阶段的基准目录](../../benchmarks/phase4.1-settlement-semantics/)。

## 验证限制

性能结论限于上述单机环境及历史基准的 `--quick` 矩阵。历史脚本的更大规模矩阵和跨平台性能未测。失败路径的载荷寿命以可重复的行为测试验证，正式计时样本覆盖正常结算热路径。

## Review Follow-up R1 — Loop 混合失败顺序

以 `ebb49a6` 为复现基线。通过挂起与逐个恢复，控制同一嵌套 Scope 的四条并行分支先后结算。两条实际返回 True 的 Exit 分别离开内层 Scope 和同时离开内外两层 Scope，构成真实的 `LOOP_CONTROL_CONFLICT`。在旧源码上，九个顺序与对照用例中有三个漏报调度错误，均为 Node failure 先发生。漏报覆盖首个成功 Exit 在两类失败之前和之间，以及 Condition 指向已被失败依赖阻塞的同轮 Join。交换失败顺序时，同样的成功判断会产生调度错误。第二条 Exit 返回 False 和仅 Node failure 的对照保留各自实际错误。

失败 Scope 的索引现在分别保存已成功选择的边 ID 和是否受到 Condition failure 影响。首次失败时提取尚待结算的成功边 ID，合法当前轮次的后续成功判断也可更新它们。Condition failure 到达已经失败且仍开放的 Scope 时补记来源；在失败依赖重复到达同一个 Join 时仍保留这项来源。Scope 关闭时，受 Condition failure 影响的 Scope 使用这些实际选边验证控制冲突。该索引只供校验使用，边界载荷随失败依赖释放，索引随 Scope 关闭回收。

最终顺序与对照用例全部通过。跨 Node 的 Back/Exit 冲突回归、共享 Header、嵌套 Scope 和剩余当前轮次工作也通过验证。迟到 Condition 失败的用例保留实际 Edge 错误，并维持此前已关闭的 Scope。Loop 测试 79 项通过，Core 全量 467 项通过。全仓 Ruff lint、Python 格式检查、报告格式检查和 `git diff --check` 均通过。

本次变更只在 Loop 失败结算分支增加选边和来源记录。正常路由的执行路径与状态分配保持原样，本次未重新运行性能基准。上节测量对应此前的实现提交。
