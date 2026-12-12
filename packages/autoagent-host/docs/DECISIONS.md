# AutoAgent Host — 设计决策

## HD-001 — 独立 Worker 运行管理 SDK

**状态：总体方向已确认。**

Host 与 Core、Agent 分包，依赖 Core，不依赖 Agent、Server 或 UI。Registry、Invocation、Storage、Events、Query、Lifecycle 属于 Host 的逻辑职责。Host 面向单 Worker；不承担跨 Worker 调度、Session、用户或产品业务。

原因：本地工具、独立应用与未来平台都可复用标准执行管理和执行数据能力，而不必引入 HTTP 或产品框架。

## HD-002 — Storage 与 Host 同包

**状态：总体方向已确认，详细契约待讨论。**

Storage 保持独立功能边界和独立使用能力，暂不拆包。默认 Memory 模式保留历史；数据库方向为 SQLAlchemy ORM，支持 SQLite/PostgreSQL。数据库模式不需要完整内存历史副本。执行对象驻留、Event 写入缓冲与历史记录保留分开管理。Checkpoint 与两种 Event 各自独立，不继承 V2 State Operation / Recovery Journal。

原因：复用标准数据能力而不过度拆包，避免 V2 中运行聚合与数据库副本的耦合。

Memory 对象所有权、Writer/Buffer、异常处理与查询一致性等具体机制尚未确认。

## HD-003 — 独立 Package 分支与 main 集成

**状态：负责人已确认。**

Host 分支从已验收 Core 合入后的 main 创建。各 Package 独立开发并在验收后合并回 main；其他 Package 通过 main 同步已验收能力，不直接合并其他开发分支。Host 的开发基线为 `227171c41b5fe71ef22320b78a3e7cc876987bb6`。本次只初始化工程，不实施未确认的功能。
