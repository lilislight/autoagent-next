# Host Phase 3 二次审查（P1-02 / HD-017）专项修复报告

- **设计基线**：`b0619d9`（`HD-017`、`packages/autoagent-host/docs/reviews/PHASE3-REVIEW-R2.md`）
- **代码审查基线**：`9c8c4e8`
- **修复范围**：`packages/autoagent-host/src/autoagent/host/codec.py`、`packages/autoagent-host/tests/test_records_and_codec.py`、`packages/autoagent-host/tests/test_core_checkpoint_roundtrip.py`
- **历史报告保留**：保留 `REPORT-PHASE3.md` 与 `REPORT-PHASE3-FIX.md` 未作改动
- **验收状态**：待负责人复审与正式验收（本报告不构成正式验收）

---

## 一、总体根因复盘与职责重整（HD-017）

首轮修复未彻底关闭 P1-02 的根本原因在于**混淆了“输入构造”与“已完成状态恢复”两类职责**，并在错误边界上叠加了自建容器递归校验与事后引用修补：

1. **误将 `BaseModel.model_construct()` 当作纯状态恢复原语**：Pydantic v2 的 `model_construct()` 内部仍会优先按 `field.alias` / `field.validation_alias` 解析入参键、占用 `cls` / `_fields_set` 等关键字参数，并在末尾自动执行 `m.model_post_init(None)`。因此：
   - 带有副作用的 `model_post_init` 每次快照恢复都会重跑并污染共享列表（R2-01）；
   - 已保存的内部字段名被重新按输入 `alias` 解释，覆盖同名字段并将原字段回退为默认值（R2-02）。
2. **误将校验器的转换返回值回写进已保存快照**：首轮修复让校验函数返回 `validated_val` 并写回模型与 dataclass 实例（同时为了修补写回造成的容器拷贝，又维护了 `_reconcile_shared` 等百余行引用回填代码）。一旦类型校验发生隐式类型转换（如 `float` 注解接收 Python `int` `2**53 + 1` 或 `1`，`int` 注解接收 `IntEnum`），就会静默篡改已保存值的运行时类型与大整数精度（R2-03）。

### 本次根因级重构方案

严格遵循 `HD-017` 与 `PHASE3-REVIEW-R2.md` §1：

1. **普通无标记 JSON + `as_type`（输入构造路径 `_decode_plain_as_type`）**：
   - 按目标类型的原生业务规则构造对象：`BaseModel` 直接调用 `as_type.model_validate(decoded_inner)`（不再硬编码 `by_alias=True, by_name=True` 覆盖模型自身的 `ConfigDict` 别名策略），`dataclass` 调用 `TypeAdapter(as_type).validate_python(decoded_inner)`，自定义对象调用 `as_type.from_dict(...)`，完整保留校验、别名、默认值与初始化钩子。
2. **带 `__aa__` 类型标记的模型快照（状态恢复路径 `_restore_pydantic` / `_restore_dataclass`）**：
   - 子节点经 `_decode_node` 解码后已具备完整的原生类型与共享引用同一性；
   - 字段类型与声明式约束校验统一收敛到无返回值的 `_check_snapshot_value(...) -> None`：**校验结果仅决定接受或拒绝（抛出带路径和类型的 `CodecError`），从签名层面杜绝返回或回写任何转换值**；
   - `_restore_pydantic` 通过 `cls.__new__(cls)` 与 `object.__setattr__` 直接写入 `__dict__`（内部字段名）、`__pydantic_fields_set__`、`__pydantic_extra__` 和默认 `__pydantic_private__`，不经过 `model_construct`，不重跑 `model_post_init`，不重新解释任何输入别名；
   - `_restore_dataclass` 通过 `object.__new__(cls)` 与 `object.__setattr__` 直接写入原值 `saved_val`，不重跑 `__init__` / `__post_init__`，不改变字段实际运行时类型与数值精度。

---

## 二、冗余逻辑清理与保留说明

重构后 `packages/autoagent-host/src/autoagent/host/codec.py` 由 **2046 行净减至 1922 行（净删 124 行，累计删除旧实现 370 行）**。

### 1. 已彻底删除的冗余逻辑

| 删除项 | 原职责 | 删除原因 |
| --- | --- | --- |
| `_validate_field_value` / `_validate_elements` / `_validate_outer_container` / `_is_model_dc_or_typeddict` | 手写 ~150 行 Python 递归容器与 `Union` 类型求值及元素重建 | 属于重复自建的简化版 Pydantic 类型系统，且会产出转换/拷贝后的新值；现统一交由 Pydantic 原生 `TypeAdapter(..., config=ConfigDict(strict=True, arbitrary_types_allowed=True))` 做纯接受/拒绝判定 |
| `_validate_and_reconcile_field` | 将校验返回的新值回写字段并调用 `_reconcile_shared` | 快照恢复禁止回写校验转换值；原解码值直接写入实例后不再存在容器被替换的问题 |
| `_reconcile_shared` / `_contains_shared_id` / `_same_value_without_coercion` / `_DecodeState.shared_ids` | 校验拷贝容器后递归比对并把共享引用塞回实例 | 仅因过去把校验返回值写回实例而产生；不回写转换值后，`_decode_node` 解出的共享对象天然保持 `is` 同一性，整套事后修补逻辑完全多余 |
| `_decode_plain_as_type` 中的 `by_alias=True, by_name=True` 强制覆盖 | 强制覆盖 Pydantic 模型别名配置 | 会违背模型显式声明的 `validate_by_alias=False` 业务规则 |

### 2. 保留与精简后的必要逻辑

| 保留/精简项 | 保留原因 |
| --- | --- |
| `_index_defs` 与 `_DecodeState`（`defs` / `resolving` / `resolved` / `tagged_count`） | 负责 P1-01 任意 JSON 键序下的按需单次引用恢复、循环/重复/缺失引用检测，以及 P2-03 `json_view` 迭代式深度/节点预算保护；`tagged_count` 用于精确区分纯无标签 JSON 与含快照标签的泛型容器 |
| `_prepare_snapshot_type` + `_check_snapshot_value(...) -> None`（含 `_InstanceCheck` / `_EnumOrValueCheck`） | 仅对注解做最小必要预处理：剥离函数式校验器（避免二次转换），将已解码的嵌套 `BaseModel`/`dataclass` 替换为 `core_schema.is_instance_schema`（防止外层 `TypeAdapter` 间接触发内层 `revalidate_instances="always"` 的校验器与 `model_post_init`），兼容 `AbstractSet`/`MutableSet`/`Final`/`TypeAliasType`/`use_enum_values=True`，随后交由 `TypeAdapter` 在 `strict=True` 下仅做接受/拒绝检查 |
| `_check_strict_pydantic` / `_check_strict_dataclass` | 在 `encode(..., strict=True)` 阶段提前拒绝自定义 `__new__`、非默认 `PrivateAttr` 及未声明的隐藏实例属性（排除合法的 `@cached_property` 缓存键），确保不可无损恢复的特殊状态在写入前报错 |
| `_safe_key_label` / `_dict_key_path` / `_dict_value_path` / `_safe_view_key` 与 `_alloc_ref` | 保留首轮已复验通过的 P2-01（防降级悬空引用）与 P2-02（防调用业务 Key `__repr__`/`__str__`）保护 |

> **既有测试断言核对说明**：`test_codec_shared_references_pydantic_dataclass_and_containers` 中构造 `_SharedListsModel.model_construct(a=["1", "2"], b=["1", "2"])`（`list[int]` 字段内含字符串）的用例继续断言抛出 `CodecError`；由于删除了转换回写与 `_reconcile_shared`，该非法快照现在直接在字段严格类型检查阶段被拒绝，错误匹配由 `"Validation transformed shared object"` 对应更新为精确的 `"Pydantic validation failed"`，未弱化或删除任何断言。

---

## 三、基线失败证据、逐项修复与修复前后实际数据对比

在修改 `codec.py` 前，先在基线 `b0619d9` 上运行新增的 5 项 R2 回归测试，5 项全部复现失败；修复后以完全相同的断言全部通过。

### 1. R2-01 · `model_post_init` 重复执行

- **基线 `b0619d9` 失败证据**：
  - `test_r2_01_model_post_init_not_rerun_on_snapshot_restore`：`AssertionError: assert ['created', 'created'] == ['created']`
  - `test_r2_01_core_checkpoint_model_post_init_not_rerun_across_two_rounds`：`AssertionError: assert 2 == 1`（单轮快照解码后 `_CheckpointHistoryModel.post_init_calls` 由 `1` 增至 `2`，两轮恢复后列表变为 `['created', 'created', 'created']`）
- **根因**：`cls.model_construct(...)` 在 `cls.__pydantic_post_init__` 存在时无条件调用 `m.model_post_init(None)`，直接向与 `Context` 共享的 `self.items` 追加 `"created"`。此外，若内层模型配置了 `revalidate_instances="always"`，外层容器调用普通 `TypeAdapter` 时也会再次触发内层 `model_post_init`。
- **修复方式**：`_restore_pydantic` 直接通过 `cls.__new__(cls)` 与 `object.__setattr__` 恢复实例状态，不调用 `model_construct` 或 `model_post_init`；`_prepare_snapshot_type` 对已恢复的嵌套模型使用 `core_schema.is_instance_schema`，阻断外层校验对内层钩子的重复触发；普通 JSON `decode({"items": []}, as_type=History)` 仍走 `model_validate` 正常触发一次 `model_post_init`。
- **回归测试**：
  - `packages/autoagent-host/tests/test_core_checkpoint_roundtrip.py::test_r2_01_core_checkpoint_model_post_init_not_rerun_across_two_rounds`
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_r2_01_model_post_init_not_rerun_on_snapshot_restore`

### 2. R2-02 · 保存字段被重新按输入别名解释

- **基线 `b0619d9` 失败证据**：
  - `test_r2_02_saved_internal_fields_never_reinterpreted_via_input_aliases`：`AssertionError: assert ('b', 'default') == ('a', 'b')`
- **根因**：`Pair` 定义 `a: str = Field(alias="b")`, `b: str = "default"`。快照中保存的是内部字段字典 `{"a": "a", "b": "b"}`，而 `cls.model_construct(**final_fields)` 先检查 `field.alias in values`，把键 `"b"` 的值 `"b"` 赋给了字段 `a`，丢弃键 `"a"` 并将字段 `b` 设为默认值 `"default"`。同时普通 JSON 路径硬编码 `by_alias=True, by_name=True` 也违背了 `validate_by_alias=False`。
- **修复方式**：`_restore_pydantic` 直接将经校验的内部字段字典写入 `instance.__dict__` 并恢复 `__pydantic_fields_set__`，完全不经过输入别名解析（自动解码与显式 `as_type=Pair` 走同一恢复路径）；普通 JSON 路径改为 `as_type.model_validate(decoded_inner)` 遵循模型自身 `model_config`。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_r2_02_saved_internal_fields_never_reinterpreted_via_input_aliases`

### 3. R2-03 · 类型转换造成整数精度丢失

- **基线 `b0619d9` 失败证据**：
  - `test_r2_03_snapshot_preserves_exact_int_type_and_precision_without_coercion`：`AssertionError: assert <class 'float'> is int`（`9007199254740993` 被篡改为 `9007199254740992.0`）
  - `test_r2_03_core_checkpoint_context_preserves_int_type_and_precision`：`AssertionError: assert <class 'float'> is int`（Checkpoint `Context` 中的 `_CheckpointFloatData(2**53 + 1)` 恢复为 `float` `9007199254740992.0`）
- **根因**：`_decode_dataclass` / `_decode_pydantic` 将 `TypeAdapter(float).validate_python(expected_val)` 返回的 `float` 转换结果回写到了实例字段上，导致小整数 `1` 变为 `1.0`（类型由 `int` 变为 `float`），超过 IEEE 754 双精度尾数上限的整数 `2**53 + 1`（`9007199254740993`）丢失最低位精度变为 `9007199254740992.0`。
- **修复方式**：`_check_snapshot_value` 改为无返回值（`-> None`）的严格接受/拒绝检查（PEP 484 下 `strict=True` 允许 `int` 通过 `float` 注解检查，同时拒绝 `"1.5"` 等非法字符串），校验通过后始终将原始 `saved_val` 写入实例字段。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_r2_03_snapshot_preserves_exact_int_type_and_precision_without_coercion`
  - `packages/autoagent-host/tests/test_core_checkpoint_roundtrip.py::test_r2_03_core_checkpoint_context_preserves_int_type_and_precision`

### 4. 修复前后实际数据对比表（含主动排查的同类隐患）

| 场景 | 原始对象 / 状态 | 基线 `9c8c4e8` / `b0619d9` 恢复结果 | 本次修复后实际恢复结果 |
| --- | --- | --- | --- |
| **R2-01** `History(items=[])` 单轮 Core 快照恢复（与 `Context` 共享 `items`） | `items=['created']`，`post_init_calls=1`，`output.items is ctx['items']` | `items=['created', 'created']`，`post_init_calls=2`（静默多追加 1 项） | `items=['created']`，`post_init_calls=1`，`output.items is ctx['items']` |
| **R2-01** `History(items=[])` 连续两轮 Core 快照恢复 | `items=['created']`，`post_init_calls=1` | `items=['created', 'created', 'created']`，`post_init_calls=3`（逐轮累加） | `items=['created']`，`post_init_calls=1`，`output.items is ctx['items']` |
| **R2-01 同类隐患** 外层模型 `list[T]` 包裹 `revalidate_instances="always"` 子模型 | 子模型 `items=['created']`，`post_init_calls=1` | 外层 `TypeAdapter` 校验会再次调用子模型钩子（`post_init_calls=2`） | `items=['created']`，`post_init_calls=1` |
| **R2-02** `Pair(a="a", b="b")`（`a` 设 `alias="b"`，自动与 `as_type=Pair`） | `(a, b)=('a', 'b')`，`fields_set={'a', 'b'}`，`exclude_unset={'a': 'a', 'b': 'b'}` | `(a, b)=('b', 'default')`（字段被覆盖并回退默认值） | `(a, b)=('a', 'b')`，`fields_set={'a', 'b'}`，`exclude_unset={'a': 'a', 'b': 'b'}` |
| **R2-02** `Pair(a="a")` vs `Pair(a="a", b="default")` | 省略时 `exclude_unset={'a': 'a'}`；显式时 `{'a': 'a', 'b': 'default'}` | 显式传入 `"default"` 时被误赋给 `a='default'` | 两者字段值、`model_fields_set` 与 `exclude_unset` 均精确保持 |
| **R2-02 同类隐患** 普通 JSON `decode({"a": "a", "b": "b"}, as_type=Pair)` | 按 `validate_by_alias=False` 应得 `('a', 'b')` | 硬编码 `by_alias=True` 覆盖配置，得到 `('b', 'b')` | 遵循 `model_config` 得到 `('a', 'b')` |
| **R2-02 同类隐患** 互换 `alias`/`AliasChoices` 及字段名为 `"cls"` 的模型 | `_SwapAliasPair` `('second', 'first')`；`_ReservedKwargModel(cls='MyClass')` | `model_construct` 再次互换字段；`cls='MyClass'` 触发 `multiple values for argument 'cls'` | 均原样精确恢复 |
| **R2-03** `Data(2**53 + 1)`（`count: float` dataclass，单独与 Checkpoint Context） | `count=9007199254740993`（`type is int`） | `count=9007199254740992.0`（`type is float`，精度丢失） | `count=9007199254740993`（`type is int`） |
| **R2-03** `Data(1)`（`count: float` dataclass，含/不含其他共享引用） | `count=1`（`type is int`） | `count=1.0`（`type is float`） | `count=1`（`type is int`） |
| **R2-03 同类隐患** `int` 注解字段保存 `IntEnum`（`_Priority.HIGH`） | `priority is _Priority.HIGH`（`type is _Priority`） | 校验写回退化为普通 `int` `10`（丢失 `IntEnum` 子类型） | `priority is _Priority.HIGH`（`type is _Priority`） |
| **R2-03 同类隐患** `decode(encode([shared, shared]), as_type=list[list[int]])` | `res[0] is res[1]` 为同一 `list` 实例 | `TypeAdapter(list[list[int]])` 复制列表导致 `res[0] is not res[1]` | `res[0] is res[1]` 保持同一共享实例 |
| **其他同类隐患** `use_enum_values=True` 模型与已访问过 `@cached_property` 的模型/dataclass | `color='red'`（`str`）；`@cached_property` 已写入 `__dict__` | `@cached_property` 缓存键在 `strict=True` 编码时被误判为未声明属性拒绝 | 严格编码与快照恢复均正常保真通过 |

---

## 四、工程验证结果

在仓库根目录通过 `uv` 完整执行 `PHASE3-REVIEW-R2.md` §4 与 `AGENTS.md` 规定的全部检查（Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0，Pydantic 2.14.4）：

| 检查项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **77 passed** in 0.93s（原 72 项 + 新增 5 项 R2 回归） |
| Host 隔离依赖测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **77 passed** in 1.46s |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **2 passed** in 0.50s |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **926 passed** |
| Workspace 全量测试 | `uv run pytest` | **1177 passed, 43 skipped** in 11.14s（注 1） |
| Host Lint | `uv run ruff check packages/autoagent-host` | **All checks passed!** |
| Workspace Lint | `uv run ruff check .` | **All checks passed!** |
| Host Format | `uv run ruff format --check packages/autoagent-host` | **16 files already formatted** |
| Workspace Format | `uv run ruff format --check .` | **186 files already formatted** |
| Host Build | `uv build --package autoagent-host` | **Successfully built** `autoagent_host-0.1.0.tar.gz` & `autoagent_host-0.1.0-py3-none-any.whl` |
| Diff 格式检查 | `git diff --check` | **通过（无输出）** |

> **注 1（跳过项说明）**：未跳过任何 Host 或 Core 测试。Workspace 全量测试中的 43 项 `skipped` 全部位于 `packages/autoagent-agent/tests/`：1 项 Windows 专属测试（`test_command_tools.py:1029`）、6 项未安装可选 `mcp` extra 测试（`test_mcp_tools.py`）、36 项未安装可选 `skills` extra 测试（`test_skills.py`）。本次无未执行验证项。

---

## 五、已知限制与边界说明

1. **不可无损恢复的隐藏实例状态仍在严格编码期显式拒绝**：自定义 `__new__`、包含非默认 `PrivateAttr` 值的 `BaseModel`、以及在 `__dict__` / `__slots__` 中写入了未声明业务属性的 `BaseModel` 或 `dataclass`（`@cached_property` 除外），在 `encode(..., strict=True)` 时继续明确抛出包含类型与路径的 `CodecError`，不生成残缺快照。
2. **快照恢复不重跑函数式业务校验器与初始化钩子**：按 `HD-017`，快照恢复检验信任边界、结构完整性、必填字段及字段类型/声明式约束（`Field(gt=...)`、`min_length`、`Literal`、`extra="forbid"` 等），不会重跑 `@field_validator`、`@model_validator`、`model_post_init` 或 dataclass `__post_init__`。
3. **自定义 `to_dict` / `from_dict` 协议**：继续遵循用户类自身定义的 `from_dict(data)` 重建语义，同一共享引用 ID 仅调用一次。
