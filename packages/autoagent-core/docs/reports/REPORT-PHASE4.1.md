# Phase 4.1 Node 与 Edge 结算验证报告

## 实现与兼容性

实现提交为 `3a1a1a66a01b5ba4c691a2e0fd793570d40dfcf6`。语义依据为 [Phase 4.1 需求](../requirements/PHASE4.1.md)与 [DEC-022](../DECISIONS.md#dec-022--node-完成与-edge调度结算语义分离)。

- 普通 Node、Map（含空输入）和流式 Continuation 共用完成路径。最终输出验证及 OutputBinding 成功提交后，Occurrence 标记为 completed，Condition 随后读取最终输出和已提交的 Context。Node 自身失败沿用原分类与 Retry；失败 Binding 的编辑丢弃。
- Condition 失败记录原异常类型、消息及定位信息，另以可选 `ErrorInfo.edge_id` 标识实际 Edge。已有七个位置参数仍有效，`node_id` 保留为来源定位。遇到首个 Condition 失败时停止评估，并交由原 FailurePolicy 处理整组出边。已确认的源 Node 完成与 Binding 提交继续有效。
- Scheduler 仍以当前 Occurrence 作为即将离开 Scope 的工作来规划增量，提交时结算一次活跃计数、依赖、消费者和退役。失败路由的内部索引支持已完成源 Node 的迟到依赖去重，活跃 Scope 中的索引随 Scope 关闭回收。LoopControlError 沿用 Invocation 级终止路径。
- 已提交的结构出口和确认错误继续通过原有 Watch 与 Result 发布。失败路由上的未消费载荷随实际消费者释放。执行保持原同步结算与控制边界。

## 已完成验证

| 验证 | 结果 |
| --- | --- |
| 定向测试，覆盖 Workflow、Execution、Loop、Retention、Suspension、Interaction、Context、Invocation | 254 项通过 |
| Core 全量、工作区全量、隔离 Core（`--no-dev`，仅注入测试依赖） | 各 424 项通过 |
| `uv sync --locked --all-packages` 与原 `ErrorInfo` 七个位置参数兼容性检查 | 通过 |
| `uv run --locked ruff check .` 与全仓 Python 格式检查 | 通过 |
| `uv run --locked ruff format --check .` | 发现上游已有的 `DESIGN.md` 和 `PHASE3.1-SEMANTICS-REVIEW.md` 中代码块格式差异 |
| `uv build --package autoagent-core` | sdist 和 wheel 构建成功 |

回归验证直接观察 Condition 执行前的 Occurrence 状态，包括最终聚合输出、流式 Continuation、已提交 Context 和后续 LoopControlError。覆盖出边默认选中、True/False、首错停止、已选出边的整组失败、动态非 bool 和非法 deferred 返回，并在普通和 eager Task Factory 下验证准入与调用次数。

三种 FailurePolicy 均覆盖并行分支、挂起与已接受 Response；continue 策略覆盖暂停后继续，另验证取消时保留已确认错误。Loop 用例覆盖嵌套 Scope、共享 Header、Join、剩余挂起工作与终态清理，并在全局清理前验证 Scope 和消费者计数已经结算。弱引用测试验证，健康分支仍在等待时，未提交的 2 MB 源输出及失败 Join 缓冲的 1 MB 上游输出均可释放。

## 性能与驻存

以 Phase 3 验收源码 `4892ff66e971eb66c59f6baa20a2b15babdcaddf` 为基线，与实现提交在同一 Linux x86_64 主机和同一个 uv 环境中对比。使用 CPython 3.12.16、Pydantic 2.14.4、typing-extensions 4.16.0，环境可见 4 个逻辑 CPU。基线和候选源码均由提交归档提取，使用同一 [Phase 3.1 工作负载](../../benchmarks/phase3.1-resumable-execution/run_phase11.py)。依次执行基线、候选、候选、基线，每批每个工作负载预热 1 次，采集 9 次。下表为每侧合并 18 个样本后的中位数。

| 工作负载 | 基线（ms） | Phase 4.1（ms） | 耗时变化 |
| --- | ---: | ---: | ---: |
| 同步链，500 个 Node | 16.790 | 16.619 | −1.01% |
| 异步链，500 个 Node | 17.918 | 17.849 | −0.38% |
| DAG Join，500 个分支 | 9.774 | 9.636 | −1.41% |
| 固定 Loop，1,000 轮 | 89.889 | 89.224 | −0.74% |
| 并行 Loop，32 个分支 × 24 轮 | 44.689 | 43.346 | −3.01% |
| 同步 Map，1,000 项 | 2.821 | 2.788 | −1.19% |
| 异步让步 Map，1,000 项 | 4.032 | 4.022 | −0.24% |
| 8 路并行 Invocation，各 1,000 个 Node | 214.838 | 211.879 | −1.38% |

代表性热路径未观察到一致的耗时回退。部分工作负载在两批中的变化方向不同，小幅差异按测量波动处理。正常路径的两个 1,000,000 字节驻存样例在四批中读数完全一致。使用 `tracemalloc`，输出投影后的实时／峰值分别为 15,074／1,012,878 字节，Map 输入消费后的实时／峰值分别为 15,784／1,015,873 字节。

复现实验时从仓库根目录运行以下命令，并为新样本指定一个空目录。

```bash
uv run --locked python packages/autoagent-core/benchmarks/phase4.1-settlement-semantics/run_comparison.py \
  --candidate 3a1a1a66a01b5ba4c691a2e0fd793570d40dfcf6 \
  --output-dir /tmp/phase4.1-settlement-comparison --quick --repeats 9
```

原始样本及参数见[基线首批](../../benchmarks/phase4.1-settlement-semantics/phase3-baseline-first.json)、[候选首批](../../benchmarks/phase4.1-settlement-semantics/phase41-candidate-first.json)、[候选第二批](../../benchmarks/phase4.1-settlement-semantics/phase41-candidate-second.json)及[基线第二批](../../benchmarks/phase4.1-settlement-semantics/phase3-baseline-second.json)。

## 验证限制

性能结论限于上述单机环境及历史基准的 `--quick` 矩阵。历史脚本的更大规模矩阵和跨平台性能未测。失败路径的载荷寿命以可重复的行为测试验证，正式计时样本覆盖正常结算热路径。
