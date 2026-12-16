# AutoAgent Host — Phase 1.1 Workflow Registry 实现报告

日期：2026-12-16
分支：`host`（基线 `82c9718`，实现提交 `058944c`）
依据：[DESIGN §7](../DESIGN.md#7-workflow-registry)、[DECISIONS](../DECISIONS.md)（HD-006、HD-007、HD-008）、[ROADMAP](../ROADMAP.md)、[PHASE1.1](../requirements/PHASE1.1.md) 及根目录 `AGENTS.md`。

本次完成 `autoagent-host` Phase 1.1 进程内 `WorkflowRegistry`、`WorkflowMetadata`、Entry Input Schema 及单源查询视图的独立实现与本地验证，待 Review 与负责人验收。

## 1. 实现内容及模块结构

在 `packages/autoagent-host/pyproject.toml` 中显式声明 `pydantic>=2.11,<3` 依赖（与 `autoagent-core` 并列），并通过 `uv lock` 与 `uv sync --all-packages` 更新根锁文件，保持 PEP 420 命名空间包结构（无 `src/autoagent/__init__.py`，保留 `src/autoagent/host/py.typed`）。未修改 `autoagent-core` 或任何只读设计文档。

| 路径 | 职责 |
| --- | --- |
| `src/autoagent/host/errors.py` | 定义 `HostError`、`WorkflowAlreadyRegisteredError`、`WorkflowNotFoundError` |
| `src/autoagent/host/_schema.py` | Python 类型注解可读格式化、基于 Pydantic `TypeAdapter` 的标准 JSON Schema 生成、未知类型外层容器结构回退、纯内置 JSON 原语冻结/解冻及可调用对象可读名称提取 |
| `src/autoagent/host/metadata.py` | 定义 frozen/slots Metadata 与查询视图 DTO，从 Core 公开 `WorkflowIR` 提取完整静态描述，并由单一 `WorkflowMetadata` 派生 Summary、轻量 Graph、按需 Definition 与 Entry Input Schema |
| `src/autoagent/host/registry.py` | 定义 `RegisteredWorkflow` 与进程内 `WorkflowRegistry`，提供 `Workflow` / `WorkflowIR` 原子注册、`(workflow_id, version)` 精确查找、当前注册项列举及各视图查询 |
| `src/autoagent/host/__init__.py` | 汇总公开 API 与类型导出（`__all__`） |
| `tests/test_registry.py` | 注册语义、编译一次与 IR 直接复用、多版本共存、重复注册拒绝、失败原子隔离、SubWorkflow 不自动注册及 Core 执行一致性测试 |
| `tests/test_metadata.py` | 全量 Metadata 字段、阶段输出 Schema 去重、控制边与条件边、嵌套 Loop、SubWorkflow 嵌套与裁剪反例、>1000 层深嵌套、零业务函数执行与对象图无 Callable/IR/原生类型驻留测试 |
| `tests/test_entry_schema_and_views.py` | 六类入口输入语义、嵌套/递归模型 `$defs` 提升、未知类型与非有限浮点数默认值回退、多入口选择规则及单一逻辑 Metadata 多视图一致性测试 |
| `tests/test_packaging.py` | PEP 420 命名空间包、`py.typed` 与公开符号导出契约测试 |

核心实现要点：

- **注册与原子发布**：`WorkflowRegistry.register` 接收已构建的 `Workflow` 或已编译的 `WorkflowIR`。传入 `Workflow` 时调用一次 `WorkflowCompiler.compile`；传入 `WorkflowIR` 时直接复用原实例。以 `(workflow_id, version)` 为唯一键，多版本并存，不推断 `latest`、不自动生成版本或 Revision/Hash、不提供注销或替换接口。先完成编译与 `extract_workflow_metadata(ir)`，全部成功后再写入内部注册表，任何编译或提取错误均不会留下半注册条目。SubWorkflow 仅作为静态展开分组描述，不自动作为独立可执行 Workflow 注册。
- **Metadata 提取与阶段输出去重**：直接读取 Core 公开的 `WorkflowIR`、`NodeIR`、`HandlerIR`、`OperatorContract`、`LoopRegionIR` 与 `WorkflowIR.groups`（不猜测节点 ID 前缀，不访问 Core 私有索引）。当 `NodeIR.unit_output_type` 与 `OperatorContract.output` 相同、`NodeIR.output_type` 与 `unit_output_type` 相同时，`NodeMetadata.unit_output` 与 `NodeMetadata.output` 置为 `None`，避免同义 Schema 重复存储；仅在阶段语义产生真实类型差异（如无显式合同的 Stream reducer `finish` 返回类型、Map 列表输出或 `Map.aggregate` 聚合返回类型）时记录对应 `TypeDescription`，同时通过 `resolved_unit_output` / `resolved_output` 属性提供便捷读取。
- **纯净 JSON 表达与零副作用提取**：所有可读名称通过安全检查提取（对可调用实例与 `StreamReducer` 实例直接读取类限定名，不调用业务函数、不触发实例动态属性探针）。生成的 JSON Schema 统一清洗非有限浮点默认值并冻结为仅含内置标量、`tuple` 与 `MappingProxyType` 的只读结构；所有 DTO 提供 `.to_dict()` 输出脱离内部引用的标准 JSON 数据（可通过 `json.dumps(..., allow_nan=False)` 严格序列化）。
- **入口输入描述（Entry Input Schema）**：完全从 `WorkflowMetadata` 派生，不重复保存第二份定义。严格区分零参入口（`accepts_input=False, mode="none", json_schema=None`）与显式 `None` 单参入口（`accepts_input=True, mode="contract", type_description="None", json_schema={"type": "null"}`）；无 `InputMapping` 的 `Map` 入口输出 `mode="map"` 与数组 Schema（未知元素类型仍保留 `{"type": "array"}` 形状，嵌套/递归模型自动提升根级 `$defs`）；带 `InputMapping` 的入口（含同时配置 `Map` 的情形，与 Core `_entry_input` 运行期语义一致）回退为 `mode="unconstrained"`；`Any` 与不可解析类型保留可读类型描述与已知外层容器结构，不强行生成伪造叶子 Schema，不阻止合法注册，也不给原生 `Invocation` 增加输入类型校验。

## 2. 公开 API 与使用示例

主要公开类型与函数：

- 注册表与异常：`WorkflowRegistry`、`RegisteredWorkflow`、`HostError`、`WorkflowAlreadyRegisteredError`、`WorkflowNotFoundError`。
- Metadata 与视图：`WorkflowMetadata`、`WorkflowSummary`、`WorkflowGraph`、`GraphNode`、`GraphEdge`、`NodeMetadata`、`EdgeMetadata`、`LoopRegionMetadata`、`WorkflowGroupMetadata`、`EntryHandlerMetadata`、`ContinuationMetadata`、`OperatorContractMetadata`、`MapMetadata`、`StreamMetadata`、`RetryMetadata`、`TimeoutMetadata`、`UserEventsMetadata`、`HookMetadata`、`TypeDescription`、`EntryInputSchema`、`EntryInputMode`、`StreamKind`、`extract_workflow_metadata`、`extract_type_description`。

使用示例：

```python
from dataclasses import dataclass

from autoagent.core import Edge, Invocation, Map, Node, Operator, Workflow
from autoagent.host import WorkflowRegistry


@dataclass
class TaskSpec:
    topic: str
    max_tokens: int = 256


def run_task(spec: TaskSpec) -> str:
    return f"{spec.topic}:{spec.max_tokens}"


workflow_v1 = Workflow(
    id="batch-research",
    version="1.0",
    nodes=(
        Node("fanout", Operator("task-runner", run_task), map=Map(max_concurrency=4)),
    ),
    edges=(),
)

registry = WorkflowRegistry()
registered = registry.register(workflow_v1)

# 1. 查找共享的可执行 WorkflowIR 并直接交由 Core Invocation 运行
ir = registry.get_ir("batch-research", "1.0")
assert ir is registered.ir
# result = await Invocation(ir, input=[TaskSpec(topic="host")]).run()

# 2. 基于单一逻辑 Metadata 查询不同视图
summary = registry.get_summary("batch-research", "1.0")
graph = registry.get_graph("batch-research", "1.0")
node_def = registry.get_node_definition("batch-research", "1.0", "fanout")
entry_schema = registry.get_entry_input_schema("batch-research", "1.0")
```

## 3. 代表性的 Workflow Metadata 示例

以下为包含 `Map`、`RetryPolicy`、`TimeoutPolicy`、条件边、零参控制边目标节点及 `SubWorkflow` placement 的工作流在注册后实际导出的 JSON 结构（`to_dict()` 输出）：

### 3.1 `WorkflowGraph`（轻量拓扑视图，不含详细 Schema 与 Hook 细节）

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
      "is_async": false,
      "is_streaming": false,
      "is_mapped": true,
      "has_continuations": false
    },
    {
      "id": "sub/exec",
      "operator_id": "task-runner",
      "is_async": false,
      "is_streaming": false,
      "is_mapped": false,
      "has_continuations": false
    },
    {
      "id": "finish",
      "operator_id": "finalizer",
      "is_async": false,
      "is_streaming": false,
      "is_mapped": false,
      "has_continuations": false
    }
  ],
  "edges": [
    {
      "id": "e_to_sub",
      "source": "fanout",
      "target": "sub/exec",
      "is_conditional": true,
      "is_control_edge": false
    },
    {
      "id": "e_to_finish",
      "source": "sub/exec",
      "target": "finish",
      "is_conditional": false,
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

### 3.2 `EntryInputSchema`（Map 入口自动生成数组描述）

```json
{
  "entry_node_id": "fanout",
  "accepts_input": true,
  "mode": "map",
  "type_description": "list[TaskSpec]",
  "json_schema": {
    "type": "array",
    "items": {
      "properties": {
        "topic": {
          "title": "Topic",
          "type": "string"
        },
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
  }
}
```

### 3.3 按需 `NodeMetadata` 示例（`fanout` 节点，保留 `contract.output` 与 Map `output` 差异且不重复 `unit_output`）

```json
{
  "id": "fanout",
  "operator_id": "task-runner",
  "entry": {
    "name": "run_task",
    "is_async": false,
    "stream_kind": null
  },
  "contract": {
    "accepts_input": true,
    "input": {
      "display": "TaskSpec",
      "json_schema": {
        "properties": {
          "topic": {
            "title": "Topic",
            "type": "string"
          },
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
    "output": {
      "display": "str",
      "json_schema": {
        "type": "string"
      }
    },
    "chunk": null
  },
  "continuations": [],
  "unit_output": null,
  "output": {
    "display": "list[str]",
    "json_schema": {
      "items": {
        "type": "string"
      },
      "type": "array"
    }
  },
  "input_mapping": null,
  "output_binding": null,
  "map": {
    "max_concurrency": 4,
    "aggregate": null
  },
  "stream": null,
  "retry": {
    "max_attempts": 2,
    "backoff_seconds": 0.5,
    "retry_on": ["TimeoutError"]
  },
  "timeout": {
    "seconds": 15.0
  },
  "user_events": null
}
```

## 4. 测试与验证结果

测试环境：Linux x86_64，Python 3.12.16，Pydantic 2.14.4，所有命令通过 `uv` 在仓库根目录执行。

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| Host 包单元测试 | `uv run pytest packages/autoagent-host/tests -v` | 23 passed |
| Host 隔离依赖测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest packages/autoagent-host/tests -v` | 23 passed |
| Workspace 全量测试 | `uv run pytest` | 887 passed（Core 864 + Host 23） |
| 全仓 Lint 检查 | `uv run ruff check .` | All checks passed |
| Host 与全部 Python 源码 Format 检查 | `uv run ruff format --check packages/autoagent-host packages/autoagent-core/src packages/autoagent-core/tests` | 全部通过（注：全仓 `ruff format --check .` 另有 9 份既有 `autoagent-core/docs/` 只读历史 Markdown 代码块格式差异，按规范保持未改） |
| Package 构建校验 | `uv build --package autoagent-host` | sdist 与 wheel 构建成功，验证包含 `py.typed` 且无 `autoagent/__init__.py` |
| Git 空白与补丁检查 | `git diff --check` | 通过 |

未执行项披露：本次未运行性能微基准（Phase 1.1 仅涉静态注册期单次提取，不介入 Core Runtime 热路径），远端跨平台 CI 待推送后由仓库流水线验证。

## 5. 尚未实现的功能及限制

严格遵守 `PHASE1.1.md` 非范围边界，以下能力留待后续阶段实施：

- **持久化与历史查询（Phase 2 / Phase 4.1）**：未实现 Codec、Storage Contract、`MemoryStorage`、`DatabaseStorage` 或任何临时存储抽象；当前仅能查询当前进程内已注册版本的 Metadata，未注册的历史版本查询与跨重启同版本结构冲突检查留待 Phase 4.1 集成。
- **生命周期与并发准入（Phase 1.5 / Phase 4.1 / Phase 4.4）**：当前 `WorkflowRegistry` 为进程内同步组件，未包含 Host 启停状态机、关闭后自动清空注册表或跨线程并发锁协调。
- **执行与外部输入边界（Phase 1.2–1.4 / Phase 3）**：未实现 Invocation / Task / Result 管理、Runtime Event / User Event 分发与缓冲、Checkpoint / Recovery、外部 JSON 输入到 Python 业务对象的反序列化及显式 Entry Schema 覆盖声明。
- **代码加载与上层服务**：不提供 Python 源文件读取、动态模块执行、项目配置写入、注销/替换接口及 Server / CLI / UI 能力。

## 6. 发现的设计问题与后续衔接说明

- **已确认的契约细节（Confirmed Findings）**：
  1. **异步生成器的 `HandlerIR.is_async` 与 `stream_kind` 组合语义**：Core `WorkflowCompiler` 对 `HandlerIR.is_async` 采用 `inspect.iscoroutinefunction` 判定，因此异步生成器（`async def gen(...) -> AsyncIterator[T]`）在 `HandlerIR` 中为 `is_async=False, stream_kind="async"`，普通协程函数为 `is_async=True, stream_kind=None`。Host `EntryHandlerMetadata` 与 `ContinuationMetadata` 原样保留 Core IR 契约；后续上层 UI / Inspector 若展示“异步执行”徽标，应同时判断 `is_async or stream_kind == "async"`。
  2. **`PEP 563` 下显式字符串前向引用的双层引号**：在启用 `from __future__ import annotations` 的模块中，显式字符串注解（如 `x: "MissingModel"`）会被 Python 编译为字面量字符串 `"'MissingModel'"`；Core 解析失败回退原值后，Host 在格式化可读类型名称时已对单层合法字符串字面量剥离外层引号，保证与非 `PEP 563` 模块一致显示为 `"MissingModel"`。
  3. **子 Workflow 描述性身份与顶层注册身份的差异**：Core 允许 `SubWorkflow` 引用的子 `Workflow` 使用空字符串或非标准描述值作为 `id` / `version`，而顶层注册身份必须为非空字符串 `(workflow_id, version)`。Host 在顶层注册入口严格执行非空字符串检查，同时在 `WorkflowGroupMetadata` 中保留子定义的 JSON 标量原值，不额外限制既有合法 Core 图。
- **未验证风险与后续阶段待确认事项（Unverified Risks）**：
  1. **跨重启同版本结构冲突的精确比较范围（待 Phase 1.6 / 2 确认）**：`DESIGN §7.1` 要求同版本存在定义结构冲突时报错并提示升级 Version。后续制定比较规则时，需明确区分核心执行拓扑/契约字段与易受环境或库次版本影响的展示字段（如 `<lambda>` 名称、Pydantic 生成的 JSON Schema 辅助标题或 `$defs` 组织细节、无法提取 Schema 时的回退字段），避免无实质语义变更的重启重注册被误判冲突。
  2. **带 `InputMapping` 入口的外部表单提示（待 Phase 1.2 / 1.6 讨论）**：当入口节点配置 `InputMapping`（含 `InputMapping` + `Map` 组合）时，真实 `invocation_input` 无法从 `OperatorContract.input` 静态推导，当前按契约统一输出 `mode="unconstrained", json_schema=None`。若未来外部调用方希望为带 `InputMapping` 的入口提供 JSON Schema 提示，可在 Phase 1.2 / 1.6 评估可选显式入口描述扩展。
- **可选改进与变更建议（Optional Improvements / Proposed Changes）**：
  - 无已确认设计语义变更建议；`DESIGN §7` 与当前已同步的 Core `WorkflowIR` / `WorkflowGroupIR` 契约完全自洽。
