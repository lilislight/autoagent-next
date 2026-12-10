# Phase 3.2 需求与验收 — ToolSet

## 1. 目标与基线

基于 agent-rebuild 最新基线 `ef0a086`（已验收 Phase 3.1，已合并简化 Core 并迁移 Agent 兼容代码）实现轻量、独立的 ToolSet。依据 [DESIGN.md](../DESIGN.md) §6.7 与 AD-006。只管理 Tool 实例，不承担执行、权限、调度或持久化。合并简化 Core 后完整测试尚未复验；先核对当前分支及测试基线，报告既有失败，不能将旧基线通过数作为本次验证结果。

## 2. 公开契约

新增 `src/autoagent/agent/tools/toolset.py`，从 `autoagent.agent.tools` 导出 ToolSet，保留 Tool、FunctionTool、tool。

```python
class ToolSet:
    def __init__(self, tools: Iterable[Tool] = ()) -> None: ...
    def add(self, tool: Tool) -> None: ...
    def remove(self, name: str) -> None: ...
    def get(self, name: str) -> Tool | None: ...

    @property
    def definitions(self) -> list[LLMToolDefinition]: ...

    def __iter__(self) -> Iterator[Tool]: ...
    def __len__(self) -> int: ...
```

- 使用普通 dict[str, Tool]，key 为 tool.definition.name，精确名称匹配。支持任意符合 Tool Protocol 的对象，不做运行时协议检查或强制继承。
- 构造和 add 共用注册逻辑。同集合中同名工具（含同一对象重复添加）抛 ValueError，不覆盖原 Tool；不同集合之间不限制同名。remove 缺失抛 KeyError；get 缺失返回 None。显式 remove 后 add 可替换，不增加 replace/upsert。
- 迭代返回 Tool 实例，按注册顺序；len 返回工具数量；definitions 每次返回新的定义列表，按当前注册顺序，直接使用现有定义，不重新生成 Schema 或深拷贝。
- 注册期间名称稳定由开发者保证，不冻结模型、重写名称或重复校验定义。

## 3. 分组、组合与动态修改

独立 ToolSet 作为工具分组，通过 Iterable[Tool] 组合，支持 Python 原生展开、chain 等用法：

```python
filesystem = ToolSet([read_file, write_file])
search = ToolSet([search_web])
tools = ToolSet([*filesystem, *search])
tools.add(get_weather)
tools.remove("search_web")
request = LLMRequest(model="demo", input=messages, tools=tools.definitions)
```

组合得到成员关系独立的新集合，复用原 Tool 实例，名称冲突抛 ValueError。之后修改某个原集合不自动改变组合结果；不引入嵌套分组树、动态组绑定、命名空间或专门 merge API。

修改立即对当前集合生效。已经构建的 LLMRequest 仍使用构建时的定义列表，但执行 ToolCall 时，调用方应从当前 ToolSet 按名称查找。原工具已移除时 get 返回 None；删除后重新注册同名工具时取得当前实现。已查找到的 Tool 引用仍有效，不取消在途调用。ToolSet 不持有请求期集合快照，不负责处理未知工具的错误结果。

## 4. 范围边界

不提供 ainvoke/execute、权限/审批、并行调度、锁、Registry、工具版本、事件、MCP 或 Agent 编排；不修改现有 Models、Provider、FunctionTool、Tool Protocol、Core、依赖或 lockfile。ToolSet 是运行时资源，通过普通闭包/绑定方法等提供给 Workflow。无需序列化 ToolSet 或 Python 函数；必要的 LLMToolDefinition/Call/Result 沿用已有 DTO。不能为兼容旧 Core 重新引入 ValueContract、Frozen 包装、DTO dump/validate 往返或额外复制。

## 5. 验收证据

| 验收项 | 最小证据 |
| --- | --- |
| 集合接口 | 空集合、Iterable 构造（含生成器）、增删查找、长度、注册顺序、definitions 为新列表，复用 Tool 及定义实例 |
| 同名冲突 | 构造、add、组合重复名称均拒绝（含同一对象），原工具不被覆盖；不同集合允许同名；显式移除再添加生效 |
| 分组组合 | 通过独立 ToolSet 的迭代组合；新集合成员独立，复用 Tool 实例；无需专用分组模型 |
| 动态查找 | 构建请求后修改集合，已有请求定义列表不变，新的 definitions 反映当前集合；get 按当前状态查找，验证缺失及移除后同名替换 |
| 集成与 Example | 真实 Core Workflow/Invocation + 现有 HTTPLLMProvider、一个标准 Adapter 与 MockTransport；由 ToolSet.definitions 生成请求工具列表，模型发出 ToolCall 后按当前 ToolSet 查找并执行实际 Tool，结果回传；至少一个动态替换/移除后的真实查找场景。ToolSet 作为运行时资源，不执行内部序列化 |

测试聚焦真实契约，优先扩展既有 Tools 跨包集成与 Example，避免复制整套 MockTransport 或新增不必要的框架。单元测试放包 tests/，跨包验证放根 tests/。可运行 Example 展示分组、组合、动态增删及实际调用。保留 Phase 3.1 等已验收行为。

## 6. 交付

遵守根与包级 AGENTS.md。使用 uv 验证当前合并基线及本阶段：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行受影响的 Example。历史无关 Markdown 格式差异如实记录；当前 Core 合并后如存在不相关失败或接口问题，记录真实证据与建议，不擅自修改已验收模块，不删除仍有效的测试。

编写 `docs/reports/REPORT-PHASE3.2-TOOLSET.md`，记录实现范围、变更、基线/本次实际测试结果、已知限制及未验证事项。提交并 push agent-rebuild；不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews、AGENTS.md；不自行验收或进入 Policy。
