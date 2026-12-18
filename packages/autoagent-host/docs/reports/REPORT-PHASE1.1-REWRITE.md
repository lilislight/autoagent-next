# AutoAgent Host — Phase 1.1 Workflow Registry 重写报告

日期：2026-12-18
分支：`host`（基线 `242ad51`，重写提交 `8403f40`）
依据：[PHASE1.1 重写要求](../requirements/PHASE1.1.md)、[DESIGN §7](../DESIGN.md#7-workflow-registry)、[DECISIONS](../DECISIONS.md)（HD-006 至 HD-009）、[首次审查](../reviews/PHASE1.1-REVIEW.md)及根目录 `AGENTS.md`。

本次按 HD-009 与新版 `PHASE1.1.md` 完整重写 Phase 1.1：移除首次实现中的大量 DTO、物理冻结/解冻（`MappingProxyType`/freeze/thaw）、递归类型解析及子 Schema 拼接逻辑，改以普通 JSON 兼容 `dict`/`list` 和极简函数实现 Registry、Metadata 提取及同源查询，并全面消除首次审查指出的 R1/R2/R3 问题。历史文件 [REPORT-PHASE1.1.md](REPORT-PHASE1.1.md) 与 [PHASE1.1-REVIEW.md](../reviews/PHASE1.1-REVIEW.md) 保持未改。待 Review 与负责人验收。

## 1. 最终模块结构

生产代码精简为 4 个文件（较首次实现净删 951 行，已删除 `_schema.py`），未修改 `autoagent-core`、其他 Package、锁文件依赖结构或任何已确认设计/需求/审查文档。

| 路径 | 职责 |
| --- | --- |
| `src/autoagent/host/errors.py` | 定义 `HostError`、`WorkflowAlreadyRegisteredError`、`WorkflowNotFoundError` |
| `src/autoagent/host/metadata.py` | 从 Core 公开 `WorkflowIR` 提取普通 JSON 兼容 Metadata `dict`，提供最小 Pydantic `TypeAdapter` Schema/类型描述安全降级助手，以及同源投影函数 `workflow_summary`、`workflow_graph`、`get_definition`、`get_entry_input`、`get_entry_inputs` |
| `src/autoagent/host/registry.py` | 实现进程内 `WorkflowRegistry`（单个字典保存 `(workflow_id, version) -> (WorkflowIR, metadata)`）及最小注册/查找/查询方法 |
| `src/autoagent/host/__init__.py` | 汇总精简后的公开 API 导出（`__all__`） |
| `tests/test_registry.py` | 注册、编译一次与 IR 原实例复用、多版本共存、重复注册报错、失败无残留、SubWorkflow 不自动注册及直接 Core `Invocation` 运行测试 |
| `tests/test_metadata.py` | Metadata 字段全覆盖、阶段输出去重（`is` 身份判定）、零业务函数执行、嵌套 Loop、SubWorkflow 嵌套/裁剪/深层展开、描述性子身份、R2 异常 `__repr__`/`__str__`/`__eq__` 原生注解回归及视图独立拷贝测试 |
| `tests/test_entry_schema_and_views.py` | 六类入口输入语义、复杂嵌套/递归模型与 Map 入口的完整 `$defs`/`$ref` 可解析性检验、R1（未解析/递归 `TypeAliasType`）与 R3（`tuple[RecursiveTree, CustomOpaque]`）安全降级与原生执行回归、同源多视图及多入口选择测试 |
| `tests/test_packaging.py` | PEP 420 命名空间包、`py.typed` 与 `__all__` 导出契约测试 |

关键重写改进（对应 HD-009 与 R1/R2/R3）：

- **纯 JSON 兼容数据与语义只读**：所有 Metadata 与视图均为普通 `dict`/`list` 及内置标量，不引入 DTO 类簇或 `MappingProxyType` 冻结框架；查询返回 `copy.deepcopy` 独立副本以保护内部状态。
- **消除 R1（未知/递归类型别名导致异常或循环）**：统一直接使用 `TypeAdapter(annotation).json_schema()`，失败时只做非递归的直接外层容器（`array`/`object`）判断或返回 `None`；永不访问 `TypeAliasType.__value__`，永不递归展开别名。
- **消除 R2（可读描述失败阻断注册）**：类型名称、可调用对象名称与子 Workflow 描述性标量提取绝不调用未知对象的 `repr()`、`str()` 或 `__eq__()`，也不探测未知实例属性；异常统一在描述边界内安全降级为类名或 `"Unknown"`。
- **消除 R3（局部 Schema 拼装产生断裂 `$ref`）**：不拆解也不拼接子 Schema；无 `InputMapping` 的 Map 入口直接对整体 `list[Operator Input]` 调用 `TypeAdapter` 生成完整数组 Schema（失败则直接降级为 `{"type": "array"}`），确保所有生成 Schema 的 `$ref` 从根部完整可解析。非有限浮点数（如 `NaN`）通过 `json.dumps(..., allow_nan=False)` 校验失败后直接省略该 Schema，不建设清洗框架。
- **阶段输出去重与信任 Core 契约**：仅通过 `is` 对象身份判断省略同阶段重复输出，不调用未知对象 `__eq__`；不在 Host 重复校验 Core 已编译图的拓扑或协议。

## 2. 公开 API 与使用示例

公开符号（`autoagent.host.__all__`）：

- 注册与异常：`WorkflowRegistry`、`HostError`、`WorkflowAlreadyRegisteredError`、`WorkflowNotFoundError`。
- Metadata 提取与同源查询函数：`extract_workflow_metadata`、`workflow_summary`、`workflow_graph`、`get_definition`、`get_entry_input`、`get_entry_inputs`、`DefinitionKind`。

`WorkflowRegistry` 最小方法集：

- `register(workflow: Workflow | WorkflowIR) -> WorkflowIR`
- `get_ir(workflow_id: str, version: str) -> WorkflowIR`
- `list_registered() -> list[dict[str, Any]]`
- `get_metadata(workflow_id: str, version: str) -> dict[str, Any]`
- `get_summary(workflow_id: str, version: str) -> dict[str, Any]`
- `get_graph(workflow_id: str, version: str) -> dict[str, Any]`
- `get_definition(workflow_id: str, version: str, kind: DefinitionKind, item_id: str | None = None) -> dict[str, Any]`
- `get_entry_input(workflow_id: str, version: str, entry_node_id: str | None = None) -> dict[str, Any]`
- `get_entry_inputs(workflow_id: str, version: str) -> list[dict[str, Any]]`

使用示例：

```python
from dataclasses import dataclass

from autoagent.core import Invocation, Map, Node, Operator, Workflow
from autoagent.host import WorkflowRegistry


@dataclass
class TaskSpec:
    topic: str
    max_tokens: int = 256


def run_task(spec: TaskSpec) -> str:
    return f"{spec.topic}:{spec.max_tokens}"


wf = Workflow(
    id="batch-research",
    version="1.0",
    nodes=(
        Node("fanout", Operator("task-runner", run_task), map=Map(max_concurrency=4)),
    ),
    edges=(),
)

registry = WorkflowRegistry()
ir = registry.register(wf)

# 查找共享 IR 直接交由 Core 执行
assert registry.get_ir("batch-research", "1.0") is ir
# result = await Invocation(ir, input=[TaskSpec(topic="host")]).run()

# 基于同一份 Metadata 查询轻量图、节点定义与入口描述
graph = registry.get_graph("batch-research", "1.0")
node_def = registry.get_definition("batch-research", "1.0", "node", "fanout")
entry_input = registry.get_entry_input("batch-research", "1.0")
```

## 3. 完整 Metadata / Graph / Entry 示例

以下为包含 `Map`、`RetryPolicy`、`TimeoutPolicy`、条件边、零参控制边目标及 `SubWorkflow` placement 的工作流经重写实现实际导出的 JSON 输出：

### 3.1 轻量 Graph（`get_graph`）

```json
{
  "workflow_id": "batch-research",
  "version": "1.0",
  "failure_policy": "fail_fast",
  "entry_node_ids": ["fanout"],
  "exit_node_ids": ["finish"],
  "nodes": [
    { "id": "fanout", "operator_id": "task-runner", "mapped": true },
    { "id": "sub/exec", "operator_id": "task-runner", "mapped": false },
    { "id": "finish", "operator_id": "finalizer", "mapped": false }
  ],
  "edges": [
    {
      "id": "e_to_sub",
      "source": "fanout",
      "target": "sub/exec",
      "conditional": true,
      "is_control_edge": false
    },
    {
      "id": "e_to_finish",
      "source": "sub/exec",
      "target": "finish",
      "conditional": false,
      "is_control_edge": true
    }
  ],
  "loop_regions": [],
  "groups": [
    {
      "id": "3:sub",
      "parent_group_id": null,
      "label": "sub",
      "workflow_id": "worker-sub",
      "workflow_version": "2",
      "node_ids": ["sub/exec"]
    }
  ],
  "runnable": true
}
```

### 3.2 入口描述（`get_entry_input`，Map 入口直接保留 Pydantic 完整 `$defs`/`$ref`）

```json
{
  "entry_node_id": "fanout",
  "accepts_input": true,
  "mode": "map",
  "type": "list[TaskSpec]",
  "schema": {
    "$defs": {
      "TaskSpec": {
        "properties": {
          "topic": { "title": "Topic", "type": "string" },
          "max_tokens": {
            "default": 256,
            "title": "Max Tokens",
            "type": "integer"
          }
        },
        "required": ["topic"],
        "title": "TaskSpec",
        "type": "object"
      }
    },
    "items": { "$ref": "#/$defs/TaskSpec" },
    "type": "array"
  }
}
```

### 3.3 完整 Metadata（`get_metadata`，缺失配置不虚构字段）

```json
{
  "workflow_id": "batch-research",
  "version": "1.0",
  "failure_policy": "fail_fast",
  "entry_node_ids": ["fanout"],
  "exit_node_ids": ["finish"],
  "nodes": [
    {
      "id": "fanout",
      "operator_id": "task-runner",
      "entry": { "name": "run_task", "is_async": false, "stream_kind": null },
      "contract": {
        "accepts_input": true,
        "input": {
          "type": "TaskSpec",
          "schema": {
            "properties": {
              "topic": { "title": "Topic", "type": "string" },
              "max_tokens": {
                "default": 256,
                "title": "Max Tokens",
                "type": "integer"
              }
            },
            "required": ["topic"],
            "title": "TaskSpec",
            "type": "object"
          }
        },
        "output": { "type": "str", "schema": { "type": "string" } },
        "chunk": null
      },
      "output_type": {
        "type": "list[str]",
        "schema": { "items": { "type": "string" }, "type": "array" }
      },
      "map": {
        "max_concurrency": 4,
        "entry_input": {
          "type": "list[TaskSpec]",
          "schema": {
            "$defs": {
              "TaskSpec": {
                "properties": {
                  "topic": { "title": "Topic", "type": "string" },
                  "max_tokens": {
                    "default": 256,
                    "title": "Max Tokens",
                    "type": "integer"
                  }
                },
                "required": ["topic"],
                "title": "TaskSpec",
                "type": "object"
              }
            },
            "items": { "$ref": "#/$defs/TaskSpec" },
            "type": "array"
          }
        }
      },
      "retry": {
        "max_attempts": 2,
        "backoff_seconds": 0.5,
        "retry_on": ["TimeoutError"]
      },
      "timeout": { "seconds": 15.0 }
    },
    {
      "id": "sub/exec",
      "operator_id": "task-runner",
      "entry": { "name": "run_task", "is_async": false, "stream_kind": null },
      "contract": {
        "accepts_input": true,
        "input": {
          "type": "TaskSpec",
          "schema": {
            "properties": {
              "topic": { "title": "Topic", "type": "string" },
              "max_tokens": {
                "default": 256,
                "title": "Max Tokens",
                "type": "integer"
              }
            },
            "required": ["topic"],
            "title": "TaskSpec",
            "type": "object"
          }
        },
        "output": { "type": "str", "schema": { "type": "string" } },
        "chunk": null
      }
    },
    {
      "id": "finish",
      "operator_id": "finalizer",
      "entry": { "name": "finalize", "is_async": false, "stream_kind": null },
      "contract": {
        "accepts_input": false,
        "input": null,
        "output": { "type": "str", "schema": { "type": "string" } },
        "chunk": null
      }
    }
  ],
  "edges": [
    {
      "id": "e_to_sub",
      "source": "fanout",
      "target": "sub/exec",
      "is_control_edge": false,
      "condition": "<lambda>"
    },
    {
      "id": "e_to_finish",
      "source": "sub/exec",
      "target": "finish",
      "is_control_edge": true
    }
  ],
  "loop_regions": [],
  "groups": [
    {
      "id": "3:sub",
      "parent_group_id": null,
      "label": "sub",
      "workflow_id": "worker-sub",
      "workflow_version": "2",
      "node_ids": ["sub/exec"]
    }
  ]
}
```

## 4. 测试与验证结果

环境：Linux x86_64，Python 3.12.16，Pydantic 2.14.4，所有命令通过 `uv` 从仓库根目录执行。

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| 锁文件与环境同步 | `uv sync --locked --all-packages` | 通过 |
| Host 包测试（严格警告） | `uv run pytest packages/autoagent-host/tests -v -W error` | 20 passed |
| Host 隔离依赖测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest packages/autoagent-host/tests -v -W error` | 20 passed |
| Workspace 全量测试 | `uv run pytest` | 884 passed（Core 864 + Host 20） |
| 全仓 Ruff Lint | `uv run ruff check .` | All checks passed |
| Host 与全部 Python 源码 Format | `uv run ruff format --check packages/autoagent-host packages/autoagent-core/src packages/autoagent-core/tests` | 全部通过（`autoagent-core/docs/` 9 份既有只读历史 Markdown 格式差异按规范未修改） |
| Package 构建 | `uv build --package autoagent-host` | sdist 与 wheel 构建成功；wheel 包含 `__init__.py`、`errors.py`、`metadata.py`、`registry.py`、`py.typed` 且无 `autoagent/__init__.py` |
| 补丁空白检查 | `git diff --check` | 通过 |

未执行项披露：本次未执行独立性能基准测试；远端多平台 CI 待推送后按仓库配置评估。

## 5. 限制与非范围说明

- **进程内无持久化**：不包含 Codec、Storage Contract、`MemoryStorage`、`DatabaseStorage`、历史版本查询或跨重启结构冲突检查（留 Phase 2 / Phase 4.1）。
- **无生命周期与并发控制**：`WorkflowRegistry` 为单进程同步组件，不提供锁、Host 启停关闭清理、注销或替换接口（留 Phase 1.5 / 4.1 / 4.4）。
- **最佳努力类型描述与 Schema**：未知或不可解析的原生注解仅做非递归降级（保留安全类名/外层 `array`/`object` 形状或 `None`），不解析深层未知泛型结构，也不清洗含非有限浮点默认值的 Schema；不提供外部 JSON 到 Python 对象的反序列化或运行时输入校验。
- **未涉及执行与上层模块**：不包含 Invocation / Task / Result、Runtime/User Events、Checkpoint / Recovery、源码加载部署及 Server / CLI / UI / Agent。

## 6. 审查后续修复（P1 / P2）

依据 [PHASE1.1-REWRITE-REVIEW.md](../reviews/PHASE1.1-REWRITE-REVIEW.md)，修复提交 `7ae4e13` 对 `metadata.py` 进一步简化并补充回归测试，未改动 Registry 接口、共享 IR 或任何其他模块。

### 删除与简化的逻辑

- **P1（可选类型描述与 Schema 提取统一异常边界）**：
  - 删除 `_is_type_expression` 前置探测函数；将常规函数/偏函数判定与 `TypeAdapter` 调用统一纳入 `_json_schema` 与 `_map_entry_desc` 各自的单一 `try ... except Exception:` 边界内，避免对象 `__class__` 属性抛异常时在保护边界外阻断注册。
  - 删除 `_outer_container_shape` 及容器参数解析逻辑（`get_args`、`_ARRAY_ORIGINS`、`_OBJECT_ORIGINS`）；无法由 Pydantic 直接生成完整 Schema 时，普通入口省略 Schema（`None`），Map 入口保留基本数组 Schema（`{"type": "array"}`）。
  - 删除 `_leaf_name` 与递归/泛型 typing 名称拼接逻辑；`_type_name` 仅安全读取字符串、类名或直接 `origin.__name__`，异常时通过 C 级 `type(obj).__name__` 降级（失败则 `"Unknown"`），`_callable_name` 同步使用 `_safe_class_name`。
- **P2（Group 描述标量简化）**：
  - 简化 `_descriptive_scalar`：通过精确 `type(value)` 身份检查直接保留严格 JSON 兼容的内建标量（`None`、`bool`、`int`、`str` 及有限 `float`），删除对 `int()`/`float()`/`bool()`/`str()` 子类转换方法的调用；数值子类或自定义对象直接降级为安全类型名或 `"Unknown"`。
- 生产代码 `src/autoagent/host/metadata.py` 从 547 行进一步精简至 461 行（全部生产代码共 651 行）。

### 回归测试与最新验证结果

- 新增 P1 回归 `test_p1_broken_class_attr_annotation_workflow_ir_ordinary_and_map`：使用 `@property def __class__` 抛 `RuntimeError` 的原生注解覆盖普通与 Map 入口的 `Workflow` 与预编译 `WorkflowIR` 注册、严格 JSON 序列化及 Core `Invocation` 原生执行。
- 新增 P2 回归 `test_p2_numeric_subclass_group_metadata_never_calls_user_conversion`：使用 `__int__` / `__float__` 抛 `RuntimeError` 的 `int` / `float` 子类作为子 Workflow 的 `id` / `version`，覆盖父 `Workflow` 与预编译 `WorkflowIR` 注册、Group 降级输出、严格 JSON 序列化及原生执行。

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| Host 包测试（严格警告） | `uv run pytest packages/autoagent-host/tests -v -W error` | 22 passed |
| Host 隔离依赖测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest packages/autoagent-host/tests -v -W error` | 22 passed |
| Workspace 全量测试 | `uv run pytest` | 886 passed（Core 864 + Host 22） |
| 全仓 Ruff Lint | `uv run ruff check .` | All checks passed |
| Host 与全部 Python 源码 Format | `uv run ruff format --check packages/autoagent-host packages/autoagent-core/src packages/autoagent-core/tests` | 76 files already formatted |
| Package 构建 | `uv build --package autoagent-host` | sdist 与 wheel 构建成功 |
| 补丁空白检查 | `git diff --check` | 通过 |
