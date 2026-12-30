# Phase 3 — 统一数据模型、Codec 与 MemoryStorage

2026-12-30 · 分支 `host` · 部分设计已确认，继续讨论。依据 [DESIGN §3](../DESIGN.md#3-storage-与-events)、[HD-014](../DECISIONS.md)。未决项不构成实施要求。

## 1. 存储与驻留

- 显式 `Host(storage=None)` 保留纯运行路径，无历史写入和由历史保存引入的编码要求。省略 storage 时沿用既有默认 MemoryStorage 设计。
- MemoryStorage 与 DatabaseStorage 的历史具有相同隔离保证。写入成功后，修改原始对象或一次查询所得对象均不得改变后续查询。允许显式更新，具体编码和复制方式待定。
- WorkflowIR、Task、bindings 仅驻留。Session 与 Conversation 由上层管理。Storage 可独立使用，历史保留与运行对象释放分开。

## 2. 五类逻辑记录

| 类别 | 已确认的边界 |
| --- | --- |
| Workflow Metadata | 启用存储即保存，按 workflow_id 与 version 共享，沿用 Registry 身份 |
| InvocationRecord | 每个 invocation_id 一条，合并信息和结果，仅更新最新状态和相应结果。基本信息和 Errors 必存。列表轻量投影不加载完整业务数据 |
| Checkpoint | 独立按需保存，保留恢复所需完整状态。与结果历史的字段选择无关 |
| RuntimeEvent | 按 Invocation 配置选择保存，事件内容遵循 Core |
| UserEvent | 按 Invocation 配置及每条事件的 persist 联合决定 |

不为每次暂停或挂起新增一条 Invocation 历史。最新状态的写入时机、结果字段更新语义和物理表结构分别讨论。

## 3. Invocation 粒度的 StorageOptions

在 `host.create_invocation(..., storage_options=...)` 指定。Host 构造时只选择存储后端，不配置或合并这组选项。两个 Invocation 可共享 Workflow 但独立选择保存范围。

| 选项 | 作用范围 | 默认值 |
| --- | --- | --- |
| `save_input` | Invocation 原始输入 | 待定 |
| `save_outputs` | 结果 Outputs | 待定 |
| `save_context` | 结果 Context | False |
| `save_runtime_events` | RuntimeEvent 历史 | 两个候选方案均开启，待统一确认 |
| `save_user_events` | UserEvent 历史 | 两个候选方案均开启，待统一确认 |

- `runtime_event_level` 独立于 StorageOptions，沿用 Core 的 basic、standard、full。可以实时消费 full 而不保存 RuntimeEvent。
- Storage 启用且 `save_user_events and event.persist` 才允许写入 UserEvent 历史。临时事件在历史编码和入队前过滤。保留原始 sequence，允许存在间隔。事件管线在 Phase 5 接入。
- 保存开关仅控制对应记录，不裁剪原生 InvocationResult 或 Checkpoint。关闭某个字段不保证其他事件或记录不含相同内容。历史查询须能区分未保存与真实空值，具体表达待定。

## 4. 后续讨论

1. 两组候选默认值仅差 Input 与 Outputs 是否默认开启。两组均关闭 Context、开启两类事件。
2. Invocation 何时更新，挂起后恢复时如何处理旧结果，历史读取与驻留查询如何区分。
3. 必存与可选数据写入失败如何通知，何时允许释放终态对象。保留 Core 执行结果，避免把存储异常误判为可重试的业务失败。
4. Codec 支持类型、缺失值、复合键、引用隔离及扩展方式。明确 Storage 的读写、分页、删除与事务接口。
5. Checkpoint 数量与恢复目标、保存期间并发控制、卸载失败和重新绑定。数据库实现与跨进程验证属于 Phase 4。

## 5. 已确认规则的验证场景

- 在同一 Workflow 上创建两个配置不同的 Invocation，检查必存字段、可选字段和列表投影。多次挂起恢复后仍只有一条 InvocationRecord。
- 修改写入源对象和读取副本，验证历史不变。关闭 Storage 后验证原生对象仍可执行。
- 关闭结果 Context 保存，验证原生结果和恢复所需 Context 仍完整。关闭某类事件保存不影响实时交付。UserEvent 混合临时与可保存事件时验证序号不重排，实时管线落地后执行端到端测试。
