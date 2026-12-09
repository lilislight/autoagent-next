# Phase 3 实现与验证报告 — 工具与权限策略（`tools`）

> 状态：已完成 Phase 3 实现及合并复审（`PHASE3-IMPLEMENTATION-REVIEW.md` §4–6）全部修复（R1、R6、R7、R8/R4、R9/R3），已复跑全部测试、示例与包验证，待最终代码复审与负责人验收。
>
> 基线提交：`e5d97e5`（设计定稿）→ `da37d0e`（初轮实现）→ `448f50b`（合并复审文档）
>
> 依据文档：`DESIGN.md` §4.3 / §4.6 / §5 / §6、`DECISIONS.md` AD-005–007、`docs/requirements/PHASE3.md`、`docs/reviews/PHASE3-DESIGN-REVIEW.md`、`docs/reviews/PHASE3-IMPLEMENTATION-REVIEW.md`（§4–6）。

---

## 1. 目录结构与实际公开 API

### 1.1 新增与变更目录

```text
packages/autoagent-agent/
├── pyproject.toml               # 经 uv 新增 regex 与 jsonschema 依赖（同步更新根 uv.lock）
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
│       ├── _json.py             # 严格 JSON 解析、有限数校验、真实参数事实投影与无远程取回的 JSON Schema 校验
│       ├── policy.py            # ToolDecision、ToolOperation、Condition（regex 超时保护）、ToolPolicy 等
│       ├── tool.py              # Tool Protocol、FunctionTool、@tool、PreparedToolCall 与组合函数
│       └── toolset.py           # 纯可变工具集合 ToolSet
├── examples/
│   ├── basic_tools.py           # 普通函数、@tool、绑定方法、同步/异步、Pydantic 参数
│   ├── outputs_and_errors.py    # 普通/多模态返回与统一面向模型错误处理
│   ├── toolset.py               # ToolSet 注册、独立 Tool、显式替换/删除与纯边界
│   ├── policies.py              # 共享声明式 Policy、explain、sync/async 函数式策略与动态绑定
│   ├── operation_policy.py      # 自定义 Operation resolver/schema、独立评估与无 custom prepare 远程 Tool Schema 校验
│   └── authorized_call.py       # 端到端 ToolSet -> prepare -> policy -> execute（含 serializer 防绕过、配对远程 Tool）-> Provider 编码
└── tests/
    ├── test_models_content_and_items.py         # 输出契约迁移与旧字段拒绝回归
    ├── test_providers_openai_chat.py            # LLMToolResult 编码用例更新
    ├── test_tools_function_and_outputs.py       # FunctionTool、@tool、签名/别名/typed **kwargs/返回与错误回归
    ├── test_tools_toolset.py                    # ToolSet 契约与隔离回归
    ├── test_tools_policy.py                     # V2 条件语义、真实病理正则超时、R2 现状记录与 JSON 往返回归
    └── test_tools_composition_and_operations.py # R6/R7/R8(R4)、单次准备复用、Operation、并发、远程 Tool 与导入隔离
```

> 说明：`src/autoagent/agent/__init__.py` 保持极简（仅导出 `__version__`），未新增 `src/autoagent/__init__.py`，未修改 `packages/autoagent-core/`。

### 1.2 依赖变动说明

按 `PHASE3-IMPLEMENTATION-REVIEW.md` §5.1（R1）与 §5.4（R8），经 `uv add --package autoagent-agent` 在 `packages/autoagent-agent/pyproject.toml` 与根 `uv.lock` 新增两项必要依赖：

| 依赖 | 版本约束 | 引入目的 | 导入隔离 |
| --- | --- | --- | --- |
| `regex` | `>=2024.11.6`（锁 `2026.12.8`） | 恢复 V2 `FieldCondition` 对 `regex` / `glob` 的真实限时匹配（`timeout=0.025`），防止不可信参数触发回溯阻塞事件循环 | 仅在 `autoagent.agent.tools.policy` 使用；`import autoagent.agent` / `autoagent.agent.models` 不导入 `regex` |
| `jsonschema` | `>=4.23,<5`（锁 `4.26.0`，附带 `referencing==0.37.0`） | 为未实现自定义 `prepare` 的独立/远程 `Tool` 默认授权路径提供基于 `definition.parameters` 的真实 JSON Schema 校验，且通过 `referencing.Registry` 禁止未授权远程 `$ref` 拉取 | 在 `_json.validate_against_json_schema` 内懒导入；`import autoagent.agent` / `models` / `tools` 均不急加载 `jsonschema` |

未引入 `pyyaml` 等任何无关依赖。

### 1.3 公开 API 一览（`autoagent.agent.tools`）

公开符号集合与初轮实现保持完全一致（无新增管理器/继承树/破坏性 API 变更）：

| 类别 | 公开符号 | 说明 |
| --- | --- | --- |
| 统一契约与本地适配 | `Tool`、`FunctionTool`、`tool`、`as_tool` | `Tool` 为 `@runtime_checkable Protocol`（`definition`、`policy`、`ainvoke`）；`FunctionTool` 与 `@tool` 适配普通函数、绑定方法、可调用对象、`functools.partial` |
| 准备、评估与执行组合 | `PreparedToolCall`、`prepare_tool_call`、`evaluate_tool_policy`、`execute_tool_call` | 显式一次准备复用链路，无隐式 `call_id` 缓存，并发调用零串扰 |
| 纯工具集合 | `ToolSet` | 基于 `dict[str, Tool]`，按 `definition.name` 唯一索引，支持 `add`/`replace`/`remove`/`get`/`definitions` 与标准字典查找/遍历，无执行与权限职责 |
| 权限决策与操作 | `ToolDecision`、`ToolDecisionAction`、`ToolOperation`、`ToolOperationResolver`、`combine_decisions` | `allow` / `ask` / `deny` 决策、`deny > ask > allow` 合并、可选业务操作描述 |
| 声明式规则引擎 | `FieldCondition`、`AllCondition`、`AnyCondition`、`NotCondition`、`ItemCondition`、`Condition`、`ToolPolicyRule`、`MatchedPolicyRule`、`ToolPolicyExplanation`、`ToolPolicy`、`ToolPolicyCallable`、`ToolPolicyLike` | 不可变声明式策略，支持 Python / dict / JSON 往返、`evaluate`、`explain` 与直接调用 |

---

## 2. 评审修复逐项说明（对应 `PHASE3-IMPLEMENTATION-REVIEW.md` §4–6）

### 2.1 R1 — 恢复真实的 regex / glob 超时保护

- **根因**：初轮实现改用标准库 `re.Pattern.search`，不支持超时参数；`ToolPolicy` 的 `except TimeoutError` 分支仅能由测试 Mock 触发，面对不可信模型参数时的病理回溯无法真正中止。
- **修改**：
  - 通过 `uv` 添加 `regex>=2024.11.6` 依赖。
  - 在 `tools/policy.py` 中使用 `regex.compile` 编译 `regex` 与 `glob` 模式，并以 `self._pattern.search(actual, timeout=0.025)` 执行匹配（与 V2 `tool_policy.py` 一致）；超时后捕获 `TimeoutError` 并返回 `ToolDecision(action="deny", reason="Policy pattern evaluation timed out.")`，`explain()` 复用同一路径且 `default_used=False`。
- **回归验证**：`test_tools_policy.py::test_regex_flags_and_real_timeout_never_allows` 直接执行真实病理回溯模式 `r"(a|aa)+b"` 匹配 `"a" * 40 + "c"`（无 Mock），在 `< 1.0s`（实测约 25ms）内返回 `deny`；保留正常匹配、flags 与 `glob` 回归。
- **API 影响**：无公开签名变化；新增 `regex` 依赖。

### 2.2 R6 — 权限事实严格对应实际有效参数

- **根因**：初轮 `FunctionTool.prepare` 调用 `validated.model_dump(mode="json", by_alias=True)` 生成 `facts["args"]`，导致 `@field_serializer`、`@model_serializer`、`serialization_alias`、`Field(exclude=True)` 可改写或隐去 handler 实际接收的安全相关参数。
- **修改**：
  - 在 `tools/_json.py` 新增 `input_field_key` 与 `project_policy_fact`，直接从已校验的 Python 值（含递归 `BaseModel.model_fields`、`model_extra`、`dataclass`、容器、`Enum` 与常见不可变标准库标量类型如 `Path`/`UUID`/`datetime`/`Decimal`/`ipaddress`）投影出忠实的 JSON 事实，**完全绕过** Pydantic 输出 serializer、`serialization_alias` 与 `exclude=True`。
  - **字段路径投影约定**：
    - 顶层参数与嵌套 `BaseModel` 字段均按输入键名投影：`validation_alias`（若为 `str`）> `alias`（若为 `str`）> Python 字段/参数名；绝不使用 `serialization_alias`，且保留 `Field(exclude=True)` 字段。
    - `FunctionTool` 生成 JSON Schema 时显式使用 `model_json_schema(by_alias=True, mode="validation")`，保证 `definition.parameters` 与 `facts["args"]` 字段名一致。
  - 将 `FunctionTool._validate_call` 与 `_execute_kwargs` 拆分为共享内部步骤：`prepare()` 在单次验证后做事实投影（遇确实无法忠实投影的自定义对象抛出 `TypeError`，绝不静默丢弃或伪造字段）；可信直接执行入口 `ainvoke()` 无需策略事实时不强行触发投影，不影响合法非 JSON 校验产物的直接调用。
- **回归验证**：
  - 修正 `test_tools_function_and_outputs.py::test_parameter_annotations_aliases_validators_and_kwargs`，断言 `payload.token == "real-secret"` 且普通 `_SecretPayload.model_dump()` 仍保留 `"***"` 脱敏行为。
  - 新增 `test_tools_composition_and_operations.py::test_r6_serializers_exclude_and_serialization_alias_do_not_bypass_policy`，通过完整 `prepare_tool_call -> evaluate_tool_policy -> execute_tool_call` 链路验证改写金额的 `@field_serializer`、脱敏 `@field_serializer`、`@model_serializer`、`Field(exclude=True)`、`serialization_alias`、Operation Resolver 一致性、计数 validator/`default_factory` 仅执行一次，以及不可投影对象在 `prepare_tool_call` 明确失败而在直接 `ainvoke` 正常执行。
- **API 影响**：公开接口不变；修复安全契约缺陷。

### 2.3 R7 — 禁止额外 `**kwargs` 覆盖已校验具名参数

- **根因**：对同时含 `alias` 与 `**kwargs` 的函数（如 `def transfer(amount: Annotated[int, Field(alias="value")], **kwargs)`），输入 `{"value": 1, "amount": 1000}` 会让 `"amount": 1000` 落入 `validated.model_extra`，随后 `kwargs.update(model_extra)` 静默覆盖已校验具名参数 `amount=1`。
- **修改**：
  - `FunctionTool` 缓存 `self._named_params = frozenset(param_name for _, param_name in bindings)`。
  - 在 `_validate_call` 合并 `model_extra` 前检测与 `self._named_params` 的交集；一旦冲突（无论别名字参数是显式传入还是取默认值），立即返回参数错误 `LLMToolResult(is_error=True)`，阻断于 Policy 与 handler 之前。合法的非冲突额外键继续透传。
- **回归验证**：`test_tools_composition_and_operations.py::test_r7_extra_kwargs_cannot_overwrite_aliased_named_parameters` 覆盖显式别名冲突、默认值别名冲突、带类型额外参数错误与合法额外参数透传，验证冲突时 Policy 与 handler 均未执行且合法调用授权值与执行值一致。
- **API 影响**：无公开签名变化；修正冲突处理语义。

### 2.4 R8（含原 R4）— 独立 `Tool` 准备/执行配对契约与默认 Schema 校验

- **根因**：
  1. 原先 `prepare_tool_call` 允许仅有 `prepare` 而无 `ainvoke_prepared` 的独立 `Tool`，并在 `execute_tool_call` 静默回退 `ainvoke(raw_call)`，丢弃已准备/已授权的转换值。
  2. 原先未校验自定义 `prepare` 返回的 `tool_name`、`call` 及错误结果 `call_id` / `is_error` 一致性（原 R4）。
  3. 原先对未实现自定义 `prepare` 的独立 `Tool` 仅做 JSON 对象解析，未按其 `definition.parameters` 校验 schema，导致缺必填字段/类型错误可进入 Policy 甚至 handler。
- **修改**：
  - **成对能力约束**：独立 `Tool` 要么同时实现 `prepare(call)` 与 `ainvoke_prepared(prepared)`，要么都不实现；仅实现 `prepare` 而缺 `ainvoke_prepared` 时在 `prepare_tool_call` 立即抛出 `TypeError`，`execute_tool_call` 对 `_custom_prepare=True` 的调用绝不回退原始 `ainvoke`。
  - **一致性校验（R4）**：`prepare_tool_call` 对自定义 `prepare` 返回的 `PreparedToolCall` 严格校验 `tool_name == tool_obj.definition.name`、`prepared.call == call`、实例绑定 `_tool`，以及错误结果的 `is_error is True` 与 `error.call_id == call.call_id`；正常结果校验并深拷贝 `arguments` 为有限 JSON 映射。`evaluate_tool_policy` 与 `execute_tool_call` 同步校验 `tool_name` 与实例身份。
  - **默认 JSON Schema 校验**：在 `_json.validate_against_json_schema` 中使用 `jsonschema.validators.validator_for` + `referencing.Registry(retrieve=_deny_remote_ref)`，对无自定义 `prepare` 的独立 `Tool` 在 `prepare_tool_call` 内一次性完成 JSON 解析与 Schema 校验；禁止远程 `$ref` 拉取，工具自身非法 schema 抛出 `ValueError`（不伪装为模型参数错误），参数不合 schema 返回 `PreparedToolCall(error=LLMToolResult(is_error=True))` 且避免在常见标量错误中回显原始敏感值。
  - 同时对 `FunctionTool` 在 `prepare_tool_call` 中直接走 `tool_obj.prepare(call)`，减少重复拷贝校验。
- **回归验证**：`test_tools_composition_and_operations.py::test_r8_independent_tool_pairing_consistency_and_default_schema_validation` 覆盖仅 `prepare` 缺 `ainvoke_prepared`、5 种错位自定义 `prepare` 返回、无自定义 `prepare` 远程 Tool 缺必填/错类型/越界/多余字段阻断于 Policy 与 handler 之前、合法调用通过、远程 `$ref` 阻断与畸形 schema 报错；更新 `examples/operation_policy.py` 与 `examples/authorized_call.py` 展示真实公开契约。
- **API 影响**：`Tool` 最小 Protocol 不变；新增 `jsonschema` 依赖。

### 2.5 R9（含原 R3）— 内部字段名避冲突、`Annotated` 别名保留与带注解 `**kwargs`

- **根因**：
  1. 内部字段名 `autoagent_arg_{index}` 若与用户真实参数 `autoagent_arg_0` 重名会被覆盖。
  2. `_` 前缀或 `BaseModel` 保留名参数若在 `Annotated[..., Field(alias="custom")]` 指定了别名，因 `parameter.default` 非 `FieldInfo` 而被追加的 `Field(alias=parameter.name)` 覆盖（原 R3）。
  3. 带类型注解的 `**kwargs: T` 在构建输入模型时被直接忽略。
- **修改**：
  - 内部名分配前收集 `taken_names = set(signature.parameters.keys()) | _RESERVED_MODEL_NAMES`，递增避开全部已有参数名与已分配内部名。
  - 新增 `_has_explicit_input_alias(annotation)` 检查（含嵌套 `Annotated`）是否已声明 `alias` 或 `validation_alias`（不把 `serialization_alias` 误判为输入别名），已有输入别名时不覆盖。
  - 对带非 `Any` 注解的 `**kwargs: T`，构造 `TypeAdapter(dict[str, T])` 一次性复用于：
    - 将 `additionalProperties`（及必要的 `$defs`）合并入 `definition.parameters`；
    - 在 `_validate_call` 中对 `model_extra` 执行类型转换与约束校验，确保 handler 与 `facts["args"]` 均获得一致的有效值。
- **回归验证**：`test_tools_function_and_outputs.py::test_r9_internal_name_collision_annotated_alias_and_typed_kwargs`（并与 R7 联合验证）。
- **API 影响**：无破坏性变更；完整支持之前被忽略的合法签名。

### 2.6 R2 与 R5 处理说明

- **R2（保留现状）**：按复审结论 §4.1 保持 V2 `_same_json` 的 JSON 序列化字符串比较语义（区分 `1` 与 `1.0`），不擅自修改已有比较规则；已补充 `test_tools_policy.py::test_json_number_equality_preserves_v2_semantics` 记录现状。
- **R5（保留现状）**：`_resolve_param_type_hints` 在 `NameError` 时回退调用栈 `f_locals` 以兼容 `from __future__ import annotations` 下的局部类型，保持现状不移除已支持的合法用法。

---

## 3. 可执行 Examples 运行记录（修复后复跑）

全部 6 个主题示例均通过 `uv run python -W error` 实测，退出码均为 `0`、0 警告：

| 示例文件 | 执行命令 | 退出状态 | 实际输出摘要 |
| --- | --- | --- | --- |
| `basic_tools.py` | `uv run python -W error packages/autoagent-agent/examples/basic_tools.py` | `0` | `Registered tools: ['add', 'search_notes', 'check_stock']`；`[add] 11`；`[search_notes]` 嵌套模型与转换；`[check_stock]` 同线程执行；`[override] search_v2` |
| `outputs_and_errors.py` | `uv run python -W error packages/autoagent-agent/examples/outputs_and_errors.py` | `0` | `[str] False Error: ...`；`[json] {"ok": true, "items": [1, 2]} [] null`；`[multimodal] ['text', 'image']`；`[invalid-args]` 未进 handler；`[handler-error]` 与 `[unconvertible]` 均转为 `is_error=True` |
| `toolset.py` | `uv run python -W error packages/autoagent-agent/examples/toolset.py` | `0` | `[initial] ['ping', 'remote_weather']`；`[duplicate-rejected]`；`[after-replace] Tokyo: 22F`；`[after-remove]`；`[after-add]` |
| `policies.py` | `uv run python -W error packages/autoagent-agent/examples/policies.py` | `0` | `[explain-deny]` / `[explain-default]`；`[shared]`；`[sync-callable]`；`[async-callable]`；`[unbound] allow` |
| `operation_policy.py`（已更新） | `uv run python -W error packages/autoagent-agent/examples/operation_policy.py` | `0` | `[schema-separated]`；`[independent-ops-ask]` / `[independent-ops-deny]`；`[remote-schema-invalid] Invalid tool arguments: arguments: 'query' is a required property`；`[remote-no-operation-deny] deny`；`[remote-no-operation-allow] hits for release notes` |
| `authorized_call.py`（已更新） | `uv run python -W error packages/autoagent-agent/examples/authorized_call.py` | `0` | `[invalid]` 阻断；`[deny]`（带显示 `@field_serializer` 仍按真实 5000 拒绝）；`[ask]` 不执行且单次准备计数一致；`[allow]` 复用同一准备；`[paired-remote] audited:login`；`[swapped-policy] deny`；`[provider-encoded]` 离线编码进 Chat/Responses |

---

## 4. 阶段验证结果（修复后全量复跑）

全部验证命令均在仓库根目录通过 `uv` 实际执行（Python 3.12.16、`pytest 9.2.0`、`ruff 0.17.6`、`pydantic 2.14.4`、`regex 2026.12.8`、`jsonschema 4.26.0`）：

| 验证命令 | 结果 | 说明 |
| --- | --- | --- |
| `uv sync --all-packages` | 通过（exit 0） | `pyproject.toml` 与 `uv.lock` 同步一致 |
| `uv run pytest packages/autoagent-agent/tests` | 通过（134 passed, 0 warnings） | 含 Phase 1/2 74 项 + Phase 3 原 55 项 + 本轮复审修复新增 5 个综合回归函数 |
| `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（134 passed, 0 warnings） | 独立包依赖隔离（含 `regex`/`jsonschema` 声明）验证通过 |
| `uv run pytest` | 通过（463 passed, 0 warnings） | `autoagent-agent` 134 项 + `autoagent-core` 329 项全部通过 |
| `uv run ruff check .` | 通过（All checks passed!） | 全仓库 0 lint 问题 |
| `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples` | 通过（40 files already formatted） | 本轮新增/修改代码与示例全部符合格式规范 |
| `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，未改动任何只读文档 |
| `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常 |
| 6 个可执行 `examples/*.py`（含 `-W error`） | 全部通过（exit 0） | 0 警告、全部断言通过 |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 个文件均为本轮只读或无关文档内的 Markdown 代码块格式差异（`packages/autoagent-agent/docs/requirements/PHASE3.md`、`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-agent/docs/reviews/PHASE3-IMPLEMENTATION-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`）。按仓库规则未做无关清理。

---

## 5. V2 参考与取舍说明

| V2 参考来源（`63a22a0b`） | 保留的语义 | 舍弃的内容与原因 |
| --- | --- | --- |
| `definition.py` / `decorator.py` | `@tool` 仅挂载元数据不改变原函数行为；参数模型驱动 JSON Schema；`_` 前缀参数用内部名 + alias；docstring 默认描述 | 舍弃强制全部参数/返回类型注解与递归类型黑名单；舍弃返回输出二次序列化校验；放开 `strict` 仅作为 Provider Schema 声明而非本地强制严格模式 |
| `execution.py` | 一次准备同时产出 Python 参数与 JSON 事实；拒绝重复 JSON 键、非对象、非有限数；Pydantic 错位定位且不回显原始输入 | 舍弃双重 JSON 解析、`ToolOutput`、`ToolBusinessError`/`ToolOutputError` 异常树、`run_sync`/线程池切换、`ToolContext` 与 `ContextVar` 注入 |
| `toolset.py` | 一次准备结果复用给策略与执行；对无自定义 `prepare` 的独立 Tool 使用 `jsonschema` + 禁止远程 `$ref` 拉取 | 舍弃 `ToolSet` 的执行（`invoke`/`ainvoke`/`astream`）、权限检查（`check`/`acheck`）、`_BoundTool`、Hooks、审批请求绑定与 `Operator` 耦合 |
| `tool_policy.py` / `test_agent_tool_policy.py` | 路径解析、全部操作符、严格 JSON 类型比较（含 R2 保留 `1` 与 `1.0` 区分）、缺失与 `null` 区分、`glob`（`*` vs `**`）、`regex` flags 与 25ms 超时保护、`all`/`any`/`not`/`any_item`/`all_items`、`explain`、`combine_decisions` | 舍弃硬编码 `_ROOTS` 与 `context` 字段白名单、任意深度/节点/文本尺寸上限、以及 `pyyaml` 依赖 |
| `permissions.py` / `operations.py` | 精简 `ToolDecision(action, reason)`、`ToolOperation(action, resource, attributes)` 与 `combine_decisions` | 舍弃 `ToolApproval`、`ToolApprovalRequest`、`ToolApprovalRequired`、`ToolPreflight` 与 `ToolOperationPolicy` 适配类 |

---

## 6. 仍存在的问题、已知边界与未决事项

### 6.1 已确认的阶段边界（非本阶段范围）

1. **审批、挂起与恢复**：`ask` 仅返回 `ToolDecision(action="ask", reason=...)` 并阻止执行；不实现 `ApprovalMode`、审批请求签名/持久化、或 Core Workflow Wait/Resume。未来编排在外部批准后恢复执行时，必须重新核对工具身份、有效参数、当前策略与资源状态，不得凭过期 `allow` 直接放行。
2. **资源安全与 TOCTOU**：本模块不是安全沙箱。`operation_resolver` 仅描述工具拟访问的逻辑目标；真实文件/命令工具在后续阶段仍需自行防范符号链接逃逸、路径竞争（TOCTOU）及运行时动态发现资源带来的越权问题。
3. **跨线程与持久化**：`tool.policy` 为普通实例属性替换，单次 `evaluate_tool_policy` 捕获一次引用；不提供跨线程锁同步、多进程广播或策略持久化存储。

### 6.2 已知实现局限与可选跟进

1. **复合 Pydantic `validation_alias`（`AliasChoices` / `AliasPath`）**：当嵌套 `BaseModel` 或参数使用非 `str` 的 `AliasChoices`/`AliasPath` 作为 `validation_alias` 时，`input_field_key` 回退至 `alias`（若为 `str`）或 Python 规范字段名 `field_name`，避免歧义；如后续需要按实际命中输入别名投影，需先明确契约。
2. **R2 数值相等语义**：当前按 V2 与复审意见保留 `1` 与 `1.0` 在 `equals`/`in`/`contains` 中区分的语义，与 `lt`/`lte`/`gt`/`gte` 的数值比较存在差异；如需统一为数学数值相等，须先提交影响评估并经项目负责人批准。
3. **R5 局部前向注解调用栈 fallback**：`from __future__ import annotations` 下若函数内局部定义注解类型，`_resolve_param_type_hints` 在 `NameError` 时会沿调用栈读取 `f_locals`；在极少数外层调用栈存在同名局部变量时可能被拾取，属非阻塞备注。
4. **YAML 策略加载**：按 `PHASE3.md` §5.1 未新增 `pyyaml` 依赖；调用方可使用安全 YAML 解析器转为 `dict` 后交由 `ToolPolicy.from_dict`。
