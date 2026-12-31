# Phase 4.1.1 — Host 统一入口与 Workflow 管理

2026-12-31 · 设计已确认，待实施、待验收。依据 [DESIGN §7–8](../DESIGN.md)、[HD-018 至 HD-020](../DECISIONS.md) 和 [ROADMAP §7](../ROADMAP.md)。本阶段替代 Phase 2 的公开 Registry 与注册返回值约定，沿用 [Phase 3](PHASE3.md) 的独立数据层契约。

## 1. 应用入口

Server、CLI 和 Agent App 只需调用 Host 即可注册、浏览和执行 Workflow。Host 负责处理本地注册表与历史记录的差异。应用代码负责构建、更改和版本化 Workflow。

```python
async with Host(workflows=[workflow], storage=MemoryStorage()) as host:
    await host.register(another_workflow)
    page = await host.list_workflows(runnable=True)
    for item in page.items:
        metadata = await host.get_workflow_metadata(item.workflow_id, item.version)
```

- 保留原有 workflows、bindings 参数与启停方式，移除 `registry=`、`host.registry` 和包顶层 `WorkflowRegistry` 导出。复用内部同步注册逻辑。移除对应的外部所有权分支、冗余代理和失效测试假设。
- 新增可选关键字 `storage=None`、`codec=None`。协议和实现仍可独立导入、实例化和注入。不要增加公开的 storage、codec、history 或事件管线属性，不新增 Storage 启停协议。
- Codec 与 Storage 独立。需要通用编解码且未指定实现时使用 DefaultCodec。Workflow 静态描述沿用已有 JSON 兼容提取逻辑，两种模式均无需通用 Codec。无存储时即使传入 Codec 也不自动转换运行数据。展示层可自行使用 Codec，Host 不提供 encode、decode、json_view。
- 以下三个方法均为异步，遵守现有运行态及事件循环检查。无 `get_workflow`、`get_workflow_ir`、独立历史列表或按节点、边逐个转发的方法。业务方不通过 Host 取得原始定义或可执行 IR。

| 能力 | 默认无 Storage | 显式提供 Storage |
| --- | --- | --- |
| 注册 | 本地校验后发布 | 本地校验、保存 Metadata、发布 |
| 列表与详情 | 仅当前注册项 | 当前与历史并集 |
| 创建 Invocation | 仅当前注册项 | 仅当前注册项 |
| 执行、控制、观察、原生结果 | 沿用 Phase 2 | 本阶段同左，尚不写 Invocation 或事件 |

## 2. 注册

`await host.register(workflow) -> None` 接受 Workflow 或 WorkflowIR。构造时传入的初始定义在 start 时按同一规则处理。

1. 以 `(workflow_id, version)` 为键。当前已注册或同批重复，即使内容相同也抛 WorkflowAlreadyRegisteredError。不同版本可以共存，不覆盖、不注销、不推断最新版本。
2. Workflow 交给 Core 编译一次，IR 直接复用。只提取一次静态 Metadata，复用于 Registry 与 WorkflowRecord，避免再次从 IR 提取。注册后只保留执行需要的 IR 和描述数据，清除初始列表对原始 Workflow 的额外引用。定义变更由调用方使用新版本重新注册。
3. 配置 Storage 时直接调用 `save_workflow(record)`，不先读再写。沿用 Storage 的原子判断，历史同键同结构幂等且不改写保存时间，结构冲突抛既有存储冲突异常。不得持久化 IR、Callable 或动态 runnable。
4. 初始批次先完成全部本地检查和准备，再逐条保存，最后一次发布。失败不进入运行态、不发布该批次。已成功的单条历史写入允许保留，重试可幂等复用，无需跨记录事务或补偿删除。
5. 动态注册保存失败向调用方报告，已有项不变。持久化等待期间不能通过该注册创建 Invocation，也不能把未发布项标为可运行。并发同键注册至多一次成功。关闭开始后不得再发布新项。沿用已有生命周期，不重写执行状态机。

## 3. 查询

### 3.1 轻量列表

`await host.list_workflows(*, workflow_id=None, runnable=None, limit=50, cursor=None)`

- 返回 Page，items 为统一的 Host 轻量摘要，至少有 workflow_id、version、runnable。复用既有摘要信息，区分 Host 视图与 Storage 的 WorkflowSummary，不改写已验收的存储模型，不虚构历史时间。
- 当前项与历史项按键去重，当前优先。runnable 表示本 Host 已注册该版本，与历史是否存在无关。仅历史项为 False。无存储时筛选 False 返回空页。
- workflow_id 精确匹配。runnable 为 None 时包含全部，否则按合并后的标记筛选。按键升序，先去重筛选再分页。游标对调用方不透明，指向已返回末项，末页 next_cursor 为 None。
- 按需读取存储摘要页，重复或过滤导致不足时继续读取，直到填满或耗尽。不得把后端某页直接当作合并页，不预载全部历史，不为列表加载完整 Metadata。沿用 Phase 3 的 limit、游标校验与稳定翻页约定。

### 3.2 静态详情

`await host.get_workflow_metadata(workflow_id, version=None)`

按完整键优先返回已注册描述，缺失时才查询已配置的历史。两种来源提供相同形状、独立于内部状态的静态 Metadata。复用 Phase 1 已有的图、Workflow、Node、Edge、Group、入口输入及 Schema 信息。修改返回内容不得污染后续查询。读取历史不注册定义，不从描述恢复代码。存储查询失败不得伪装成未找到或完整的空列表。

省略版本时按操作范围对版本去重，零个候选抛 WorkflowNotFoundError，多个抛 AmbiguousWorkflowVersionError。显式版本在该范围缺失也抛 WorkflowNotFoundError。

| 本地注册 | 历史 | 省略版本查详情 | 省略版本创建 Invocation |
| --- | --- | --- | --- |
| v1 | v1 | v1 | v1 |
| v2 | v1、v2 | 版本歧义 | v2 |
| 无 | v1 | v1 | 未找到 |
| v1、v2 | 无 | 版本歧义 | 版本歧义 |

## 4. 实施范围与验收

仅修改 autoagent-host 相关实现、测试、示例及实施报告。保留独立数据层测试和 Phase 2 控制、bindings、submit、wait、watch、原生结果与终态驻留行为。不实现 Invocation 自动保存或合并查询、Checkpoint 管理、卸载加载、数据库、事件写入、Server 或 UI。不改 Core 和 Agent。

- 验证包导出、构造参数、注册返回值和组件隐藏。覆盖启动与动态注册、原始 Workflow 引用释放、IR 复用、编译失败、同批重复、并发同键和关闭期间的写入。
- 无存储使用可检测调用的 Codec 和原生业务对象，确认不触发编码或解码。显式 MemoryStorage 在两个 Host 间复用，验证历史可见、不可执行、重新注册幂等和结构冲突。
- 用可控的异步 Storage 模拟阻塞、读写异常和批次中途失败。核对失败隔离、历史部分成功与重试，验证注册不依赖历史预读。
- 覆盖上表、显式版本、详情修改隔离、跨页去重、筛选补页、前插不重复及末页，验证列表不读取完整图。保留现有跨 Loop 和未启动访问测试。
- 运行 `uv run --locked pytest -W error packages/autoagent-host/tests`，按仓库要求执行隔离测试、Ruff 与构建。报告列出公开 API 变更、验证命令、结果和未验证项。提交实施报告后等待正式验收。
