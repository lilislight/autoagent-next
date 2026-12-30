# Phase 1 需求与验收标准 — 精简 Models 与 Core 对齐（agent-rebuild）

## 1. 实现目标与基线

在 agent-rebuild 分支（Phase 1 重启基线 4bfcb2c，包含纯 Core main）修改现有 autoagent-agent/models，实现 [DESIGN.md](../DESIGN.md) §4 的完整精简数据契约。旧 agent 分支及旧评审仅供参考；本需求替代其不再适用的模型约束，不要求恢复旧兼容行为。保持 main/core 独立，不改 Core。

## 2. 实现范围

- 普通可变 Model：extra="forbid"、validate_default=True；业务集合 list/dict，开放 JSON 数据复用 Core JsonValue；普通赋值类型别名、Literal 与判别联合。
- Content 仅 Text/Image/Audio/Video，媒体 data 为 Base64 字符串加 mime_type；各自 native 为可选 JSON 字典。
- Item 仅 Message/ToolCall/ToolResult/Reasoning，统一 LLMItem；原始 arguments 字符串，Reasoning.text 可空，保留 item/content/response native。删除 ToolOutput 与 tool.py、structured_content、旧来源及厂商扩展模型。
- LLMRequest 仅包含 model、input、instructions、tools、temperature、top_p、max_output_tokens、output_schema、provider_options。明确删除 tool_choice、parallel_tool_calls、stop_sequences；厂商参数经 provider_options，不新增对应配置模型。删除 streaming/routing 等旧字段及 strict。LLMResponse、LLMUsage、辅助方法按 DESIGN §4.4。
- 三种 Stream Chunk（Delta/Item/Completed）及仅文本批量 Embedding 按 DESIGN §4.6–4.7。
- 更新公开导出与受影响的测试，删除过时契约及兼容别名。不新增 Provider、Tool 实现、权限、Agent 编排、Core 适配层或依赖。

## 3. 实现原则

信任开发者遵守契约，不为错误使用额外构建保护机制。删除旧非空限制、工具名重复检查、响应角色检查、parse 前置检查和异常包装；不做额外的自定义 validator/serializer、范围检查、Base64/MIME/Schema/原生数据检查。不要用另一个包装类型替代已删除概念。

保留 Pydantic 标准数据类型校验及 Core 本身的合法值、隔离与执行契约。Models 不承担 Provider 业务规则。兼容差异先复现和报告，不擅自修改 Core、降低 Core 校验、引入特殊处理或改变已确认的 Agent 字段。

## 4. 代表性验收

- **模型往返**：用少量有意义的样例覆盖文本和媒体 Content、四种 Item、Request/Response/Usage、三种 Chunk、Embedding。Pydantic JSON 往返保留具体子类型、数据及 native（包含模拟加密 reasoning、ToolCall 签名、Content 原生数据）与 provider_options。验证辅助属性及 parse；无需实际网络调用。
- **去除限制**：代表性验证空输入/内容、统一 Item、原始无效 JSON arguments 等可表达，不为每个字段建立防御性测试矩阵；保留仍有效的旧测试，删除或调整被明确替换的旧约束。
- **Core ValueContract**：直接构造主要业务模型与判别联合（LLMContent、LLMItem、LLMStreamChunk、LLMRequest/Response、ToolDefinition、EmbeddingRequest/Response），验证真实 capture/materialize 及 JSON record serialize/deserialize，可恢复具体类型及 native。重点验证嵌套 list、判别联合、JsonValue 和默认值。
- **真实 Core Workflow**：在根目录 tests/ 放置少量跨包集成测试。使用实际 Operator/Workflow/Invocation、无网络 mock LLM 函数（LLMRequest -> LLMResponse），直接传给后继 Operator 消费真实 DTO，验证输出和 ToolCall/ToolResult/Reasoning native；不在 Operator 边界手写序列化转换，不 mock Core。使用实际 Stream 与 StreamReducer 从 LLMStreamChunk 取得最终 LLMResponse，注意当前 Hook 只读快照通过字段访问而非原始模型属性/isinstance。另覆盖一次 Embedding DTO 流转或等价的合同往返。Context 不作为强行保存 DTO 的方式。
- **可运行 Examples**：在 packages/autoagent-agent/examples/ 提供简洁的实际 Core Workflow 示例，覆盖普通调用及流式调用（可合成一个脚本），运行真实公开 API、无网络，展示输出及必要断言。不要为 Example 建立公共框架或新抽象。

测试以正常功能、数据契约及集成证据为主，不穷举所有误用、特殊 Python 类型及厂商行为；不要求固定测试数量、LOC 配额、性能 benchmark 或真实 API。若确有阻塞问题，报告具体复现及最小解决建议，不自行扩展需求。

## 5. 验证与交付

遵循根及包级 AGENTS.md，从仓库根目录执行：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行新增 Examples。对既有无关格式差异或环境阻塞如实记录，不扩大修改范围。依赖与 lockfile 如确需调整仅使用 uv；不新增依赖、不手改 lockfile。

在 docs/reports/REPORT-PHASE1-MODELS.md 记录实际变更、测试命令及结果、Core 集成证据、未验证事项和已知限制。源码及测试使用英文，报告用中文。Coding Agent 仅可编辑报告，不改 DESIGN、ROADMAP、DECISIONS、requirements、reviews 或 AGENTS.md。提交并 push agent-rebuild，不 merge main/core/agent，不自行标记验收。

Phase 1 验收依据是精简的公开数据契约、实际 Core 执行及负责人确认，而非离线穷举审查。
