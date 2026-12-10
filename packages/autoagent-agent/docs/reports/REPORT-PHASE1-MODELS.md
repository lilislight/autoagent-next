# Phase 1 实现与验证报告 — 精简 Models 与 Core 对齐（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 1 精简 `models` 重建及真实 `autoagent-core` 集成验证，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`231a3de`（基于纯 Core `main` 同步基线 `4bfcb2c`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §4、[PHASE1.md](../requirements/PHASE1.md)。

---

## 1. 实际变更摘要

严格按 [DESIGN.md](../DESIGN.md) §4 与 [PHASE1.md](../requirements/PHASE1.md) 重建 `packages/autoagent-agent/src/autoagent/agent/models/`，删除已废弃模型、字段、兼容别名与业务校验，未修改 `packages/autoagent-core/`、`pyproject.toml`、`uv.lock`、`src/autoagent/agent/__init__.py` 或任何只读设计/需求/评审/路线图文档。

### 1.1 源码实现（7 个文件，合计 331 行，较旧版 682 行精简 351 行）

| 文件 | 行数 | 职责与公开契约 |
| --- | ---: | --- |
| `src/autoagent/agent/models/_base.py` | 9 | `Model(BaseModel)`：普通可变 Pydantic 模型，`ConfigDict(extra="forbid", validate_default=True)` |
| `src/autoagent/agent/models/content.py` | 49 | `TextContent`、`ImageContent`、`AudioContent`、`VideoContent`（媒体为 `data: str` + `mime_type: str`，各含 `native: dict[str, JsonValue] \| None = None`）及按 `type` 判别的 `LLMContent` |
| `src/autoagent/agent/models/items.py` | 55 | `LLMRole`、`LLMMessage`、`LLMToolCall`（保留原始未解析 `arguments: str`）、`LLMToolResult`（`content` 默认空 list、`is_error: bool = False`）、`LLMReasoning`（`text: str \| None = None`）及统一按 `type` 判别的 `LLMItem` |
| `src/autoagent/agent/models/llm.py` | 97 | `LLMToolDefinition`、`LLMRequest`（仅含 `model`、`input`、`instructions`、`tools`、`temperature`、`top_p`、`max_output_tokens`、`output_schema`、`provider_options`）、`LLMUsage`、`LLMResponse`（含 `.text`/`.tool_calls`/`.reasoning`/`.media` 属性与直接委托 `TypeAdapter(target_type).validate_json(self.text)` 的 `.parse()`） |
| `src/autoagent/agent/models/streaming.py` | 40 | `LLMStreamDelta`、`LLMStreamItem`（复用 `LLMItem`）、`LLMStreamCompleted` 及按 `type` 判别的 `LLMStreamChunk` |
| `src/autoagent/agent/models/embedding.py` | 25 | `EmbeddingRequest`（批量 `input: list[str]`）与 `EmbeddingResponse`（`vectors: list[list[float]]`、复用 `LLMUsage`） |
| `src/autoagent/agent/models/__init__.py` | 56 | 仅导出上述 22 个公开符号；`src/autoagent/agent/__init__.py` 维持仅导出 `__version__` |

### 1.2 删除与收敛内容

- 删除 `src/autoagent/agent/models/tool.py`（移除 `ToolOutput`）。
- 删除已废弃类型与别名：`LLMNativeData`、`LLMSource`、`URLSource`、`DataSource`、`AssetSource`、`ProviderSource`、`FileContent`、`LLMMediaContent`、`LLMOutputItem`、`LLMProviderItem`、`LLMNamedToolChoice`、`LLMToolChoice`、`LLMReasoningOptions`、`LLMTextFormat`、`LLMJsonFormat`、`LLMJsonSchemaFormat`、`LLMTextOutputFormat`、`LLMModality`、`LLMOutputOptions`、`LLMProviderOptions`、`LLMFinishReason`、`LLMStructuredOutputError`、`LLMStreamDeltaKind`、`EmbeddingItem`、`EmbeddingInput`、`EmbeddingVector`、`EmbeddingUsage`。
- 删除旧业务校验与冻结限制：取消 `frozen=True`、空内容/空输入拒绝、工具名去重校验、响应/流式项角色检查、`parse()` 前置检查与异常包装；所有集合字段使用 `list`/`dict` + `default_factory`，开放 JSON 数据统一复用 `from autoagent.core import JsonValue`，类型别名采用普通赋值。
- 依赖保持不变：`packages/autoagent-agent/pyproject.toml` 仍仅声明 `autoagent-core` 与 `pydantic>=2.11,<3`，未新增任何依赖。

---

## 2. 真实 Core 集成证据与示例

所有集成验证均基于仓库当前 `autoagent-core` 真实公开 API 运行，未 mock Core、未修改 Core、未在 Operator 边界手写 DTO/JSON 转换层：

1. **Core `ValueContract` 往返验证（`packages/autoagent-agent/tests/test_models_embedding_and_packaging.py::test_core_value_contract_capture_materialize_and_serde`）**：
   - 直接构造 `ValueContract` 覆盖 `LLMContent`、`LLMItem`、`LLMStreamChunk`、`LLMToolDefinition`、`LLMRequest`、`LLMResponse`、`LLMUsage`、`EmbeddingRequest`、`EmbeddingResponse`。
   - 实测 `capture()` → `materialize()`（返回分离实例并保持具体子类）及 `serialize()` → `json.dumps`/`json.loads` → `deserialize()`（完整恢复嵌套 `list`、判别联合、`JsonValue`、`native` 字典与默认值）。
2. **真实 Core Workflow 跨包集成测试（`tests/test_agent_core_integration.py`）**：
   - `test_llm_request_response_tool_call_and_native_flow_in_core_workflow`：通过 `Workflow` + `WorkflowCompiler` + `Invocation` 运行 `turn_1 (LLMRequest -> LLMResponse)` → 条件边（`ConditionContext` 读取只读快照 `ctx.output.finish_reason`）→ `tool (LLMResponse -> LLMRequest)` → `turn_2 (LLMRequest -> LLMResponse)`，验证无网络模拟 LLM 与工具执行间直接传递真实 DTO，且 `LLMReasoning.native`（模拟密文）、`LLMToolCall.native`（签名）、`LLMToolResult.native`、`TextContent.native` 及 `LLMResponse.native` 完整流转，最终通过 `final_response.parse(WeatherAnswer)` 解析结构化输出。
   - `test_streaming_llm_chunks_reduced_to_llm_response_in_core_workflow`：使用 `AsyncIterator[LLMStreamChunk]`、`Stream(_LLMResponseReducer())` 与 `UserEvents(chunk=...)` 运行真实流式归约；Hook 与 Reducer 通过字段访问（`chunk.type == "completed"`、`chunk.response`、`ctx.value.delta`）读取 Core 只读快照，最终直接产出 `LLMResponse` 交给下游 Operator 消费。
   - `test_embedding_dtos_flow_directly_in_core_workflow`：验证 `EmbeddingRequest -> EmbeddingResponse -> float` 直接经 Core Workflow 流转并保留 `vectors`、`usage` 与 `native`。
3. **可直接运行的无网络 Example（`packages/autoagent-agent/examples/core_models_workflow.py`）**：
   - 单脚本串联展示标准调用（`LLMRequest -> LLMResponse -> Tool -> LLMResponse` + `.parse(Summary)`）与流式调用（`AsyncIterator[LLMStreamChunk]` → Core `StreamReducer` → `LLMResponse` → 下游格式化 Operator），通过 `uv run python -W error` 实测退出码 `0`。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 14 个包均已同步，无 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（9 passed, 0 warnings） | 覆盖 Content/Item/Request/Response/Streaming/Embedding、`ValueContract` 往返及子进程导入隔离 |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（9 passed, 0 warnings） | 验证包依赖独立性 |
| 全量工作区测试 | `uv run pytest` | 通过（688 passed, 0 warnings） | 9 项 agent 单元 + 3 项根 `tests/` Core 跨包集成 + 676 项 `autoagent-core` 全部通过 |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/test_agent_core_integration.py` | 通过（13 files already formatted） | 全部新增与修改代码格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（5 处既有只读文档差异） | 见下方披露，按规则未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 生成产物正常，验证后已清理 `dist/` |
| 可运行 Example | `uv run python -W error packages/autoagent-agent/examples/core_models_workflow.py` | 通过（exit 0, 0 warnings） | 标准调用与流式调用断言及输出均正常 |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 5 处差异均位于既有只读 Markdown 文档的代码块中（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制、未验证事项与后续说明

1. **Core Hook 只读快照边界**：在 Core 的 `Condition`、`StreamReducer`、`UserEventMapper` 等 Hook 中，DTO 以只读快照（`_FrozenModel`）形式传入，调用方需通过字段访问（如 `chunk.type`、`chunk.response`、`ctx.output.finish_reason`），不可依赖 `isinstance(..., LLMStreamCompleted)` 或自定义 `@property` 方法；下游 Operator 接收的是 Core 物化后的完整 Pydantic Model 实例，可正常使用 `isinstance` 与 `.text`/`.tool_calls`/`.parse()`。
2. **协议语义与不可信输入校验不在 Models 层**：Models 仅保留 Pydantic 标准类型、Literal 与判别联合校验，不校验 Base64/MIME 合法性、工具参数 JSON 合法性、`output_schema` 严格模式或 `provider_options`/`native` 协议语义，相关边界留待 Phase 2 Provider 与 Phase 3 Tools 承担。
3. **未验证事项**：
   - 仓库 `dev` 依赖未配置独立静态类型检查器（如 `mypy`/`pyright`），本次未运行独立静态类型检查。
   - 本阶段不包含真实网络/Provider 调用、Tool 执行框架或 Agent 循环编排，仅以无网络模拟函数验证 Models 与 Core 集成。
4. **验收状态**：本报告仅记录实际实现与测试事实，不代表 Phase 1 已验收；提交至 `agent-rebuild` 分支等待评审与项目负责人确认。
