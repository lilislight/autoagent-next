# Phase 7 — Context Engineering & Mailbox 最终验收

- 日期：2026-12-24；负责人确认正式验收。
- 分支：`agent-rebuild`；最终生产/测试提交 `c32dde4`。
- 依据：[PHASE7.md](../requirements/PHASE7.md)、[实施报告](../reports/REPORT-PHASE7-CONTEXT.md)、DESIGN §11、AD-013/015/020/024。
- **结论：Phase 7 已验收。**

## 1. 源码与契约核对

`autoagent.agent.context` 新增 5 个生产文件（764 行）、测试 475 行、离线示例 100 行，无新增第三方依赖，包根 `autoagent.agent.__init__.py` 保持轻量：

- **F5（原子交互单元与悬挂修复，`history.py`）**：`segment_atomic_units` 在工具批次最后一条 `LLMToolResult` 归位（`pending` 归零）时立即闭合单元，避免长自治任务聚成巨型单单元；`validate_tool_history` 拒绝孤立、重复、跨 `user` 及未闭合调用；`repair_dangling_tool_calls` 按原调用顺序补齐错误结果并保留已完成项与合法历史原对象引用。
- **F3（`TokenAnchor` 与估算，`history.py`、`compactor.py`）**：`request_fingerprint` 仅哈希稳定前缀（`model`、基础 `instructions`、`tools`、`output_schema`）；`TokenAnchor` 新增 `ephemeral_tokens: int = 0`，命中时扣除上轮临时费用并仅增量扫描新增历史（$O(\Delta)$），再叠加本轮临时费用，消除重复计费；失配或越界回退全量估算；`_visible_json` 排除 `native` 与媒体 `data`，非文本媒体块按固定 1000 tokens 估算。
- **临时注入（`injector.py`）**：`run_context_injectors` 按声明顺序执行同步/异步 `ContextInjector`，跳过 `None`，合并 `instructions` 与 `items` 且不写回工作历史。
- **F4（两级压缩，`compactor.py`）**：`DefaultContextCompactor` 完整支持关闭、绝对预算与窗口预算模式，构造期严密校验参数合法性；`summary_context_window=None` 回退 `context_window`；Level 1 保护尾部最近单元与 `protected_tail_items`，裁剪旧大文本/媒体工具结果（保留 `call_id`/`name`/`is_error` 且不原地修改）；Level 2 保护最新用户消息与 `protected_tail_items`，逐字沿用 V2 `DEFAULT_COMPACTION_PROMPT` 执行分批滚雪球摘要并累加 `LLMUsage`，校验拒绝空/工具调用/截断响应；明确区分软目标与硬上限，仅超硬上限或单单元超摘要窗口时抛 `ContextLimitExceeded`。
- **F6（统一收件箱，`mailbox.py`）**：`Mailbox` Protocol 提供 `put`、`peek`、`drain`、`has_pending`；`InMemoryMailbox` 维护跨通道单调序号与 UTF-8 JSON 字节计数，`put`/`peek` 深拷贝隔离外部修改，超限拒绝不污染队列；`format_mailbox_message` 保留路由头与多模态顺序。

## 2. 验证证据与非阻塞记录

Review 逐行核对了 `context/` 全部 5 个生产文件、`test_context.py`、`test_context_compaction.py`、`examples/context.py` 与实施报告；未在审查环境独立重跑测试或查验 CI 原始日志。实现方报告的验证证据如下：

| 检查项 | 结果 |
| --- | --- |
| 本地 Context 专项 / Agent 基础与隔离包 | Context 41 passed；Agent 基础与隔离各 132 passed, 43 skipped |
| 本地单/双 extra 隔离与全仓回归 | 隔离 mcp 138/37、skills 168/7；全仓基础 996/43、双 extra 1038 passed, 1 skipped |
| 离线示例、静态检查与构建 | 8 个独立示例（含 `examples/context.py`）、Ruff lint/format（162 文件）、sdist/wheel 均通过 |
| Phase 7 CI & Phase 8 三平台复验 | [Run #51409545242](https://github.com/lilislight/autoagent-next/actions/runs/51409545242) Linux 与 Windows 通过（macOS Runner 当时排队超时）；后续在 Phase 8 完整三平台 [Run #51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410) 中 Linux / macOS / Windows 全部通过（macOS 含全部 132 项 Agent 基础测试及 `examples/context.py`） |

**非阻塞记录（接受现状）**：
1. 单独调用 `estimate_item_tokens(..., chars_per_token=float("inf"))` 未额外检查 `isfinite`（`DefaultContextCompactor.__post_init__` 已严格检查）。
2. `CompactionContext.protected_tail_items` 传入负数与 `MailboxLimits` 非正值属可信调用方边界，不增加额外防御校验。
3. 本阶段均使用离线 Mock Provider，真实模型的摘要质量留待后续真实联调按需评估。
