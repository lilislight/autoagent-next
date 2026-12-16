# Phase 1.1 — Workflow Registry 先行实现

基线：host c8f8cc2；Core Group Metadata 已验收并同步。依据 [DESIGN §7](../DESIGN.md#7-workflow-registry)、HD-006/007。负责人允许先行开发 Registry 的独立部分；最终功能契约不变。

## 1. 实现范围

- 进程内 Registry：注册 Workflow / WorkflowIR，前者使用 Core Compiler 编译一次，后者直接复用。以 (workflow_id, version) 为键；不同版本共存，同键重复报错，不替换、不注销、不生成 Revision/Hash、不推断 latest。
- 注册时先完成编译和 Metadata 提取，再发布条目；失败不留下半注册条目。支持 Registry 生命周期内新增注册、精确查找 IR、列出当前注册项、查询对应 Metadata。IR 可直接传入 Core Invocation；SubWorkflow 不自动注册。
- Metadata 按 DESIGN §7.3–7.5 提取真实编译图，覆盖 Workflow、Node、Operator/Handler、Contract、Continuation、Hook、Map、Stream、Retry、Timeout、UserEvents、Edge、Loop、Group。直接使用 IR.groups，Group ID 不透明；禁止猜测路径或重新展开。避免同义 Schema 重复定义，不保存 Callable、源代码、运行对象、私有索引或旧 V2 字段。
- 入口描述：零参无 Input，区别于单参 null；普通无 Mapping 使用 contract.input；Map 无 Mapping 描述数组，即使元素类型未知；存在 Mapping 回退无约束描述。未知类型尽量保留描述；优先标准 JSON Schema，允许 Host 使用 Pydantic TypeAdapter（依赖显式声明，uv 更新 lock）。Schema 无法提取不得阻止合法注册；不调用业务 Handler/Hook/Reducer 推断，不增加原生输入验证。
- 一份逻辑 Metadata 支持 Summary、轻量 Graph、按需 Definition、Entry Schema 查询；描述可独立于 IR/Callable/原生类型对象，用标准 JSON 表达。具体 DTO、API 与文件组织由实现者选择简单合理方式，不固化未确认的物理存储设计。

## 2. 非范围

Codec、Storage（含临时接口、MemoryStorage、数据库）、历史持久化/查询及跨重启一致性检查、完整 Host 生命周期及并发准入、Event、Invocation/Task/Result 管理、Checkpoint、外部 JSON 转换/显式 Entry Schema 扩展、Agent、Server、CLI、UI、源码加载或部署、Core 修改。Phase 4.1 补齐 Storage 与完整生命周期集成；不将先行实现视为完整 Registry 交付。

## 3. 验收

覆盖注册 Workflow/IR、编译复用、多版本、重复报错、编译失败不残留、查询、Metadata 所有功能数据类别、条件/control edges、Loop、真实嵌套/裁剪分组、入口各语义、Schema 不可生成时回退；验证 Metadata 无 Callable/IR/原生类型对象、业务函数不被执行、JSON 兼容、查询视图一致及 Core 行为不变。按根 AGENTS.md 执行 Host package/isolated/workspace 测试、相关 lint/format、build、diff check，记录实际结果与限制。报告 docs/reports/REPORT-PHASE1.1.md；提交 host 分支，不自行验收或合并 main。Coding Agent 不修改设计、决策、路线图或 requirements。
