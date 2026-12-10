# Phase 3 实现与验证报告 — 工具与权限策略（`tools`）

> 状态：已完成 Phase 3 实现及三轮复审修复（R1、R6–R9、R10–R13、R14–R16），已复跑全部测试、示例与包验证，待最终代码复审与负责人验收。
>
> 基线提交：`e5d97e5`（设计定稿）→ `da37d0e`（初轮实现）→ `4d7e023`（第一轮修复）→ `bd7147f`（第二轮修复与精简）→ 本轮（R14–R16 针对性修复）
>
> 依据文档：`DESIGN.md` §4.3 / §4.6 / §5 / §6、`DECISIONS.md` AD-005–007、`docs/requirements/PHASE3.md`、`docs/reviews/PHASE3-DESIGN-REVIEW.md`、`docs/reviews/PHASE3-IMPLEMENTATION-REVIEW.md`、`docs/reviews/PHASE3-IMPLEMENTATION-REVIEW-2.md`。

---

## 1. 目录结构、依赖与公开 API

### 1.1 目录结构

```text
packages/autoagent-agent/
├── pyproject.toml               # 依赖 autoagent-core、httpx、pydantic、regex、jsonschema
├── src/autoagent/agent/
│   ├── models/
│   │   ├── __init__.py          # 移除 ToolOutput 导出
│   │   ├── items.py             # 移除 LLMToolResult.structured_content 与 metadata
│   │   └── (已删除) tool.py      # 删除旧 models.ToolOutput
│   ├── providers/
│   │   ├── openai_chat.py       # _encode_tool_result 仅消费 content
│   │   └── openai_responses.py  # _encode_tool_result 仅消费 content
│   └── tools/
│       ├── __init__.py          # 公开 API 导出（61 行）
│       ├── _json.py             # 严格 JSON 解析、懒投影事实与无回显 JSON Schema 校验（302 行）
│       ├── policy.py            # ToolDecision、ToolOperation、Condition（regex 25ms 超时）、ToolPolicy（471 行）
│       ├── tool.py              # Tool Protocol、FunctionTool、@tool、PreparedToolCall 与组合函数（798 行）
│       └── toolset.py           # 纯可变工具集合 ToolSet（86 行）
├── examples/
│   ├── basic_tools.py
│   ├── outputs_and_errors.py
│   ├── toolset.py
│   ├── policies.py
│   ├── operation_policy.py
│   └── authorized_call.py
└── tests/
    ├── test_models_content_and_items.py
    ├── test_providers_openai_chat.py
    ├── test_tools_function_and_outputs.py
    ├── test_tools_toolset.py
    ├── test_tools_policy.py
    └── test_tools_composition_and_operations.py
```

### 1.2 依赖与公开 API 影响

- **依赖变动**：本轮第二轮修复**未新增、未删减**任何依赖，保持第一轮确认的 `regex>=2024.11.6`（限时正则/glob 匹配）与 `jsonschema>=4.23,<5`（外部独立 Tool 默认 Schema 校验，懒导入且禁止远程 `$ref`）。
- **公开 API 影响**：公开符号、签名及已批准行为契约完全保持不变；`PreparedToolCall.arguments` 改为按需惰性投影属性，对外部显式传入 `arguments=...` 的自定义 `Tool.prepare()` 完全向后兼容。

---

## 2. 第二轮评审修复记录（R10–R13）

### 2.1 R10 — 惰性权限事实投影与 Pydantic 原生类型兼容

- **根因**：第一轮修复中 `FunctionTool.prepare` 无条件急切投影 `facts["args"]`，且 `project_policy_fact` 使用手写白名单（`_LEAF_STRING_TYPES` / `_LEAF_ISOFORMAT_TYPES`）并拒绝非字符串字典键，导致 `dict[int, str]`、`SecretStr`、`timedelta`、`bytes` 以及非 JSON 校验产物在 `policy=None` 的标准 `prepare -> evaluate -> execute` 路径下也会失败。
- **修复**：
  1. `PreparedToolCall` 对 `FunctionTool` 采用惰性投影（`_project=lambda: project_policy_fact(validated)`），仅在真正需要 JSON 事实时（`evaluate_tool_policy` 中 `policy is not None`，或显式读取 `prepared.arguments`）从同一次已校验的 `validated` 模型投影并缓存；`policy=None` 时零投影，完全不限制合法 Python/Pydantic 参数类型。
  2. 若在 `prepare_tool_call` 之后动态绑定新 `policy`，`evaluate_tool_policy` 会按需从同一份已校验结果生成事实并执行新策略，绝不重跑 validator / `default_factory`，也不静默漏检。
  3. 简化 `project_policy_fact`：保留 `RootModel` / `BaseModel`（直读真实字段绕过展示 serializer / `exclude=True` / `serialization_alias`）与 `dataclass` / 容器处理，同时支持映射键安全字符串化（检测重键冲突），并将全部叶子 Pydantic/标准库类型委托给原生 `pydantic_core.to_jsonable_python` + 有限数校验，从而原生覆盖 `dict[int, str]`、`timedelta`、`bytes`、`SecretStr`（保持 Pydantic 原生 `"**********"` 掩码，不向外部暴露明文）；对真正无法忠实投影的自定义对象（如 `_OpaqueHandle`）在策略求值时明确抛出 `ValueError`（`PydanticSerializationError`），绝不丢字段或回退 `allow`。
- **回归**：`test_tools_composition_and_operations.py::test_r10_lazy_projection_native_pydantic_types_and_dynamic_policy` 与更新后的 `test_r6_serializers_exclude_and_serialization_alias_do_not_bypass_policy`（验证 `policy=None` 与准备后动态挂策略、单次 validator/`default_factory`、`SecretStr` 不泄明文、不可投影对象明确失败）。

### 2.2 R11 — 统一 Schema 声明与权限事实字段/结构路径

- **根因**：第一轮 `input_field_key` 仅识别 `str` 类型的 `validation_alias`，对 `AliasChoices("value", "amount")` 与 `AliasPath(...)` 回退到字段名，导致 validation schema 用 `"value"` 而权限事实用 `"amount"`；同时 `RootModel` 被按普通 `BaseModel` 投影为 `{"root": [...]}`，破坏数组路径规则。
- **修复**：
  1. `input_field_key` 与 Pydantic `GenerateJsonSchema._get_alias_name(mode="validation")` 保持完全一致：优先字符串 `validation_alias`，其次 `AliasChoices` 中首个单段字符串别名（含单段 `AliasPath`），多段 `AliasPath` 回退规范字段名，再其次字符串 `alias`，最后字段名；忽略 `serialization_alias`。因此无论模型使用 `AliasChoices` 中的哪个合法输入键，均投影至与 validation schema 相同的唯一规范路径，无法通过切换输入别名绕过策略。
  2. `project_policy_fact` 优先识别 `isinstance(value, RootModel)` 并直接投影 `value.root`，与 Pydantic validation schema 保持数组/标量根值一致。
- **回归**：`test_tools_composition_and_operations.py::test_r11_alias_choices_alias_path_and_root_model_consistency` 经真实 `prepare -> evaluate -> execute` 链路覆盖 `AliasChoices` 两种输入、`AliasPath`、顶层与嵌套 `RootModel` 及 `_` 前缀复合别名，验证 `deny`/`ask` 均不执行 handler、`allow` 参数一致；同时更新 `examples/authorized_call.py` 展示 `AliasChoices` + `@field_serializer` 联合场景。

### 2.3 R12 — 使用 Pydantic 原生 typed extras 消除 Schema `$defs` 冲突

- **根因**：第一轮为带注解的 `**kwargs: T` 单独构造 `self._extra_adapter = TypeAdapter(dict[str, T])`，分别生成 `input_model` 与 `extra_adapter` 的 JSON Schema 再手工 `update($defs)`，导致来自不同模块的同名模型（如 `mod_a.Payload` 与 `mod_b.Payload`）在 `$defs` 中相互覆盖。
- **修复**：
  - 在 `_build_input_model` 中直接使用 Pydantic 原生 typed extras：`fields["__pydantic_extra__"] = (dict[str, var_keyword_annotation], ...)`。
  - 具名参数与额外参数在**同一次** `model_validate` 与**同一次** `model_json_schema(by_alias=True, mode="validation")` 中由 Pydantic 原生处理，不同模块同名模型自动消歧并生成各自的 `$defs` 引用；完整删除独立 `extra_adapter`、手工 `$defs` 合并与第二次 extra 校验。
  - 保留 R7 冲突检查：任何 `validated.model_extra` 中的键若命中具名 Python 参数，仍立即作为参数错误拒绝。
- **回归**：`test_tools_composition_and_operations.py::test_r12_typed_kwargs_same_named_models_from_different_modules` 构造 `mod_a.Payload` 与 `mod_b.Payload` 两个同名异构模型，验证 schema `$defs` 独立引用、非法 extra 阻断、策略拒绝与合法调用正确转换执行。

### 2.4 R13 — 外部 Tool Schema 错误统一无回显格式

- **根因**：第一轮 `_format_jsonschema_error` 仅对 5 类 validator 做了特殊处理，其余（如 `uniqueItems`、`additionalProperties`、`oneOf`）直接拼接 `error.message`，会回显原始实例或其中的敏感字符串。
- **修复**：重写 `_format_jsonschema_error` 为统一无回显格式——永不读取 `error.message`、永不输出 `error.instance` 原始值；对 `required` 报告缺失字段名，对 `additionalProperties` 仅报告多余键名，对常见标量约束报告约束名与期望值，其余统一输出 `<loc>: violates <validator> constraint`。
- **回归**：`test_tools_composition_and_operations.py::test_r13_external_schema_errors_never_echo_sensitive_values` 覆盖含敏感字符串的 `uniqueItems` 重复数组、多余字段、`oneOf` 嵌套非法输入与缺必填字段，确认可诊断、不回显任何敏感值且 Policy/handler 均不执行。

---

## 2.5 第三轮针对性修复（R14–R16）

### R14 — 非有限数校验回归（`1e999` / `-1e999`）

- **根因**：第二轮将解析后整树遍历简化为 `json.loads(..., parse_constant=reject_non_finite)` 后，仅能拦截 `NaN`/`Infinity` 常量，无法拦截合法 JSON 浮点字面量溢出为 `±inf` 的表达式（如 `1e999`、`-1e999`）。
- **修复**：在 `_json.py` 新增 `parse_finite_float` 与统一的 `loads_strict_json`（同时设置 `object_pairs_hook=unique_json_object`、`parse_float=parse_finite_float`、`parse_constant=reject_non_finite`），由 `parse_json_object` 与 `ToolPolicy.from_json` 共用，在 JSON 解析阶段即刻拒绝溢出非有限数，无需恢复解析后整树遍历。
- **回归**：
  - `test_tools_policy.py::test_json_dict_python_roundtrip_immutability_and_invalid_configs`：验证 `ToolPolicy.from_json` 拒绝 `1e999`、`-1e999`、`NaN`、`Infinity`。
  - `test_tools_composition_and_operations.py::test_r14_non_finite_json_float_overflow_rejected_everywhere`：覆盖普通 `float` 参数、嵌套 `BaseModel`、`Any` 嵌套结构及独立非 `FunctionTool` 工具拒绝 `1e999`/`-1e999`，同时确认合法有限大数 `1e308` 正常通过。

### R15 — `SecretStr` / `SecretBytes` / `Secret` 权限事实失真

- **根因**：第二轮将 `SecretStr` 交由 `pydantic_core.to_jsonable_python` 处理，导致不同敏感值在内部权限事实中全部坍缩为相同的 `"**********"` 掩码，权限规则无法区分真实参数。此外 `PreparedToolCall.__repr__` 此前包含完整 `self.call`，调试打印时可能输出原始 `call.arguments`。
- **修复**：
  - 在 `_json.py::project_policy_fact` 中增加 `Secret`/`SecretStr`/`SecretBytes` 解包分支（`project_policy_fact(value.get_secret_value())`），使内部可信权限求值始终基于真实有效值；无法忠实投影为 JSON 的敏感值（如非 UTF-8 `SecretBytes`）在绑定 Policy 时明确报错，绝不静默掩码或放行；`policy=None` 时因惰性投影完全不限制执行。
  - 将 `PreparedToolCall.__repr__` 调整为仅展示 `call_id`、`tool_name`、`is_valid`，避免日志打印原始参数；同时对外返回 `SecretStr`（`encode_json_text`）与 `ToolPolicy.explain()` 保持掩码/不回显真实敏感值。
- **回归**：`test_tools_composition_and_operations.py::test_r15_secret_values_evaluated_faithfully_without_outward_leak` 及同步更新的 `test_r10_lazy_projection_native_pydantic_types_and_dynamic_policy`，覆盖 `deny`/`allow` 真实链路、`Secret[int]`、`explain()`/`repr()`/对外返回不泄露明文，以及非 UTF-8 `SecretBytes` 在无 Policy 正常执行、有 Policy 明确失败。

### R16 — Dataclass 输入 Alias 与权限事实路径一致

- **根因**：`project_policy_fact` 的 dataclass 分支原先直接使用 `dataclasses.fields()` 的 Python 字段名，未处理 Pydantic Dataclass（`@pydantic.dataclasses.dataclass`）的 `Field(alias=...)` / `AliasChoices` / `alias_generator` / `extra="allow"` 以及普通 `@dataclasses.dataclass` 中 `Annotated[..., Field(alias=...)]` 的输入别名。
- **修复**：在 `_json.py` 提取共享的 `_project_fields` 供 `BaseModel` 与 Dataclass 共用：
  - Pydantic Dataclass 直接复用其原生 `__pydantic_fields__` 与 `input_field_key`（仅在 `__pydantic_config__["extra"] == "allow"` 时读取额外字段，避免泄露 `__post_init__` 私有属性）。
  - 普通 stdlib Dataclass 复用 Pydantic 原生 `FieldInfo.from_annotated_attribute` + `input_field_key` 统一解析字段别名，不引入独立 Dataclass 转换体系。
- **回归**：`test_tools_composition_and_operations.py::test_r16_dataclass_aliases_match_schema_and_policy`，覆盖 Pydantic Dataclass（`alias`、`AliasChoices`、`exclude=True`、`serialization_alias`、`alias_generator` + `extra="allow"`、`__post_init__` 私有属性隔离）与普通 stdlib Dataclass（带 `Annotated` 别名与无别名），验证声明 Schema、权限判断与 handler 执行完全一致。

---

## 3. 实现精简与源码行数变化分析

### 3.1 源码行数变化（`wc -l`，含空行与注释）

| 文件 | 初轮实现（`da37d0e`） | 第一轮修复（`4d7e023`） | 第二轮精简（`bd7147f`） | 第三轮修复（本轮） | 较第二轮变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `tool.py` | 725 | 901 | 798 | **798** | 0 |
| `_json.py` | 80 | 234 | 245 | **302** | +57 |
| `policy.py` | 483 | 489 | 480 | **471** | **-9** |
| `toolset.py` | 86 | 86 | 86 | **86** | 0 |
| `__init__.py` | 61 | 61 | 61 | **61** | 0 |
| **合计** | **1,435** | **1,771** | **1,670** | **1,718** | **+48** |

> 说明：第三轮仅小范围修改 `_json.py`、`policy.py` 与 `tool.py`（`PreparedToolCall.__repr__`），整体较第二轮净增 48 行，仍低于第一轮修复后的 1,771 行（-53 行）。

### 3.2 删除与合并的机制及所依托的原生能力

1. **删除独立 `extra_adapter` 与手工 Schema `$defs` 合并（`tool.py`）**：改用 Pydantic 原生 `__pydantic_extra__`，一次 `create_model` 统一覆盖 typed `**kwargs` 的 JSON Schema 生成、`$defs` 消歧与运行时校验，消除双重校验路径。
2. **删除 `FunctionTool._fact_bindings`、`FunctionTool._project_facts` 与 `self._accepts_var_keyword`（`tool.py`）**：
   - `ToolArguments` 本身即是带正确输入别名的 Pydantic `BaseModel`，直接对 `validated` 调用 `project_policy_fact(validated)` 即可统一覆盖顶层与嵌套模型，删除整套顶层二次映射与投影逻辑。
   - `extra="forbid"` 时 `validated.model_extra` 恒为 `None`，无需额外布尔标志 `self._accepts_var_keyword`。
3. **删除手写标准库标量类型白名单（`_json.py`）**：移除 `_LEAF_STRING_TYPES`、`_LEAF_ISOFORMAT_TYPES` 及 6 个仅用于白名单的 `datetime`/`decimal`/`enum`/`ipaddress`/`pathlib`/`uuid` 导入，将叶子标量委托给 `pydantic_core.to_jsonable_python`。
4. **删除 3 个冗余 Pydantic `list -> tuple` 校验器（`policy.py`）**：Pydantic v2 对 `tuple[...]` 字段原生支持 `list` 输入转换，直接移除 `AllCondition._coerce_sequence`、`AnyCondition._coerce_sequence`、`ToolPolicy._coerce_rules`。
5. **消除冗余 JSON 有限数二次遍历与单次评估重复深拷贝（`_json.py`、`policy.py`、`tool.py`）**：
   - `parse_json_object` 与 `ToolPolicy.from_json` 改用标准库 `json.loads(..., parse_constant=reject_non_finite)`，解析期直接拒绝 `NaN`/`Infinity`，省去解析后整树遍历。
   - `evaluate_tool_policy` 仅在多 `operations` 场景克隆共享的 `tool_facts` 与 `context_facts`；单次求值直接复用刚生成的新字典（仍克隆 `args` 以保护缓存的 `prepared.arguments`）。
   - 合并 `_assert_prepared_matches`、`_error_result`、`_check_callable_or_none`、`_pick` 等公共短路径，移除 `as_tool` 中重复的 `isinstance(candidate, FunctionTool)` 分支。

### 3.3 简化前后调用关系对比

- **简化前（`4d7e023`）**：
  `call.arguments` → `json.loads` → `check_finite_json` → `input_model.model_validate` → `extra_adapter.validate_python`（二次校验） → 提取 `(kwargs, extras)` → 立即 `_project_facts`（即使 `policy=None`） → `evaluate_tool_policy`（再次深拷贝 `tool_facts`/`context_facts`） → `execute_tool_call`。
- **简化后（本轮）**：
  `call.arguments` → `parse_json_object`（单次解析含重复键与有限数拒绝） → `input_model.model_validate`（单次校验含原生 typed extras） → R7 冲突检查 → 构造 `PreparedToolCall`（仅存 `validated` 惰性投影闭包 + `kwargs`） → `evaluate_tool_policy`（`policy=None` 直接 `allow`；否则首次按需 `project_policy_fact(validated)` 并缓存） → `execute_tool_call`（直接复用 `kwargs`）。

### 3.4 保留的必要复杂性

- `project_policy_fact` 对 `RootModel` / `BaseModel` 字段的直读遍历：为防止 `@field_serializer` / `@model_serializer` / `exclude=True` / `serialization_alias` 绕过权限（R6），必须绕开 `model_dump`，属核心安全必要逻辑。
- `input_field_key` 对 `AliasChoices` / `AliasPath` 的解析（19 行）：与 Pydantic validation schema 保持精确一致（R11）。
- `prepare_tool_call` 对独立自定义 `Tool` 的成对能力与身份校验（R4/R8）及无远程 `$ref` 的 `jsonschema` 校验：保障外部工具契约边界。
- `policy.py` 中的 `_path_tokens`、`glob` 编译与 `regex` 25ms 超时匹配：保持 V2 完整条件表达力与 ReDoS 限时保护（R1）。

---

## 4. 可执行 Examples 运行记录（本轮复跑）

全部 6 个主题示例均通过 `uv run python -W error` 实测，退出码均为 `0`、0 警告：

| 示例文件 | 执行命令 | 退出状态 | 实际输出摘要 |
| --- | --- | --- | --- |
| `basic_tools.py` | `uv run python -W error packages/autoagent-agent/examples/basic_tools.py` | `0` | `Registered tools: ['add', 'search_notes', 'check_stock']`；`[add] 11`；`[search_notes]` 嵌套模型；`[check_stock]` 同线程；`[override] search_v2` |
| `outputs_and_errors.py` | `uv run python -W error packages/autoagent-agent/examples/outputs_and_errors.py` | `0` | `[str] False Error: ...`；`[json] {"ok": true, "items": [1, 2]} [] null`；`[multimodal] ['text', 'image']`；`[invalid-args]` / `[handler-error]` / `[unconvertible]` 均正确返回 `is_error=True` |
| `toolset.py` | `uv run python -W error packages/autoagent-agent/examples/toolset.py` | `0` | `[initial]` / `[duplicate-rejected]` / `[after-replace] Tokyo: 22F` / `[after-remove]` / `[after-add]` |
| `policies.py` | `uv run python -W error packages/autoagent-agent/examples/policies.py` | `0` | `[explain-deny]` / `[explain-default]` / `[shared]` / `[sync-callable]` / `[async-callable]` / `[unbound] allow` |
| `operation_policy.py` | `uv run python -W error packages/autoagent-agent/examples/operation_policy.py` | `0` | `[schema-separated]`；`[independent-ops-ask]` / `[independent-ops-deny]`；`[remote-schema-invalid] Invalid tool arguments: arguments: missing required field(s): query`；`[remote-no-operation-deny]`；`[remote-no-operation-allow] hits for release notes` |
| `authorized_call.py`（已更新） | `uv run python -W error packages/autoagent-agent/examples/authorized_call.py` | `0` | `[invalid]`；`[deny]`（经备用别名 `credits` + 显示 `@field_serializer` 仍按真实 5000 拒绝）；`[ask]`；`[allow]` 单次准备复用；`[paired-remote] audited:login`；`[swapped-policy] deny`；`[provider-encoded]` 离线编码进 Chat/Responses |

---

## 5. 阶段验证结果（本轮全量复跑）

全部命令均在仓库根目录通过 `uv` 实际执行（Python 3.12.16、`pytest 9.2.0`、`ruff 0.17.6`、`pydantic 2.14.4`、`regex 2026.12.8`、`jsonschema 4.26.0`）：

| 验证命令 | 结果 | 说明 |
| --- | --- | --- |
| `uv sync --all-packages` | 通过（exit 0） | 锁文件与环境一致 |
| `uv run pytest packages/autoagent-agent/tests` | 通过（141 passed, 0 warnings） | 新增 R14–R16 全部回归，保留 R1–R13 全部回归 |
| `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（141 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| `uv run pytest` | 通过（470 passed, 0 warnings） | `autoagent-agent` 141 项 + `autoagent-core` 329 项全部通过 |
| `uv run ruff check .` | 通过（All checks passed!） | 全仓库 0 lint 问题 |
| `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples` | 通过（40 files already formatted） | 本轮源码、测试与示例全部格式合规 |
| `uv run ruff format --check .` | 退出码 1（6 处既有只读文档差异） | 见下方披露，未改动任何只读文档 |
| `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常 |
| 6 个可执行 `examples/*.py`（`-W error`） | 全部通过（exit 0） | 0 警告、全部断言通过 |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 6 个文件均为只读文档内的 Markdown 代码块格式差异（`packages/autoagent-agent/docs/requirements/PHASE3.md`、`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-agent/docs/reviews/PHASE3-IMPLEMENTATION-REVIEW.md`、`packages/autoagent-agent/docs/reviews/PHASE3-IMPLEMENTATION-REVIEW-2.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），按仓库规则未做无关清理。

---

## 6. 仍存在的边界、未解决风险与说明

1. **阶段范围边界（未变）**：审批挂起/恢复（`ApprovalMode` / 审批令牌）、真实资源沙箱/TOCTOU 防护、跨线程策略同步与策略持久化均属于后续编排/宿主阶段，不在 Phase 3 实现。
2. **自定义不可序列化验证产物与策略组合（R10 已知契约）**：若某工具参数的 validator 产出无法用 JSON 表示的自定义 Python 对象（如 `_OpaqueHandle` 或非 UTF-8 `bytes`），在 `policy=None` 时可正常经 `prepare -> evaluate -> execute` 执行；一旦绑定非空 `policy`，惰性投影将明确抛出 `ValueError`（`PydanticSerializationError`）阻止授权，不会静默丢字段或放行。
3. **内部可信权限事实与敏感值边界（R15）**：`SecretStr`/`SecretBytes`/`Secret` 在内部可信权限判断期间解包为真实值参与匹配，不向 `ToolPolicy.explain()`、`PreparedToolCall.__repr__()`、参数校验错误或对外 `LLMToolResult` 泄露；但自定义函数式策略若由用户代码自行打印整个 `facts` 字典，仍需由策略编写者自行遵守日志脱敏规范。
4. **R2 与 R5 现状保留**：R2 继续保持 V2 `_same_json` 区分 `1` 与 `1.0` 的语义；R5 继续保留 `from __future__ import annotations` 局部前向注解的调用栈 `f_locals` fallback。
5. **内部保留名参数叠加多段 `AliasPath`（极端边界）**：普通参数及带字符串别名/`AliasChoices` 的 `_` 前缀参数均能精确对齐 validation schema 与 `facts["args"]`；若对 `_` 前缀参数单独使用多段 `AliasPath("a", "b")`（无任何字符串选择），Pydantic validation schema 与 `project_policy_fact` 均会落在内部生成字段名上，属 Pydantic 自身 `AliasPath` schema 限制，实务中罕见。
6. **stdlib Dataclass 局部前向注解（极端边界）**：在 `from __future__ import annotations` 下，若普通 stdlib `@dataclasses.dataclass`（非 `@pydantic_dataclass`）的字段别名写在指向函数局部变量的前向注解中，`get_type_hints(cls)` 无法解析局部变量而回退字段名；使用模块级定义或 `@pydantic_dataclass` 均可完全规避。
