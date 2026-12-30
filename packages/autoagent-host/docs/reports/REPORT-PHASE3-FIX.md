# Host Phase 3 首轮审查修复报告

- **审查文档基线**：`a5cc9cc`（`packages/autoagent-host/docs/reviews/PHASE3-REVIEW.md`）
- **原实现基线**：`c851594`（首轮报告保留于 `packages/autoagent-host/docs/reports/REPORT-PHASE3.md`）
- **修复范围**：`packages/autoagent-host/src/autoagent/host/codec.py` 及 Host 回归测试（`test_records_and_codec.py`、`test_core_checkpoint_roundtrip.py`）
- **验收状态**：待负责人复审与正式验收（本报告不构成正式验收）

---

## 一、修复概要与边界遵循

本次一次性完成 `PHASE3-REVIEW.md` 中的全部 2 项 P1 与 3 项 P2 问题修复，并在修复前先在基线 `a5cc9cc` 上补齐 6 项回归测试复现全部问题，随后实施修复、清理重复与冗余逻辑并完成全套工程验证。

严格遵循原有设计契约与审查约束：

- 未修改 `autoagent-core`、`autoagent-agent`、`Record` 或 `Storage` 公开契约。
- 未修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`docs/requirements/`、`docs/reviews/` 及 `REPORT-PHASE3.md`。
- 未引入新抽象层或第二套 Codec，保留单一 Codec、`strict`、显式 `as_type`、可信类型准入边界与非严格局部降级语义。
- 未扩展阶段范围（未改造 Storage、未接入 Host 生命周期、未触碰 Phase 2 Watch）。

---

## 二、基线复现结果（修复前，基线 `a5cc9cc`）

在修改 `codec.py` 前，先向 `test_records_and_codec.py` 与 `test_core_checkpoint_roundtrip.py` 加入 6 项回归测试并执行：

```bash
uv run pytest -v packages/autoagent-host/tests/test_records_and_codec.py packages/autoagent-host/tests/test_core_checkpoint_roundtrip.py -k "test_p1_ or test_p2_"
```

6 项全部失败，且逐项命中预期根因（无未授权类型等无关失败）：

| 编号 | 回归测试名 | 基线 `a5cc9cc` 实际失败原因 |
| --- | --- | --- |
| P1-01 | `test_p1_01_decode_resolves_forward_refs_duplicates_missing_and_cycles` | 正常键序通过，`sort_keys=True` 时抛出 `CodecError: Unresolved reference id 6 at $['a_custom'].` |
| P1-01 | `test_p1_01_core_checkpoint_shared_refs_survive_sorted_json_keys` | 经 `json.dumps(..., sort_keys=True)` 与 `MemoryStorage` 往返后抛出 `CodecError: Unresolved reference id 1 at $['context']['a'].` |
| P1-02 | `test_p1_02_strict_snapshot_preserves_completed_model_state_and_fields_set` | `_IncrementingModel(n=1)`（保存前 `n == 2`）恢复后触发 `AssertionError: assert 3 == 2`（再次执行 `@field_validator`） |
| P2-01 | `test_p2_01_repeated_degraded_objects_never_emit_dangling_refs` | `codec.json_view(list_wire)` 抛出 `CodecError: Unresolved reference id 1 in json_view.` |
| P2-02 | `test_p2_02_dict_keys_never_invoke_user_repr_during_encode` | `_scan_refs` 构造路径 `f"{path}.<key:{k!r}>"` 时泄漏 `ValueError: repr forbidden` |
| P2-03 | `test_p2_03_json_view_handles_deep_nesting_and_budget_without_recursion_error` | 1500 层嵌套列表在 `_collect_defs` 触发 `RecursionError: maximum recursion depth exceeded` |

---

## 三、逐项根因、修复方案与回归覆盖

### 1. P1-01 · JSON 键顺序改变后共享引用失效

- **根因**：`decode()` 在单遍 DFS 中遇到 `{"__aa__": "ref", "id": ...}` 时直接查询 `state.refs`，仅能解析此前已遍历过的定义节点。当 JSON 序列化（如 `sort_keys=True` 或数据库 JSONB 键重排）把引用排在定义之前时，直接报 `Unresolved reference`。
- **修复方案**：
  - 新增迭代式定义索引函数 `_index_defs(value, *, max_depth=None, max_nodes=None)`，使用显式栈扫描编码载荷，记录每个定义节点及其诊断路径 `defs[ref_id] = (node, path)`，不导入任何业务模块、不执行任何业务构造逻辑。
  - 在 `_index_defs` 中统一校验：非 `int`（含 `bool`）的 `"id"`、不支持引用的标签携带 `"id"`、重复定义的 `"id"` 以及直接传入的 Python 原生循环容器，均抛出带路径的 `CodecError`。
  - `_DecodeState` 改为三态管理：`defs`（未解析定义索引）、`resolving`（解析中 ID 集合，用于检测直接/间接循环引用）、`resolved`（已完成实例缓存，同一 ID 只构造一次并记入 `shared_ids`）。
  - 在 `_decode_tagged` 顶部统一处理 `"ref"` 按需解析与定义节点缓存复用，保留原有可信类型准入检查与 `as_type` 校验语义。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_p1_01_decode_resolves_forward_refs_duplicates_missing_and_cycles`
  - `packages/autoagent-host/tests/test_core_checkpoint_roundtrip.py::test_p1_01_core_checkpoint_shared_refs_survive_sorted_json_keys`

### 2. P1-02 · 模型重建会静默改变已保存状态

- **根因**：
  - `_decode_pydantic` 对快照直接调用 `cls.model_validate(decoded_fields, by_name=True)`，会再次执行 `@field_validator` / `@model_validator` / `Annotated` 函数式校验器，且将所有字段视作显式传入，导致省略默认值的字段被写入 `model_fields_set`。
  - `_decode_dataclass` 对快照直接调用 `cls(**init_kwargs)`，会再次执行 `__init__` 与 `__post_init__`（并对缺少默认值的 `InitVar` 直接失败）。
- **修复方案**：
  - **明确区分两条路径**：
    - 普通无标签 JSON 通过 `decode(plain, as_type=Cls)` 走 `_decode_plain_as_type`，继续执行正常的 `model_validate` / `TypeAdapter(cls).validate_python`（保留完整验证与初始化）。
    - Codec 编码快照（`__aa__ == "pydantic"` / `"dataclass"`）按已完成状态恢复，不重跑可能产生二次转换或副作用的业务校验器与初始化钩子。
  - **Pydantic 快照编解码**：
    - 编码时增加 `"fields_set": sorted(value.model_fields_set)`（`json_view` 仅投影 `"fields"` 与 `"extra"`，不暴露 `"fields_set"`）。
    - `strict=True` 编码前执行 `_check_strict_pydantic`，提前拒绝自定义 `__new__`、未声明的 `__dict__` 属性、缺失声明字段以及偏离默认值的 `PrivateAttr`（含未设置默认值的私有属性或 `default_factory` 结果不一致的非默认私有状态），抛出包含路径与类型的 `CodecError`。
    - 解码时校验必需字段、`extra` 策略（含 `extra="forbid"`）、`"fields_set"` 合法性；通过 `_validate_field_value` 与 `_validate_and_reconcile_field` 对每个字段按声明类型和声明式约束（如 `Field(gt=0)`、`Field(min_length=1)`、`ConfigDict(strict=True)` 等）进行校验与共享引用调和，同时过滤 `BeforeValidator`/`AfterValidator`/`WrapValidator`/`PlainValidator` 并递归处理容器与联合类型（避免嵌套 `ConfigDict(revalidate_instances="always")` 模型被再次触发校验器）；最终通过 `cls.model_construct(_fields_set=restored_fields_set, **final_fields, **decoded_extra)` 还原实例。
  - **dataclass 快照编解码**：
    - `strict=True` 编码前执行 `_check_strict_dataclass`，提前拒绝自定义 `__new__` 以及 `__dict__` 或 `__slots__` 中未在 `dataclasses.fields(cls)` 声明的隐藏实例属性，抛出包含路径与类型的 `CodecError`。
    - 解码时拒绝未知字段与缺失的必需 `init=True` 字段，按 `get_type_hints(cls, include_extras=True)` 对已解析类型注解执行 `_validate_and_reconcile_field` 校验与共享引用调和，通过 `object.__new__(cls)` + `object.__setattr__` 恢复所有字段（含 `frozen=True`、`slots=True`、`init=False` 字段及含 `InitVar` 的 dataclass），不重跑 `__init__` / `__post_init__`。
  - **旧测试迁移说明**：
    - `test_codec_shared_references_pydantic_dataclass_and_containers` 中原 `_TransformingSharedModel` 用例在旧设计下依赖 `model_validate` 重跑 `_double_items` 触发 `"Validation transformed shared object"`。按 P1-02 明确契约，快照恢复不得重跑 `_double_items`，因此将该断言更新为：
      1. 验证 `_TransformingSharedModel` 快照恢复保留 `[2, 4]` 且 `a is b` 不二次翻倍，同时验证普通 JSON `as_type=_TransformingSharedModel` 仍执行 `_double_items`。
      2. 使用共享 `["1", "2"]` 传入 `_SharedListsModel`（`list[int]` 发生字段类型强制转换）保留对 `"Validation transformed shared object"` 异常分支的等效覆盖。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_p1_02_strict_snapshot_preserves_completed_model_state_and_fields_set`
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_codec_shared_references_pydantic_dataclass_and_containers`

#### P1-02 支持边界与不可恢复结构说明

| 类别 | 具体结构 | 行为 |
| --- | --- | --- |
| **受支持（严格快照完整恢复）** | 常规 Pydantic `BaseModel`（含 `frozen=True`、`extra="allow"/"forbid"/"ignore"`、`validate_assignment=True`、`revalidate_instances="always"`、`alias`、`default`/`default_factory`、`@field_validator`、`@model_validator`、`Annotated` 函数式校验器、声明式 `Field(...)` 约束、未修改默认值的 `PrivateAttr`） | 保留字段值、`model_extra`、精确 `model_fields_set` 与 `model_dump(exclude_unset=True)`、共享引用与类型约束校验，不重跑转换型校验器 |
| **受支持（严格快照完整恢复）** | 常规 Python `@dataclass` 与 Pydantic `@pydantic.dataclasses.dataclass`（含 `frozen=True`、`slots=True`、`kw_only=True`、`init=False` 派生字段、`__post_init__`、`InitVar`） | 保留已完成字段状态与共享引用，按类型注解校验字段，不重跑 `__init__` / `__post_init__` |
| **不可恢复（`strict=True` 编码期直接报错）** | 自定义 `__new__` 的 `BaseModel` 或 `dataclass` | 编码期抛出含路径与类型的 `CodecError` |
| **不可恢复（`strict=True` 编码期直接报错）** | 含有偏离默认值的 `PrivateAttr`（已修改、无默认值却已赋值、或 `default_factory` 产物不可复现如时间戳/随机值）或缺失默认私有属性的 `BaseModel` | 编码期抛出含路径与类型的 `CodecError` |
| **不可恢复（`strict=True` 编码期直接报错）** | 在 `__dict__` 或额外 `__slots__` 中存在未在 `model_fields` / `dataclasses.fields` 声明的隐藏实例属性的 `BaseModel` 或 `dataclass` | 编码期抛出含路径与类型的 `CodecError` |
| **不可恢复（`strict=True` 编码期直接报错）** | 局部类（`<locals>`）或模块上不可定位的类 | 编码期抛出含路径与类型的 `CodecError` |

### 3. P2-01 · 降级对象重复出现时引用悬空

- **根因**：`_scan_refs` 在 `to_dict()` 抛错或返回非映射并走非严格降级时，未清理首次写入 `state.counts[obj_id] = 1`，导致第二次出现时计数变为 `2`；同时 `_encode_node` 在判定降级之前就提前写入了 `state.emitted[obj_id] = ref_id`，首次返回无 `"id"` 的 `"degraded"` 节点，后续却输出指向该悬空 ID 的 `"ref"` 节点。
- **修复方案**：
  - `_EncodeState` 增加 `failed_custom: set[int]`；`_scan_refs` 在非严格模式下遇到失败的 `to_dict()` 时移除 `state.counts` 条目并记录 `failed_custom`，避免重复计数及重复调用失败的 `to_dict()`。
  - 删除 `_encode_node` 顶部的提前引用登记逻辑，改为新增 `_alloc_ref(obj_id, state)`，仅在真正输出带 `"id"` 的定义节点（`list`、`set`、`dict`、`pydantic`、`dataclass` 以及导出成功的 `custom`）时分配并登记 `ref_id`，从结构上消除悬空引用。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_p2_01_repeated_degraded_objects_never_emit_dangling_refs`

### 4. P2-02 · 构造字典路径时调用业务 Key 的 `repr`

- **根因**：`_scan_refs`、`_encode_node`、`_decode_node`、`_decode_tagged`、`_reconcile_shared` 在拼装字典路径时直接使用 `f"{path}.<key:{k!r}>"` 与 `f"{path}[{k!r}]"`，`_project_view` / `_project_tagged_body` 使用 `str(k)`，会触发未知或复合 Key 的用户 `__repr__` / `__str__`，导致异常直接泄漏而无法降级或封装为 `CodecError`。
- **修复方案**：
  - 新增统一的 `_is_safe_repr_value`（仅放行精确内建基元 `None`/`bool`/`int`/`float`/`str` 及深度受限的纯基元 `tuple`，排除子类）、`_safe_key_label`、`_dict_key_path`、`_dict_value_path` 和 `_safe_view_key`。
  - 全部扫描、编码、索引、解码、共享引用调和与 `json_view` 路径统一切换至上述安全助手，未知键与含非基元元素的 tuple 键仅以 `<module:QualName#idx>` 或 `<tuple#idx>` 定位，不调用用户 `__repr__` / `__str__`。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_p2_02_dict_keys_never_invoke_user_repr_during_encode`

### 5. P2-03 · `json_view` 收集定义时未应用遍历保护

- **根因**：`json_view()` 先调用递归实现的 `_collect_defs()` 收集定义，再进入带深度与节点预算限制的 `_project_view()`。深层输入（如 1500 层嵌套列表）在 `_collect_defs()` 即触发 Python `RecursionError`。
- **修复方案**：
  - 删除递归 `_collect_defs()`，复用 P1-01 的迭代式 `_index_defs(value, max_depth=self._max_json_view_depth, max_nodes=self._max_json_view_nodes)`，在无递归风险的前提下对原始输入的深度与节点数实施受控上限。
  - `_project_view()` 保持独立的 `budget = self._max_json_view_nodes` 展开预算，不对同一正常输入在预扫描与投影两个阶段重复扣减预算，同时在预扫描与投影中都不执行任何业务类加载或恢复逻辑。
- **回归测试**：
  - `packages/autoagent-host/tests/test_records_and_codec.py::test_p2_03_json_view_handles_deep_nesting_and_budget_without_recursion_error`

---

## 四、冗余代码与重复逻辑清理

1. **删除 `_collect_defs`**：`decode()` 与 `json_view()` 统一复用迭代式 `_index_defs()`。
2. **删除 `_register_ref` 及 7 处分散登记调用**：引用解析、循环检测、单次构造缓存与 `shared_ids` 记录统一收拢到 `_decode_tagged()` 入口与 `_decode_tagged_body()`。
3. **收敛编码期引用分配**：删除 `_encode_node` 顶部的预登记逻辑，统一通过 `_alloc_ref()` 仅在真实定义分支分配 ID。
4. **合并模型字段校验与共享引用调和逻辑**：抽出 `_validate_elements()` 与 `_validate_and_reconcile_field()`，消除 `_decode_pydantic` 与 `_decode_dataclass` 间的重复校验/调和代码块，并精简 `_check_strict_pydantic` 中的重复私有属性报错分支。
5. **统一字典安全路径与键格式化**：全部字典遍历点共用 `_safe_key_label` / `_dict_key_path` / `_dict_value_path` / `_safe_view_key`。

---

## 五、工程验证结果

全部验证均在仓库根目录通过 `uv` 实际执行（Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0，Pydantic 2.14.4）：

| 检查项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **72 passed** in 0.65s（原 66 项 + 新增 6 项回归） |
| Host 隔离依赖测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **72 passed** in 0.75s |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **2 passed** in 0.24s |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **926 passed** in 5.19s |
| Workspace 全量测试 | `uv run pytest` | **1172 passed, 43 skipped** in 10.45s（注 1） |
| Host Lint | `uv run ruff check packages/autoagent-host` | **All checks passed!** |
| Workspace Lint | `uv run ruff check .` | **All checks passed!** |
| Host Format | `uv run ruff format --check packages/autoagent-host` | **16 files already formatted** |
| Workspace Format | `uv run ruff format --check .` | **186 files already formatted** |
| Host Build | `uv build --package autoagent-host` | **Successfully built** `autoagent_host-0.1.0.tar.gz` & `autoagent_host-0.1.0-py3-none-any.whl` |
| 空白与格式差异检查 | `git diff --check` | **通过（无输出）** |

> **注 1（环境/可选依赖跳过披露）**：Workspace 全量测试中的 43 项 `skipped` 全部来自 `packages/autoagent-agent/tests/`，与本次 `autoagent-host` 修改无关：1 项 Windows 平台用例（`test_command_tools.py:1029`）、6 项未安装可选 `mcp` extra 用例（`test_mcp_tools.py`）、36 项未安装可选 `skills` extra 用例（`test_skills.py`）。

---

## 六、已知限制与剩余风险

1. **快照校验不重跑跨字段业务约束校验器（已确认边界）**：为防止非幂等 `@field_validator` / `@model_validator` / `__post_init__` 静默篡改已保存状态，快照恢复阶段仅校验字段声明类型与声明式约束（如 `Field(gt=0)`、`MinLen`、`extra` 策略、必需字段等），不会重跑自定义函数式跨字段不变量检查。若外部人为篡改已持久化 JSON 使跨字段业务规则失效但单字段类型与声明式约束仍合法，恢复阶段不会再次运行业务校验器。
2. **dataclass 动态/不可解析前向注解（已确认边界）**：当用户 dataclass 使用了仅在 `TYPE_CHECKING` 块中导入的类型注解导致 `get_type_hints(cls, include_extras=True)` 抛错，或字段注解为非 `@runtime_checkable` 的 `Protocol` 时，快照恢复将跳过不可在运行期求值的注解校验并按已完成字段值恢复，避免误杀合法 Python dataclass。
3. **极端深度嵌套输入的 `decode()` 调用栈**：`json_view()` 已通过迭代式 `_index_defs` 与 `max_json_view_depth` 完全消除 `RecursionError`；`decode()` 的定义索引阶段也已迭代化，但 `_decode_node()` 主递归仍受 Python 默认递归栈限制（真实 Checkpoint 嵌套深度远低于栈上限）。
4. **自定义 `to_dict` / `from_dict` 对象语义**：仍以用户 `from_dict` 幂等重建为前提；共享引用通过按 ID 缓存确保 `from_dict` 仅调用一次。
