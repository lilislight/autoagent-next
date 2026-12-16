# Core — SubWorkflow Group Metadata

## 1. 背景与目标

2026-12-16 负责人确认本次定向维护。仓库 lilislight/autoagent-next，开发分支 core-dev，基于最新已验收 main `d5b35d86c601ddb852017e62f51632ccd03fb9ef`（生产源码树 `ce0bbb4cd11202c4ffc91ad71bb59602266cdf7b`、测试源码树 `5e81d7c14f26699f1b9abd9faf609f6144d8815f`）。遵守根 AGENTS.md 及适用 Package 规范，不合并 host 或 agent-rebuild。

现有 Compiler 将 SubWorkflow 展开为统一可执行图，未保留 placement 归属。Host Workflow Registry/Metadata 需要支持 V2 UI 的 Group、嵌套、展开/折叠和 Inspector。Core 仅补充准确的编译结构事实，不承担 Host Metadata DTO、序列化、存储及 UI 逻辑。

参考：
- 新 Core [compiler/ir.py](https://github.com/lilislight/autoagent-next/blob/d5b35d86c601ddb852017e62f51632ccd03fb9ef/packages/autoagent-core/src/autoagent/core/compiler/ir.py)、[compiler/expansion.py](https://github.com/lilislight/autoagent-next/blob/d5b35d86c601ddb852017e62f51632ccd03fb9ef/packages/autoagent-core/src/autoagent/core/compiler/expansion.py)、[compiler/compiler.py](https://github.com/lilislight/autoagent-next/blob/d5b35d86c601ddb852017e62f51632ccd03fb9ef/packages/autoagent-core/src/autoagent/core/compiler/compiler.py)，以及 [Phase 5](PHASE5.md)、DESIGN §4.3、DEC-035/040。
- V2 lilislight/AutoAgent refactor：[WorkflowGroupIR](https://github.com/lilislight/AutoAgent/blob/refactor/autoagent/core/workflow/models.py)、[Compiler](https://github.com/lilislight/AutoAgent/blob/refactor/autoagent/core/compiler/compiler.py)、[WorkflowGraph](https://github.com/lilislight/AutoAgent/blob/refactor/ui/src/components/WorkflowGraph.tsx)、[UI types](https://github.com/lilislight/AutoAgent/blob/refactor/ui/src/types.ts)。参考数据契约与实际消费者，不复制 V2 编译算法。

## 2. 公开数据结构

```python
@dataclass(frozen=True, slots=True)
class WorkflowGroupIR:
    id: str
    parent_group_id: str | None
    label: str
    workflow_id: str
    workflow_version: str
    node_ids: tuple[str, ...]
```

- id：真实 SubWorkflow placement 路径的稳定且无歧义身份，在所属 WorkflowIR 内唯一；相同路径重复编译得到相同身份，不承诺重命名后不变，不要求跨 Workflow/Version 全局唯一。Group 与 Node 是不同身份空间，允许其字符串偶然相同。
- parent_group_id：直接父 Group 的 id，顶层 placement 为 None。
- label：原始 SubWorkflow.id。
- workflow_id、workflow_version：引用的 Workflow 声明值，仅作描述，沿用其既有类型声明；直接保留，不因 Metadata 增加对子 Workflow ID/Version 的校验、转换、默认替代或运行身份约束。
- node_ids：直接由该 placement 拥有、实际保留在最终编译图中的 Node ID，按确定性声明顺序。不包含子 Group 直接拥有的 Node，也不包含虚拟占位符。
- WorkflowIR 增加 groups: tuple[WorkflowGroupIR, ...] = ()，保持原构造方式（包括既有位置参数）兼容，可用 keyword-only 默认字段或追加在现有 init 字段之后。不改变其他字段含义。WorkflowGroupIR 由 compiler 包和 autoagent.core 公开导出。无 SubWorkflow 时 groups 为空 tuple。
- 不增加 children、all_node_ids、edge_ids、depth、node_count 等派生字段或 Group 专用索引；外部按需推导。

## 3. 展开、身份与裁剪

使用最小合理实现，在现有迭代式 SubWorkflow Expansion 记录真实 placement 路径、直接 Node 所有权。Group ID 不得使用有歧义的 slash 拼接，也不通过解析已展开 Node ID、对象地址或非确定性计数推断归属。可参考 V2 的 JSON 数组字符串编码真实路径（仅标识编码，不是 Codec），不强制其内部实现；所有现有合法字符串 ID 均可使用且不同路径不碰撞。例如路径 ("a", "b") 与 ("a/b",) 必须不同。无需改变现有 Node/Edge/Loop ID 编码及实际碰撞校验。

保留现有定义顺序、迭代式深层嵌套及重复引用规则。每次 placement 独立生成 Group；同一 Workflow 被多处引用不是同一个 Group。Group 输出顺序和成员顺序确定（父先子后、同级声明顺序）。

**Group 归属必须与现有逐层展开和逐层裁剪同步。** 可以随 Frame 合并保留归属，或使用等价的准确来源记录；不允许先记录所有历史 Group、最终只按全局 Node ID 集合过滤，因为被裁剪的 Node ID 可能在另一合法 placement 中被重新使用。实际节点的归属必须跟随对应的定义实例，不能将另一节点误认成旧成员。原有编译错误仍按现有规则处理，不允许 Group Metadata 掩盖本应拒绝的实际 ID 冲突。

必须覆盖以下合法示例（节点无边、使用现有合法 Operator）：

```text
Root
├── SubWorkflow "a"（选择 entry = "keep"）
│   ├── Node "keep"
│   └── SubWorkflow "b"
│       └── Node "x"
└── SubWorkflow "a/b"
    └── Node "x"
```

第一处 placement 的 b 在 a 的入口可达裁剪中消失；最终实际 Node ID 为 a/keep、a/b/x。仅保留路径 ("a",) 与 ("a/b",) 的两个 Group，后者拥有 a/b/x，不能因相同字符串让已裁剪的 ("a", "b") Group 复活。也要覆盖根层普通 Node 复用已裁剪 ID 的等价情况（只要现有 Compiler 接受）。

保留每个有直接节点或有效后代节点的 Group；没有任何最终保留节点的整个 Group 子树不输出。祖先 Group 可能无直接节点，但必须保留父链。所有输出 parent_group_id 必须指向有效 Group（或 None）。每个最终嵌入 Node 仅有一个直接 Group；根层普通 Node 无 Group。Group Membership 与最终实际图一致，不新增执行节点或边。

入口选择按现有结构可达性裁剪，内层及外层裁剪均须反映在 Group；**选择 Exit 仅改变外部连接，不裁剪其他可达出口**。不执行 Condition 来决定编译元数据，不改变端点解析、合法性及实际展开语义。

## 4. 范围限制

只修改 Core Compiler/IR、必要公开导出、相关测试和实现报告。Groups 是编译期静态只读描述，不参与 Runtime；共享已编译 IR，不增加每 Invocation 的 Group 复制、重新分析、索引或运行对象。没有 SubWorkflow 的普通编译保持空 tuple 快速路径。

不得修改 Scheduler/Executor、Invocation 生命周期、Runtime/User Events、Checkpoint Schema/Capture/Load/Recovery、Scope、Node/Edge/Loop ID、Hook 局部身份映射、Entry/Exit 或既有合法性和类型限制。不得为命名方便禁止 slash、特殊字符或原本合法图。不重新引入 Python 递归深度限制，不新增依赖、Group Manager、Revision/Fingerprint、JSON Schema、Codec、Storage、UI、Graph Layout 或 Host 依赖。保留现有公开契约，发现未确认语义或无关缺陷先报告，不擅自扩展修复。

## 5. 测试与验收

保留原有 SubWorkflow、Compiler、Runtime 回归。新增有意义的行为测试：
1. 无 SubWorkflow 的空 groups、现有 WorkflowIR 位置/关键字构造兼容性和公开类型导出。
2. 单层、多层嵌套的父子关系、原始 label/workflow_id/version、直接 Node 成员及根层普通 Node 无归属。
3. 相同 Workflow 多次引用、同名局部 placement 的独立身份。
4. 显式 Entry/Exit、入口不可达裁剪、其他可达 Exit 保留。
5. 内外层部分裁剪、整棵 Group 裁剪、仅有子 Group 的父 Group；验证所有父链、直接成员与最终图一致。
6. 合法 slash、引号等特殊字符及无歧义身份；特别是第 3 节裁剪后 ID 再使用的反例（含根层普通 Node 情形），以及原有实际 ID 冲突仍按原规则拒绝。
7. 相同 Workflow 重复编译、不同对象但相同定义的 placement 元数据确定性；保留现有超过 Python 递归深度的合法嵌套测试，不因 Metadata 引入递归遍历限制。
8. 子 Workflow ID/Version 仅描述：保留原来接受的定义，不因生成 Metadata 新增校验；不将子版本作为恢复身份。
9. 展开后 Node/Edge/Entry/Exit/Loop、Hook 局部身份及代表执行结果保持原行为；共享同一编译 IR 的多个 Invocation 不复制/消费 Group 数据，Checkpoint 结构和 Event 契约不变。复用已有充分覆盖的测试，不重复建设测试框架。

按 AGENTS.md 运行适用 Core 定向、Core 全量、Workspace、lint、相关 Python format、diff check；公开导出及依赖独立性按影响验证。已有 Core 三平台 CI 可继续使用，记录实际结果及未执行项。检查没有 Runtime 热路径改动或每 Invocation 的 Group 数据复制。性能验证与改动相称，关注代表性编译开销/深层嵌套；不强制重复完整 Runtime Benchmark，也不为优化引入额外复杂度。

## 6. 交付

实现报告写入 docs/reports/REPORT-SUBWORKFLOW-GROUP-METADATA.md，记录修改范围、公开结构、Group ID 与归属/裁剪规则、代表性编译示例、测试/CI 及性能影响与实际限制。Coding Agent 遵守文档权限，不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews 或 AGENTS.md。

提交 core-dev，等待 Review 和负责人验收。不得自行合 main，不修改或合并 host/agent-rebuild。验收后由负责人授权经 main 同步。
