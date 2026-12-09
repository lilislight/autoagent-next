# Phase 3 实现与验证报告 — 工具与权限策略（`tools`）

> 状态：已完成实现、可执行示例、回归测试及阶段验证，待项目负责人评审验收。
>
> 基线提交：`e5d97e5`（`agent` 分支）
>
> 依据文档：`DESIGN.md` §4.3 / §4.6 / §5 / §6、`DECISIONS.md` AD-005–007、`docs/requirements/PHASE3.md`、`docs/reviews/PHASE3-DESIGN-REVIEW.md`。

---

## 1. 目录结构与实际公开 API

### 1.1 新增与变更目录

```text
packages/autoagent-agent/
├── src/autoagent/agent/
│   ├── models/
│   │   ├── __init__.py          # 移除 ToolOutput 导出
│   │   ├── items.py             # 移除 LLMToolResult.structured_content 与 metadata
│   │   └── (已删除) tool.py      # 删除旧 models.ToolOutput
│   ├── providers/
│   │   ├── openai_chat.py       # _encode_tool_result 仅消费 content，移除 structured_content fallback
│   │   └── openai_responses.py  # _encode_tool_result 仅消费 content，移除 structured_content fallback
│   └── tools/
│       ├── __init__.py          # 公开 API 导出
│       ├── _json.py             # 内部严格 JSON 解析、有限数校验、深拷贝与编码工具
│       ├── policy.py            # ToolDecision、ToolOperation、Condition、ToolPolicy 等
│       ├── tool.py              # Tool Protocol、FunctionTool、@tool、PreparedToolCall 与组合函数
│       └── toolset.py           # 纯可变工具集合 ToolSet
├── examples/
│   ├── basic_tools.py           # 普通函数、@tool、绑定方法、同步/异步、Pydantic 参数
│   ├── outputs_and_errors.py    # 普通/多模态返回与统一面向模型错误处理
│   ├── toolset.py               # ToolSet 注册、独立 Tool、显式替换/删除与纯边界
│   ├── policies.py              # 共享声明式 Policy、explain、sync/async 函数式策略与动态绑定
│   ├── operation_policy.py      # 自定义 Operation resolver/schema、多目标独立评估与远程风格 Tool
│   └── authorized_call.py       # 端到端 ToolSet -> prepare -> policy -> execute -> Provider 编码
└── tests/
    ├── test_models_content_and_items.py         # 更新输出契约回归并验证旧字段拒绝
    ├── test_providers_openai_chat.py            # 更新 LLMToolResult 用例为 content
    ├── test_tools_function_and_outputs.py       # FunctionTool、@tool、签名/别名/返回与错误回归
    ├── test_tools_toolset.py                    # ToolSet 契约与隔离回归
    ├── test_tools_policy.py                     # 迁移 V2 条件语义、JSON 往返与 explain 回归
    └── test_tools_composition_and_operations.py # 一次准备复用、Operation、并发、远程 Tool 与导入隔离
```

> 说明：`src/autoagent/agent/__init__.py` 保持极简（仅导出 `__version__`），未新增 `src/autoagent/__init__.py`，未修改 `packages/autoagent-core/`，未新增任何第三方依赖（继续仅依赖 `autoagent-core`、`httpx`、`pydantic`）。

### 1.2 公开 API 一览（`autoagent.agent.tools`）

| 类别 | 公开符号 | 说明 |
| --- | --- | --- |
| 统一契约与本地适配 | `Tool`、`FunctionTool`、`tool`、`as_tool` | `Tool` 为 `@runtime_checkable Protocol`（`definition`、`policy`、`ainvoke`）；`FunctionTool` 与 `@tool` 适配普通函数、绑定方法、可调用对象、`functools.partial` |
| 准备、评估与执行组合 | `PreparedToolCall`、`prepare_tool_call`、`evaluate_tool_policy`、`execute_tool_call` | 显式一次准备复用链路，无隐式 `call_id` 缓存，并发调用零串扰 |
| 纯工具集合 | `ToolSet` | 基于 `dict[str, Tool]`，按 `definition.name` 唯一索引，支持 `add`/`replace`/`remove`/`get`/`definitions` 与标准字典查找/遍历，无执行与权限职责 |
| 权限决策与操作 | `ToolDecision`、`ToolDecisionAction`、`ToolOperation`、`ToolOperationResolver`、`combine_decisions` | `allow` / `ask` / `deny` 决策、`deny > ask > allow` 合并、可选业务操作描述 |
| 声明式规则引擎 | `FieldCondition`、`AllCondition`、`AnyCondition`、`NotCondition`、`ItemCondition`、`Condition`、`ToolPolicyRule`、`MatchedPolicyRule`、`ToolPolicyExplanation`、`ToolPolicy`、`ToolPolicyCallable`、`ToolPolicyLike` | 不可变声明式策略，支持 Python / dict / JSON 往返、`evaluate`、`explain` 与直接调用 |

---

## 2. 关键设计与实现说明

### 2.1 3.1 输出契约迁移

- 删除 `models/tool.py`（`ToolOutput`）及 `models/__init__.py` 中的导出。
- `LLMToolResult` 仅保留 `type`、`call_id`、`name`、`content: tuple[LLMContent, ...] = ()`、`is_error: bool = False`、`id`、`native`，通过基类 `extra="forbid"` 严格拒绝旧字段 `structured_content` 与 `metadata`。
- `OpenAIChatCompletionsAdapter._encode_tool_result` 与 `OpenAIResponsesAdapter._encode_tool_result` 仅读取 `item.content`，空 `content` 编码为 `""`，不再存在 `structured_content` fallback，且不向 OpenAI wire 格式注入额外 `is_error` 字段；多模态工具结果在 Responses 中编码为内容块数组，在 Chat Completions 中由 Provider 明确抛出 `ProviderUnsupportedError`。

### 2.2 参数准备、权限评估与执行组合（一次准备复用）

为满足 `PHASE3.md` §6.3 的单次准备复用要求，同时不向 `ToolSet` 引入执行/权限职责、不在 `Tool` 实例上按 `call_id` 缓存隐式状态、且不强迫非 `FunctionTool` 实现继承本地函数逻辑，采用最小不可变值 `PreparedToolCall` 与三个显式公开函数组合：

```python
prepared = prepare_tool_call(selected_tool, call)
if prepared.error is not None:
    return prepared.error

decision = await evaluate_tool_policy(
    selected_tool, prepared, context={"role": "editor"}
)
if decision.action == "allow":
    result = await execute_tool_call(selected_tool, prepared)
```

- **单次准备复用**：`FunctionTool.prepare(call)` 对 `call.arguments` 仅执行一次严格 JSON 解析（拒绝重复键、非对象根、NaN/Infinity）与一次 Pydantic `model_validate`，同时产出用于权限评估的 `arguments: dict[str, JsonValue]`（经 `model_dump(mode="json", by_alias=True)` 生成，包含默认值、类型转换、validator 与 serializer 结果）和用于执行的内部 Python kwargs 载荷。`FunctionTool.ainvoke(call)` 与授权组合路径共享同一 `prepare` + `ainvoke_prepared` 实现。
- **实例身份绑定与并发隔离**：`PreparedToolCall` 记录对应的 `Tool` 对象引用（私有槽位 `_tool`），`evaluate_tool_policy` 与 `execute_tool_call` 均校验实例身份匹配，防止跨实例或同名替换后的误用；并发调用各自持有独立的局部 `PreparedToolCall`，无共享可变状态。
- **Facts 隔离**：`evaluate_tool_policy` 在单次求值开始时捕获一次当前 `tool.policy` 引用，并为每次（及每个 Operation）评估构造深拷贝的独立 `facts`（`tool`、`args`、`context` 及可选 `operation`）；函数式策略修改 `facts` 不会污染 `PreparedToolCall` 或 handler 实际参数。`context` 在入口校验为有限 JSON 兼容映射，拒绝服务对象混入。
- **非 `FunctionTool` 独立工具扩展与替代方案权衡**：
  - 最小自定义 `Tool`（如未来轻量远程/MCP 工具）只需实现 `definition`、`policy` 与 `ainvoke`：`prepare_tool_call` 会默认解析并验证 JSON 对象参数，`execute_tool_call` 回退调用 `tool.ainvoke(prepared.call)`。
  - 需要自定义单次参数标准化/校验的独立 `Tool`（如带远程 schema 校验的 `MCPTool`）可按鸭子类型可选实现 `prepare(call) -> PreparedToolCall` 与 `ainvoke_prepared(prepared) -> LLMToolResult`，无需继承 `FunctionTool`，也不改变 `Tool` Protocol 的最小必选契约（已在 `test_custom_non_function_tool_with_custom_prepare_reuses_preparation` 离线验证）。
  - *替代方案对比*：曾考虑强制所有 `Tool` 实现 `prepare`/`ainvoke_prepared` 或引入公开 `ToolExecutor` 类，但前者加重简单远程工具负担，后者属于过度封装；当前“最小 Protocol + 可选准备钩子 + 三个纯组合函数”的方案最简洁且语义明确。

### 2.3 `FunctionTool`、返回转换与错误处理细节

- **签名与注解**：支持普通函数、绑定方法、`@tool` 装饰函数/方法、可调用对象与 `functools.partial`；缺省注解参数按 `Any` 处理，容器不强制元素类型，支持嵌套 Pydantic、默认值、`Field(default_factory=...)`、`Annotated[..., Field(...)]`、普通类型转换、`StrictInt`、`_` 前缀及 `BaseModel` 保留名参数（自动使用内部字段名 + alias 映射）、`**kwargs`（自动放开 `extra="allow"`）；明确拒绝 positional-only（`/`）、`*args`、生成器与异步生成器。仅解析参数注解、忽略返回注解（即使返回注解依赖 `TYPE_CHECKING` 也不报错），并在 `from __future__ import annotations` 场景下支持局部类型/validator 解析。
- **返回转换规则**：
  - `str` → 单 `TextContent`（原样保留，即使内容含 `"Error: ..."` 仍为 `is_error=False`）。
  - 单个 `LLMContent` → 直接作为单元素元组保留。
  - 非空序列若包含任意 `LLMContent` → 按原序逐项保留 `LLMContent`，同序列中混入的普通值转为 `TextContent`（`str` 原文，其余严格 JSON 编码），绝不静默丢弃媒体块；空序列 `[]`/`()` 与纯普通值序列按普通 JSON 数组编码为单 `TextContent`（如 `"[]"`、`"[1, 2]"`）。
  - 其余普通值（`dict`/`int`/`float`/`bool`/`None`/`BaseModel` 等）→ 经 `pydantic_core.to_jsonable_python` + `json.dumps(..., allow_nan=False)` 转为单 `TextContent`（`None` 为 `"null"`）。
  - 不可转换对象或非有限浮点数（`NaN`/`Infinity`）→ 统一转为执行错误 `LLMToolResult(is_error=True)`。
- **错误与取消语义**：仅面向模型产生参数错误与执行错误两类 `LLMToolResult(is_error=True)`；Pydantic 错误关闭 `include_input=False` 以避免回显原始敏感参数，handler 异常仅输出异常类型与简短消息、不包含 traceback；`asyncio.CancelledError`、`KeyboardInterrupt`、`SystemExit` 及策略/resolver 故障均直接向上传播，绝不吞并或回退为 `allow`。

### 2.4 `ToolOperation` Resolver 与 Schema 约定

- `operation_resolver` 签名为 `(args: dict[str, JsonValue]) -> ToolOperation | Sequence[ToolOperation] | None`（支持同步或异步返回），接收经一次准备后的有效 JSON 参数深拷贝；工具自身资源（如路径映射、区域表）通过闭包或绑定方法 `self` 持有。
- 当 `tool.policy is None` 时，`evaluate_tool_policy` 直接返回 `ToolDecision(action="allow")`；当 `tool.policy` 非空且存在 `operation_resolver` 时，先解析操作：
  - 返回 `0` 个操作（`None` 或空序列）：仍以不含 `"operation"` 键的 `facts` 对 `tool`/`args`/`context` 求值一次。
  - 返回 `N >= 1` 个操作：逐项独立构造含单条 `operation` 的 `facts` 并求值，再经 `combine_decisions` 按 `deny > ask > allow` 合并（防止跨 Operation 属性混匹配）。
  - 返回非 `ToolOperation` 或抛出异常：直接报错中断，绝不回退 `allow` 或执行 handler。
- `operation_schema` 为可选 JSON Schema 映射（供权限规则编辑器使用），返回深拷贝且严格与 `definition.parameters` 分离，不发往 LLM。

---

## 3. 可执行 Examples 运行记录

全部 6 个主题示例均位于 `packages/autoagent-agent/examples/`，仅使用公开 API，无网络/真实 LLM/文件系统/宿主依赖，全部以退出码 `0` 通过：

| 示例文件 | 执行命令 | 退出状态 | 实际输出摘要 |
| --- | --- | --- | --- |
| `basic_tools.py` | `uv run python packages/autoagent-agent/examples/basic_tools.py` | `0` | `Registered tools: ['add', 'search_notes', 'check_stock']`；`[add] 11`；`[search_notes] {"query": "tools", "tag": "phase3", "min_score": 0.8, "limit": 3}`；`[check_stock]` 同线程执行；`[override] search_v2 -> Overridden description.` |
| `outputs_and_errors.py` | `uv run python packages/autoagent-agent/examples/outputs_and_errors.py` | `0` | `[str] False Error: this is normal text output`；`[json] {"ok": true, "items": [1, 2]} [] null`；`[multimodal] ['text', 'image']`；`[invalid-args]` 未进 handler；`[handler-error] Tool execution failed (RuntimeError): ...`；`[unconvertible]` 转为 `is_error=True` |
| `toolset.py` | `uv run python packages/autoagent-agent/examples/toolset.py` | `0` | `[initial] ['ping', 'remote_weather']`；`[duplicate-rejected] Duplicate tool name: 'remote_weather'`；`[after-replace] Tokyo: 22F`；`[after-remove] ['remote_weather']`；`[after-add] ['remote_weather', 'ping_v2']` |
| `policies.py` | `uv run python packages/autoagent-agent/examples/policies.py` | `0` | `[explain-deny]` 报告匹配规则与 `default_used: False`；`[explain-default]` 报告 `default_used: True`；`[shared] tool_a= deny tool_b= ask`；`[sync-callable] deny`；`[async-callable] ask`；`[unbound] allow` |
| `operation_policy.py` | `uv run python packages/autoagent-agent/examples/operation_policy.py` | `0` | `[schema-separated] llm_params= ['source', 'destination']`；`[independent-ops-ask] ask`（不跨 Operation 误触发 deny）；`[independent-ops-deny] deny`；`[remote-no-operation] deny` |
| `authorized_call.py` | `uv run python packages/autoagent-agent/examples/authorized_call.py` | `0` | `[invalid]` 阻断；`[deny]`/`[ask]` 不进 handler 且计数 validator/factory 各运行 1 次；`[allow]` 单次准备复用并产出 `tag: "req-3"`；`[swapped-policy] deny`；`[provider-encoded]` 同时离线编码进 OpenAI Chat 与 Responses 请求 |

---

## 4. 阶段验证结果

全部验证命令均在仓库根目录通过 `uv` 实际执行（Python 3.12.16、`pytest 9.2.0`、`ruff 0.17.6`、`pydantic 2.14.4`）：

| 验证命令 | 结果 | 说明 |
| --- | --- | --- |
| `uv sync --all-packages` | 通过（exit 0） | 锁文件与环境无漂移 |
| `uv run pytest packages/autoagent-agent/tests` | 通过（129 passed, 0 warnings） | 含 Phase 1/2 迁移后 74 项 + Phase 3 新增 55 项 |
| `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（129 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| `uv run pytest` | 通过（458 passed, 0 warnings） | `autoagent-agent` 129 项 + `autoagent-core` 329 项全部通过 |
| `uv run ruff check .` | 通过（All checks passed!） | 全仓库 0 lint 问题 |
| `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples` | 通过（40 files already formatted） | 本轮新增/修改代码与示例全部符合格式规范 |
| `uv run ruff format --check .` | 退出码 1（4 处既有只读文档差异） | 见下方披露，未改动任何只读文档 |
| `uv build --package autoagent-agent` | 通过（sdist + wheel） | 验证 wheel 含 `autoagent/agent/tools/`、`py.typed`，不含 `autoagent/__init__.py` 与已删除的 `models/tool.py` |
| 6 个可执行 `examples/*.py`（含 `-W error`） | 全部通过（exit 0） | 0 警告、全部断言通过 |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 4 个文件均为本轮只读或无关文档内的 Markdown 代码块格式差异（`packages/autoagent-agent/docs/requirements/PHASE3.md`、`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`）。按仓库规则未做无关清理。

---

## 5. V2 参考与取舍说明

| V2 参考来源（`63a22a0b`） | 保留的语义 | 舍弃的内容与原因 |
| --- | --- | --- |
| `definition.py` / `decorator.py` | `@tool` 仅挂载元数据不改变原函数行为；参数模型驱动 JSON Schema；`_` 前缀参数用内部名 + alias；docstring 默认描述 | 舍弃强制全部参数/返回类型注解与递归类型黑名单；舍弃返回输出二次序列化校验；放开 `strict` 仅作为 Provider Schema 声明而非本地强制严格模式 |
| `execution.py` | 一次准备同时产出 Python 参数与 JSON 事实；拒绝重复 JSON 键、非对象、非有限数；Pydantic 错位定位且不回显原始输入 | 舍弃双重 JSON 解析、`ToolOutput`、`ToolBusinessError`/`ToolOutputError` 异常树、`run_sync`/线程池切换、`ToolContext` 与 `ContextVar` 注入 |
| `toolset.py` | 一次准备结果复用给策略与执行 | 舍弃 `ToolSet` 的执行（`invoke`/`ainvoke`/`astream`）、权限检查（`check`/`acheck`）、`_BoundTool`、Hooks、审批请求绑定与 `Operator` 耦合 |
| `tool_policy.py` / `test_agent_tool_policy.py` | 路径解析（点号、非负索引、JSON 引号键、相对 `$`）、全部操作符、严格 JSON 类型比较、缺失与 `null` 区分、`glob`（`*` vs `**`）、`regex` flags、`all`/`any`/`not`/`any_item`/`all_items`、`explain`、`combine_decisions` | 舍弃硬编码 `_ROOTS` 与 `context` 字段白名单、任意深度/节点/文本尺寸上限、以及强耦合 `pyyaml` 与第三方 `regex` 依赖 |
| `permissions.py` / `operations.py` | 精简 `ToolDecision(action, reason)`、`ToolOperation(action, resource, attributes)` 与 `combine_decisions` | 舍弃 `ToolApproval`、`ToolApprovalRequest`、`ToolApprovalRequired`、`ToolPreflight` 与 `ToolOperationPolicy` 适配类 |

---

## 6. 已知限制、未决边界与待确认事项

### 6.1 已确认的阶段边界（非本阶段范围）

1. **审批、挂起与恢复**：`ask` 仅返回 `ToolDecision(action="ask", reason=...)` 并阻止执行；不实现 `ApprovalMode`、审批请求签名/持久化、或 Core Workflow Wait/Resume。未来编排在外部批准后恢复执行时，必须重新核对工具身份、有效参数、当前策略与资源状态，不得凭过期 `allow` 直接放行。
2. **资源安全与 TOCTOU**：本模块不是安全沙箱。`operation_resolver` 仅描述工具拟访问的逻辑目标；真实文件/命令工具在后续阶段仍需自行防范符号链接逃逸、路径竞争（TOCTOU）及运行时动态发现资源带来的越权问题。
3. **跨线程与持久化**：`tool.policy` 为普通实例属性替换，单次 `evaluate_tool_policy` 捕获一次引用；不提供跨线程锁同步、多进程广播或策略持久化存储。

### 6.2 实现级未验证风险与可选改进

1. **不可信正则的 ReDoS 防护（未验证风险）**：本阶段按最小依赖原则使用 Python 标准库 `re`（未引入第三方 `regex` C 扩展包，也未引入 `pyyaml`）。虽然 `ToolPolicy._evaluate_with_details` 已确保匹配抛出 `TimeoutError` 时安全返回 `deny`（不回退 `allow`），但标准库 `re.Pattern.search` 本身不支持内置超时参数；若未来需要加载来自完全不可信外部来源的复杂正则规则，建议届时评估引入支持超时的正则引擎（如 `regex`）或在配置入口限制正则复杂度。
2. **YAML 策略加载（可选扩展）**：按 `PHASE3.md` §5.1 未新增 `pyyaml` 依赖；调用方可使用安全 YAML 解析器（禁止 alias/自定义 tag、校验唯一键与有限 JSON）转为 `dict` 后调用 `ToolPolicy.from_dict`。
3. **`alias` / `field_serializer` 与策略字段名对应**：当前 `FunctionTool.prepare` 使用 `model_dump(mode="json", by_alias=True)` 生成 `facts["args"]`，使其与发给 LLM 的 `definition.parameters` 字段名保持一致；若用户在嵌套模型上定义了脱敏 `field_serializer`（如将密钥序列化为 `"***"`），策略看到的是序列化后的 JSON 值，而 handler 收到原 Python 对象。该语义已纳入回归测试（`test_parameter_annotations_aliases_validators_and_kwargs`）并在此明确披露。
