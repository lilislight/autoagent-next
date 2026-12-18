# Host Phase 1.1 重写审查

- 审查对象为 `host` 上的 `0da601dd66f0745e76daa3cd363901b1c4eab626`，实现提交为 `8403f407f46dd21ad6076efae5bd6bd31e0c4a8b`。
- 依据为 [Phase 1.1 重写要求](../requirements/PHASE1.1.md)。
- 建议修复以下两项后复验。Registry、共享 IR、单份 Metadata 和查询投影的组织符合本期边界。

## 已确认问题

### P1 · 可选注解的类型探测异常会阻断注册

`_json_schema` 在捕获异常之前调用 `_is_type_expression`，`_map_entry_desc` 也在保护边界外执行同一探测。对未知注解调用 `isinstance` 可以触发对象的 `__class__` 属性。用 `__class__` 访问抛出 `RuntimeError` 的对象作为显式合同的输入或输出注解，Core 能编译并执行普通 Workflow。作为 Map 单元的输入注解时，Core 也能执行原生数组输入。Host 在普通 Workflow、普通 IR 和 Map IR 路径上复现注册失败。现有测试覆盖了异常的 `repr`、`str`、`eq`，遗漏了 Schema 探测本身。  
[普通 Schema 路径](https://github.com/lilislight/autoagent-next/blob/0da601dd66f0745e76daa3cd363901b1c4eab626/packages/autoagent-host/src/autoagent/host/metadata.py#L402-L430) · [Map Schema 路径](https://github.com/lilislight/autoagent-next/blob/0da601dd66f0745e76daa3cd363901b1c4eab626/packages/autoagent-host/src/autoagent/host/metadata.py#L386-L399)

将探测和生成收进可选描述边界，去掉不必要的类型表达式判断。普通合同失败时允许缺省 Schema，Map 失败时保留 `{"type": "array"}`。类型名称使用安全的字符串或实际类名。建议同时删除用于展示的递归 typing 名称格式化和缺省容器的参数解析，保留 Pydantic 生成的完整 Schema。异常处理范围应止于可选描述，Registry 仍让真正的编译和发布错误直接抛出。

### P2 · Group 描述对 Core 允许的数值子类会调用用户转换方法

子 Workflow 的 ID 和 version 由 Core 原样带入 Group。父 Workflow 含有子 Workflow，其 version 是整数子类且 `__int__` 抛异常时，Core 成功编译并执行，Host 注册 Workflow 和 IR 均失败。`_descriptive_scalar` 中的 `int(value)` 会执行该转换。`float` 分支也会调用数值转换。Group 字段的用途是展示，失败应局部降级。  
[Group 字段投影](https://github.com/lilislight/autoagent-next/blob/0da601dd66f0745e76daa3cd363901b1c4eab626/packages/autoagent-host/src/autoagent/host/metadata.py#L115-L127) · [数值投影](https://github.com/lilislight/autoagent-next/blob/0da601dd66f0745e76daa3cd363901b1c4eab626/packages/autoagent-host/src/autoagent/host/metadata.py#L532-L543)

直接保留严格 JSON 兼容的内建标量。其他值可通过安全的内建取值保留数值，或按现有要求显示安全类型名或 `Unknown`。为上述复现补针对性用例，并检查可执行 IR 和严格 JSON 输出。

## 独立验证

使用 GitHub 提交快照恢复测试所需文件，校验已取得的 79 份跟踪文件均匹配 Git blob SHA。CPython 3.12.16、Pydantic 2.14.4。

| 检查 | 结果 |
| --- | --- |
| `uv run --locked pytest packages/autoagent-host/tests -q -W error` | 20 passed |
| `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest packages/autoagent-host/tests -q -W error` | 20 passed |
| `uv run --locked pytest -q` | 884 passed |
| `uv run --locked ruff check .` | 快照内通过 |
| `uv run --locked ruff format --check packages/autoagent-host packages/autoagent-core/src packages/autoagent-core/tests` | 70 份文件通过 |
| `uv build --package autoagent-host` | sdist 和 wheel 构建成功 |
| `git diff --check` | 本地重建的改动检查通过 |

重写测试覆盖未解析 alias、递归 alias 与 opaque 类型组合、完整递归模型引用、严格 JSON 和常规原生执行。本次新增复现表明，可选描述仍可能影响 Core 合法 Workflow 的注册。本记录为代码审查，正式验收由项目负责人决定。
