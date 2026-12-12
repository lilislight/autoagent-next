# Phase 4.4 — Checkpoint, Load/Unload & Serialization Review

## 1. 审查对象与结论

- 分支：`core-simplification`。
- 候选提交：[0a03f19](https://github.com/lilislight/autoagent-next/commit/0a03f192dd129647a1bd521ec41c9212d45f31d6)，生产源码树 `f1010105510569f769f63dd90ee07ec70bb3404a`。
- 需求基线：`d3a8b36557b54cb041fcf38ea626848d34277fca`；[PHASE4.4](../requirements/PHASE4.4.md)、DESIGN §12.4、DEC-031–032。
- 实现证据：[REPORT-PHASE4.4](../reports/REPORT-PHASE4.4.md)、[Benchmark 原始数据](../../benchmarks/phase4.4-stable-checkpoint/)。
- 审查范围：源码及相关测试、报告与原始 Benchmark 的静态复核；未独立运行测试、基准或问题复现。

**结论：暂不验收。** 整体架构、功能范围及普通执行性能符合预期；R1 为源码可确定的兼容性缺陷，R2 为具体源码路径支持的恢复风险（尚待确定性复现），R3 为源码可确定的无效计时元数据驻存风险。优先修复 R1–R3，不扩大 Phase 4.4 范围。

## 2. 问题及修复要求

以下源码位置均针对候选提交；后续修复以函数及契约为准，不依赖固定行号。

### R1 — P1：Load 拒绝合法且已注册 Codec 的 Map list 子类

**证据与影响**

- [runtime/checkpoint.py:280–288](https://github.com/lilislight/autoagent-next/blob/0a03f192dd129647a1bd521ec41c9212d45f31d6/packages/autoagent-core/src/autoagent/core/runtime/checkpoint.py#L280-L288) 的 `_rebuild()` 要求 `type(item.inputs) is list`。
- [runtime/runtime.py:846–852](https://github.com/lilislight/autoagent-next/blob/0a03f192dd129647a1bd521ec41c9212d45f31d6/packages/autoagent-core/src/autoagent/core/runtime/runtime.py#L846-L852) 在有 Aggregation 时保留原始 Map 输入；无 Aggregation 时才复制为普通 list。
- `runtime.py:_entry_input/_prepare_node` 及 `executor/node.py:prepare_input` 使用 `isinstance(value, list)` 作为 Map 输入协议，合法 list 子类不应被禁止。

开发者可使用 `class MyList(list): ...` 并为其注册 `encode=list, decode=MyList`。配置 Aggregation 的 Map 在稳定停驻时仍可持有 MyList；Checkpoint 可以成功编码并解码，但 Load 会因精确类型检查拒绝 Core 自己生成的合法记录。该不一致由源码直接确定，尚未独立运行复现。

**修复要求**

恢复时沿用已存在的 Map 输入协议，不得引入更严格的业务类型约束。保留对必要结构与进度的一致性检查，区别 Core 自己分配的 outputs 容器与业务输入对象。不得通过禁止 list 子类、改变普通 Runtime 的合法输入范围或强制转换业务对象来使校验成立。

**回归测试**

使用真实 Map、Aggregation、注册的 list 子类、合法 Suspension/Continuation，确保 Checkpoint、Unload、Load、Resume 成功，继续执行时原始输入类型及值符合既定执行/Codec 契约；与未卸载的对照执行结果一致，已完成工作不重复。必要时覆盖直接输入与 InputMapping 产生的合法子类。

### R2 — P1：Runnable 可能残留合法调度提示，Load 过度校验

**证据与影响**

[runtime/checkpoint.py:359–369](https://github.com/lilislight/autoagent-next/blob/0a03f192dd129647a1bd521ec41c9212d45f31d6/packages/autoagent-core/src/autoagent/core/runtime/checkpoint.py#L359-L369) 要求：

```python
(key in state.runnable) == bool(unclaimed or execution.pending)
```

但是现有 Runnable 是调度提示，不保证始终与未领取 Unit / pending 严格等价：

1. Suspension 已登记，EventSink 合法同步 respond；`runtime.py:464–466` 将待消费 Continuation 入队，并写入 runnable。
2. 当前 Slot 在仍 running 时可直接通过 `_take_unit` 消费该 Continuation（`runtime.py:1123–1127`），不必等下一轮 `_admit_segments` 消费 runnable。
3. Continuation 执行期间接受 Pause，且该续体随后再次挂起；已开始的 Segment 按正常语义结算。此时无新 Unit/pending，但之前的 runnable 项可能尚未移除。
4. `runtime.py:1176–1180` 的 Slot 结算并不无条件清除这种旧提示；暂停路径可能在下一轮正常准入前返回稳定 Paused。

此时 Checkpoint 可以保存合法状态，而 Load 的严格等价式可能错误拒绝它。以上为源码路径分析，尚未独立运行或构造确定性复现，不将风险冒充已运行失败的测试。

**修复要求**

首先用确定性测试验证路径；区分权威逻辑执行进度和允许冗余的调度提示。根据真实 Runtime 不变量修正 Load 校验或在恢复时无损处理合法冗余项，保持有效工作及有意义的调度顺序。不得为了校验闭环禁止合法同步响应、改变暂停边界、增加不必要的调度轮次或调整现有准入语义。若实际复现结果证明某一状态不可达，提供相应代码依据和测试，供复审确认。

**回归测试**

真实单 Node 或 Map，利用同步 EventSink 接受首次挂起响应，Continuation 通过可控同步点/异步屏障在执行中接收 Pause，随后再次挂起。验证稳定 Paused 的原地继续与 Checkpoint/Unload/Load 后继续等价；第二次挂起身份、响应、最终结果和 Segment 进度正确，不重做已完成 Segment。保留非法/丢失真实工作记录的必要校验。

### R3 — P2：Event 降级后无效 parked Timing 长期驻存

**证据与影响**

- `runtime/state.py:109–110` 保存 `parked_events` 与时间锚点。
- [runtime/checkpoint.py:527–606](https://github.com/lilislight/autoagent-next/blob/0a03f192dd129647a1bd521ec41c9212d45f31d6/packages/autoagent-core/src/autoagent/core/runtime/checkpoint.py#L527-L606) 的 `_capture_timing/_advance_timing` 根据仍有效的执行、待消费 Unit 和 ready 工作过滤历史 timing。
- [runtime/checkpoint.py:628–682](https://github.com/lilislight/autoagent-next/blob/0a03f192dd129647a1bd521ec41c9212d45f31d6/packages/autoagent-core/src/autoagent/core/runtime/checkpoint.py#L628-L682) 在降级到 Off/Basic 时可能保留 parked progress；Standard/Full 恢复后才清除 parked 引用。
- 普通后续执行的 Node/Unit 消费、完成、失败和清理没有对应的 parked progress 释放。下一次 capture 的局部过滤结果也不替换原有 parked 引用。

例如 Full 下大量 Map Unit 的响应已接受，再 Checkpoint/Unload/Load 为 Off；继续执行并消费大部分 Unit，只剩少量长期挂起工作时，原 EventProgress 仍可能持有大量失效的 unit_queue、ready、Node timing 条目。该驻存风险由源码可确认，但具体内存规模未独立测量。它是失效观测元数据驻存，不是已确认的业务载荷泄漏。

**修复要求**

在实际消费/失效/结算边界释放不再具有恢复价值的 parked timing；可复用现有生命周期或采用等价的最小机制。保留仍有效工作所需的历史时间依据及两类 Event Sequence 高水位，不得简单清除全部有效数据；缺失指标继续用 None。不得为此建立独立状态镜像、全量历史或在从未启用 Event 的执行路径新增日志时钟/专用采集。不要求为优化增加复杂的逐项跟踪体系。

**回归测试**

覆盖 Full→Off 与 Full→Basic：大量已接受响应的 Map Unit 继续执行，大部分完成而少量长期挂起；检查无效 timing 条目在下一次 Checkpoint 前已经释放，仍有效的记录得到保留。再执行 Checkpoint/Unload/Load 为 Full，检查仍有效的编号及准确 Timing、缺失 Timing 语义、无历史补发和无额外管理 Event。确认普通 Off 快路径不退化；报告实际驻存数据或确定性对象/条目数量断言。

## 3. 其余契约与实现评价

静态审查未发现整体方向偏离：统一 JSON Codec 及显式注册、零第三方依赖、Event 按需编码、Checkpoint 自动编码、稳定边界创建、独立 Unload/Load、原对象与跨进程加载、ID + Version、对象级管理操作重入约束、两类 Event 独立序号和跨时钟恢复均按目标实现。终态与运行中 Checkpoint、State Operation、Commit Point、Hybrid、Fork、自动故障恢复和额外管理 Event 均未引入。

执行身份改为共用 `Unit.segment` 等逻辑进度，不再依赖 Runtime/User Event Recorder 各自生成 Segment 编号；普通一次性 Map Unit 仍可走整数索引快路径。该方向符合需求。以上为静态评价，不替代完整测试或缺陷复现。

Checkpoint 实现较大（734 行），Codec 293 行，但暂不要求仅为减少行数重构。R1/R2 修复时针对恢复校验检查是否来源于已批准的结构或执行契约；保留必要的持久化边界验证，不扩大成一般性的防御式重写。

## 4. 性能与验证证据

实现方报告：Core/Workspace 各 697 passed；隔离无 Pydantic 692 passed、5 skipped，含 Pydantic 697 passed；lint、Core Python 格式、构建、diff check 通过；全仓 format 有未修改 Markdown 代码块提示。Review Agent 未独立重跑。

Review Agent 核对候选源码树与原始 Benchmark 一致，重新计算 33 项逐负载耗时相对变化，且业务摘要、Runtime/User Event 数量逐项一致：

| 配置 | 样本数（负载） | 耗时变化中位数 |
| --- | ---: | ---: |
| 全部 | 33 | -0.38% |
| Off | 17 | +0.19% |
| Basic | 2 | -0.85% |
| Standard | 3 | +0.03% |
| Full | 9 | -0.38% |
| User + Off | 1 | -0.97% |
| User + Standard | 1 | -0.30% |

峰值 RSS 142.11 → 142.02 MiB；2,000 轮常规驻存检查无已消费业务对象残留。最大耗时增幅 Full 32 路 Fanout +5.53%。测量是单机单轮顺序比较，微小变化可能为噪声，不能将此视作普遍提速证明；R3 的降级后驻存不属于原常规驻存检查覆盖范围。

专项报告（同环境五次中位数，文件 I/O 不在计时内）：

| 指标 | 100 × 256 B | 5,000 × 1 KiB |
| --- | ---: | ---: |
| JSON | 58.49 KiB | 7.74 MiB |
| Checkpoint | 1.19 ms | 99.59 ms |
| Unload | 0.015 ms | 0.856 ms |
| Load | 1.75 ms | 118.90 ms |
| Unload 后净释放 Python 内存 | 137.66 KiB | 8.53 MiB |

普通执行未发现明显性能退化；低频显式 Checkpoint 的测量成本可接受，不要求增加二进制格式、压缩、Hybrid 或额外编码优化。性能证据不覆盖所有恢复组合，也不代替 R1–R3 的修复验证。

## 5. 修复交付与复审

- 在 `core-simplification` 当前实现基础上针对 R1–R3 修复并补充回归测试。R2 首先给出实际复现或不可达证据；报告区分实际修复、未复现风险和可选优化。保持现有正常 Runtime 及公开契约，不为测试调整需求。
- 严格遵守 AGENTS.md；不得修改 DESIGN、DECISIONS、ROADMAP、requirements，不启动延期能力。Coding Agent 可补充实现报告，保留原始测量与历史证据。
- 运行新增定向测试、Core 全量及相关 lint/format/diff 检查；按修改实际影响补充隔离/集成验证。对 R3 清理路径及任何正常执行热路径改动进行可比性能/驻存验证，记录具体源码版本、命令、结果和限制，不无条件重跑与修复无关的旧 Recovery 三模式实验。
- 提交并 push 修复、测试及报告，提供 SHA 与验证证据，停在 Review。不得自行验收或合并；最终验收由负责人确认。

本 Review 是针对已批准 Phase 4.4 的修复要求，不是新的功能阶段或架构变更。

## 6. 最终复审与验收（2026-12-11）

**状态：已验收（负责人明确确认）。** 以下结论替代 §1 初始候选的暂不验收状态，保留原始问题分析和修复要求作为历史证据。

复审对象：最终修复提交 [de6b4dc](https://github.com/lilislight/autoagent-next/commit/de6b4dc6183189da7c2c3f6a552379a1bfb93e3a)，生产源码树 `7fec57128492bedb7adef97d837d7bbbc87944ca`。依据 [修复与验证报告](../reports/REPORT-PHASE4.4-REVIEW-FIX.md)、源码差异、新增测试及原始 Benchmark。

| 问题 | 复审结果 |
| --- | --- |
| R1 | 通过。恢复 Map 输入沿用 isinstance(list) 协议，保留已注册子类；直接输入和 InputMapping 两个回归覆盖。 |
| R2 | 通过。实现方已确定性复现旧版的合法冗余 Runnable，修复保留提示及顺序，仍拒绝缺失真实待执行工作的记录；恢复前后执行日志、Segment、Suspension ID 与结果一致。 |
| R3 | 通过。真实消费、结算及清理路径释放失效 parked Timing，字典按几何规模收缩；保留有效历史计时与序号。Full→Off/Basic 驻存回归在再次 Checkpoint 前验证 Unit timing 161→1、Node timing 2→1，另覆盖 Ready 消费及未领取 Map Unit 的排队起点。 |

本次复审未发现新增阻塞性问题。实现方报告 8 个新增回归、旧版 6 个预期失败、2 个对照通过；Checkpoint 定向 23、Core/workspace 各 705 passed，隔离无 Pydantic 700 passed / 5 skipped、含 Pydantic 705 passed；lint、Core Python 格式、diff check、构建通过。Review Agent 核对代码、测试及测量数据，未独立执行测试或基准。

复审重新计算 33 项负载相对修复前的耗时变化中位数 +0.19%（Off +0.23%），业务摘要及两类 Event 数量逐项一致，峰值 RSS 142.04→141.94 MiB。首轮 Chain 2K +14.60% 在每版本 20 样本交叉复测中未复现，中位数 64.43→64.59 ms（+0.25%）。普通性能可接受，专项 Checkpoint 延迟保留初始版本测量的版本边界。验收不等于保证无其他缺陷。

Phase 4.4 结束，不再扩大修复或优化范围；不自动启动 State Operation、运行中 Checkpoint、Replay/Fork 或自动故障恢复。验收记录见 [ROADMAP](../ROADMAP.md)，不涉及分支合并或生产源码修改。
