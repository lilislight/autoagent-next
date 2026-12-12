# AutoAgent Host — 总体设计

## 1. 定位

Host 是面向单个 Worker / Process 的可嵌入 Python SDK，基于 autoagent-core 管理已注册 Workflow、Invocation 及标准执行数据。Host 不创建 Worker，不承担分布式协调，不依赖 autoagent-agent 或 HTTP Server。Core 保持独立执行内核，不认识 Host 或 Storage。

本文件记录已确认的总体边界。具体 API、数据模型、并发与持久化契约尚待设计确认，不把本文中的功能方向视为实现授权。

## 2. 功能域

| 功能域 | 职责 |
| --- | --- |
| Registry | Workflow 注册、ID/Version 查找、编译结果及图元数据；可执行定义由调用方提供 |
| Invocation | 创建、持有、运行和控制 Invocation；协调执行 Task、稳定边界 Checkpoint、Load/Unload |
| Storage | 标准运行数据的 Memory 与数据库存储、查询；不持有 Core RuntimeState |
| Events | 对接 Core 独立同步 Runtime/User Event Handler，处理 Runtime Event / User Event 的保存和实时观测 |
| Codec | Host 提供默认通用编解码能力；外部公开原生类型及业务对象的序列化与反序列化，具体格式和扩展契约待确认 |
| Query | 提供当前运行信息和历史记录访问，区分实时状态与已保存事实 |
| Lifecycle | Host 自身启停、执行 Task 和所用资源的生命周期协调 |

上述划分是逻辑职责，不要求每个功能域建立独立 Manager、Package 或接口层。具体文件组织随实现确定。

## 3. Storage 与 Events

- Storage 属于 Host Package 内部，保持可独立使用，不另建 Storage Package。
- 默认 MemoryStorage，历史标准记录默认保留，不自动删除；这不等于保留全部终态 Invocation 对象或 Core 中间状态。
- 支持数据库持久化，技术方向为 SQLAlchemy ORM、SQLite 和 PostgreSQL。数据库模式不以完整内存历史为前提；已提交 Event 可以释放其临时内存引用，不依赖 Invocation 进入终态。
- 运行数据与业务产品数据分离。通用范围为 Workflow 元数据、Invocation 记录、Checkpoint、Runtime Event、User Event、执行结果等。Session、Conversation、用户与 App 数据由上层定义。具体字段和接口待确认。
- Checkpoint 用于恢复，Runtime Event 用于观测，User Event 用于业务交互；不使用事件历史重建 Core RuntimeState。两种事件保留各自 Core 契约。Checkpoint 由 Host 在稳定边界主动提取，不经过 Event Handler。
- Core 按 DEC-038 直接提供原生 Checkpoint/RuntimeEvent/UserEvent，生成时完成其私有结构转换；不提供 Codec、EventSink 或 record 转换 API。Host 绑定独立同步 Handler 与 runtime_event_level，按需求分发、消费或存储；不需要对 Core 私有状态注册适配器。
- Host 默认提供通用 Codec，统一承担需要持久化/传输的公开 Core 数据及业务对象的编解码；不要求所有消费路径必须编码。对要求时间点稳定性的记录，Host 在恢复执行或事件同步交付返回前完成编码或必要隔离，再进行延迟写入。延迟消费及业务值类型支持属于 Host/调用方职责，具体 Codec API、格式、注册、MemoryStorage 策略和失败处理待详细设计确认。
- 上述 Core 接口变更已获负责人确认但尚待实现/验收，见 [Core External Interface Simplification](https://github.com/lilislight/autoagent-next/blob/728febe55853bc23595ccb653a2343b85bac6093/packages/autoagent-core/docs/requirements/CORE-EXTERNAL-INTERFACE.md)；Host 后续通过 main 同步已验收 Core，不直接合并开发分支。
- Invocation 驻留、待写入数据驻存、历史数据保留是不同问题。Storage 不自行决定何时卸载 Invocation。

待讨论：Memory 事件所有权与编码、数据库 Event 写入与批次模型、缓冲上限及 Backpressure、持久化失败与 flush、实时订阅与历史查询一致性、Checkpoint/Result/Record 的提交边界、数据库连接/事务及扩展方式。未确定具体表结构、接口、默认配置或自动管理策略。

## 4. 上层边界

本地 Server 将 Host API 服务化；Workflow UI 提供通用开发调试视图。CLI 可直接使用 Host 或 Storage，也可通过 Server 控制其他进程。Evaluation 可消费标准执行记录。Coding Agent、Agent App 可嵌入 Host 并自行管理业务数据。未来中心化平台在 Worker 内使用 Host，自行负责 Worker 分配、所有权、路由、租约与故障协调；不在 Host 内提前实现这些能力。上述均为上层独立功能，不属于当前 Host 实现范围。
