# Phase 7 上下文工程与信箱实施报告

分支 `agent-rebuild`，实现提交 `c32dde4`，待复审。

## 接口与行为

`autoagent.agent.context` 新增 5 个 Python 文件（764 行）。包根导出、依赖和锁文件未变。测试 475 行，独立示例 100 行，三平台工作流增加一条示例命令。

- 历史工具包含 `segment_atomic_units`、`validate_tool_history` 与 `repair_dangling_tool_calls`。F5 每批最后一个结果归位后立即闭合单元。用户消息、三轮工具交互和最终回复切成五个单元。修复仅填补未完成项，保留已完成结果及原始顺序。
- F3 使用 `request_fingerprint` 对模型、基础指令（含 Catalog）、工具定义与输出 Schema 的规范化 JSON 做 SHA-256。临时注入不进入该接口。`TokenAnchor` 命中时扣除上次临时费用并下限归零，只让估算器扫描新增历史，再加本轮临时费用。增量估算为 O(Δ)，返回列表仍需浅复制。失配、缺失或越界时全量估算。`estimate_item_tokens` 排除 native 和媒体数据，每个媒体块额外计 1000 tokens。
- `run_context_injectors` 依次执行同步或异步 `ContextInjector`，接收 `InjectionContext`，合并为本轮 `InjectionResult`，不写回工作历史。
- F4 的 `DefaultContextCompactor` 实现 `ContextCompactor.compact(CompactionContext) -> CompactionResult`。支持关闭、绝对预算和窗口预算。先裁剪旧工具结果，再按完整单元保留尽量多的尾部，必要时分批滚动摘要并累加 Usage。主体末尾用户消息与额外保护项保持原样。超过软目标仍允许成功，硬上限、摘要窗口或单元无法容纳时抛出 `ContextLimitExceeded`。无效摘要抛出 `ValueError`。
- F6 的 `Mailbox`、`MailboxMessage`、`MailboxLimits` 与 `InMemoryMailbox` 支持跨通道统一序号、规范化 UTF-8 字节计量、非消费式 `peek` 和 `has_pending`、限量 `drain`。入队和窥视隔离可变消息。`format_mailbox_message` 保留路由头和多模态顺序。

## V2 参考与边界

对照本地 AutoAgent-legacy `63a22a0`，逐字复用 `agent/workflow/compaction.py` 的 `DEFAULT_COMPACTION_PROMPT`，通过 AST 提取字符串核对相等。参考其增量摘要、`policy.py` 的用量锚点以及 `signals.py`、`subagents.py`、`builder.py` 的信箱与消息语义。未移植旧运行时、双份历史或命令调度层。

估算值取决于字符与媒体近似，可替换 `token_estimator`。本次使用离线 Provider，未验证真实模型的摘要质量。内存信箱面向单事件循环。Phase 8 的准备请求、消费与同步写回尚未实施，仍需 Core Runtime Bindings 经 main 同步以及前两阶段验收。

## 本地验证

在仓库根目录以 uv 锁定依赖执行，隔离包使用 `--isolated --package autoagent-agent --no-dev --with pytest --with pytest-asyncio`。

| 范围 | 通过 | 跳过 |
| --- | ---: | ---: |
| Context 专项 | 41 | 0 |
| Agent 基础包 | 132 | 43 |
| 隔离基础包 | 132 | 43 |
| 隔离 mcp extra | 138 | 37 |
| 隔离 skills extra | 168 | 7 |
| 全仓基础安装 | 996 | 43 |
| 全仓同时启用 mcp、skills | 1038 | 1 |

全部 8 个独立示例运行成功。`examples/context.py` 演示中断修复、临时注入、旧输出裁剪（估算 2619 降至 131 tokens）、摘要和信箱消费。全仓 Ruff lint 通过，排除 Markdown 的格式检查 162 个文件通过。`uv build --package autoagent-agent` 成功构建 sdist 与 wheel，另核对 wheel 含全部 5 个 context 模块。

## 三平台 CI


[推送运行 51409545242](https://github.com/lilislight/autoagent-next/actions/runs/51409545242) 的 [Linux](https://github.com/lilislight/autoagent-next/actions/runs/51409545242/job/158849797170) 与 [Windows](https://github.com/lilislight/autoagent-next/actions/runs/51409545242/job/158849797071) 通过。两平台 MCP 专项 7 项、Skills 专项 40 项、Core 864 项通过。Linux 另完成三组隔离测试、两组全仓回归、lint、格式检查、构建与 PyYAML extra 元数据验证。

由于 macOS 暂未获分配运行器，另在同一提交触发[手动运行 51409959541](https://github.com/lilislight/autoagent-next/actions/runs/51409959541)。记录时两次 macOS 任务均处于 queued，尚无该平台结论。
