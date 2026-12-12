# Phase 4.1 实现与验证报告 — File Tools 与 Provider 多模态工具结果增量（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 4.1 的全部实施，包括 Provider 多模态工具结果前置增量、七个原生 Python 本地文件工具（`FileTools`）、`FileChange`/`on_change`/有界 Unified Diff、独立回调与真实 Core `UserEvents` 集成测试/示例及性能边界验证，提交供 Review Agent 审查与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`25685f9`（基于 `731042f` 合入 Core User Event 简化及正式 Phase 4.1 设计定稿）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[PHASE4.1.md](../requirements/PHASE4.1.md)、[DESIGN.md](../DESIGN.md)（§5.9–5.10、§7–8）、[DECISIONS.md](../DECISIONS.md)（AD-009 至 AD-011）、[ROADMAP.md](../ROADMAP.md)。

---

## 1. 实际实现摘要

### 1.1 Provider 前置增量（AD-010 / PHASE4.1 §8）

未新增 Provider-aware FileTools，未修改 `models/` 或 `FunctionTool`，仅对两个标准 Adapter 完成通用 `LLMToolResult` 多模态增量：

- **`ResponsesAdapter`**（`src/autoagent/agent/providers/adapters/responses.py`）：
  - 纯 `TextContent`（含空列表）保持原字符串 `output` 不变。
  - 含 `ImageContent`（纯图片或文本+图片混合）时，按原顺序编码为 `function_call_output.output` 内容数组（`input_text` 与 `input_image`，`data:<mime_type>;base64,<data>`，`detail="auto"`），保留 `call_id` 且不修改原 DTO。
  - `AudioContent` / `VideoContent` 工具结果仍显式抛出 `ProviderProtocolError`。
- **`ChatCompletionsAdapter`**（`src/autoagent/agent/providers/adapters/chat_completions.py`）：
  - 纯文本保持不变；遇到任意非文本 `LLMContent`（图片/音频/视频等）时，保留原文本顺序并追加明确说明不可传输类型的文本错误提示，仍使用原 `role="tool"` 与 `tool_call_id`；不抛 `ProviderProtocolError`、不伪造 `user` 消息、不泄漏 Base64、不改动输入 `LLMToolResult` 或 `is_error`。

### 1.2 依赖与模块组织

在 `packages/autoagent-agent/pyproject.toml` 声明 `pathspec>=0.12,<2` 与 `regex>=2024.0.0`，通过 `uv sync --all-packages` 更新 `uv.lock`（锁定 `pathspec==1.1.1`、`regex==2026.12.10`）；全程不调用 `shell`/`grep`/`rg`/`fd`/`git` 等外部 CLI；`src/autoagent/agent/__init__.py` 保持轻量不导入 `builtins`。

| 文件 | 变更类型 | 行数 | 职责说明 |
| --- | --- | ---: | --- |
| `src/autoagent/agent/builtins/__init__.py` | 新增 | 10 | 公开导出 `FileChange`、`FileChangeHandler`、`FileEdit`、`FileTools` |
| `src/autoagent/agent/builtins/files/__init__.py` | 新增 | 17 | 公开导出 `DEFAULT_IGNORE_DIRECTORIES`、`FileChange`、`FileChangeHandler`、`FileEdit`、`FileTools` |
| `src/autoagent/agent/builtins/files/models.py` | 新增 | 92 | `FileEdit`（严格 `Model` / `extra="forbid"`）、`FileChange`、`FileChangeHandler` 与默认预算常量 |
| `src/autoagent/agent/builtins/files/_common.py` | 新增 | 831 | 入口/真实目标路径解析、展示路径格式化、平台链接/特殊文件防护、64 分片进程内取消感知锁、流式多编码增量行解码、UTF-8 字符边界截断、原子写与外部修改复核、区间/线性有界 Unified Diff |
| `src/autoagent/agent/builtins/files/_content.py` | 新增 | 616 | `read_file`（流式文本 + 图片 MIME/魔数校验与固定双块返回）、`write_file`（原子写真实目标、无副作用前限检查、无变化识别）、`edit_file`（原文批量、重叠歧义检测、CRLF/CR/LF 局部映射、BOM/UTF-16 保留、合法 no-op、紧凑有界 diff） |
| `src/autoagent/agent/builtins/files/_search.py` | 新增 | 932 | `list_directory`、`glob`（大小写敏感 POSIX 段式 Glob 与目录剪枝）、`grep`（`regex` 库单次超时 + 字面模式、上下文合并、两类 `include`、流式解码与诊断）、共享 `pathspec.GitIgnoreSpec` 嵌套/继承/否定规则遍历 |
| `src/autoagent/agent/builtins/files/_manage.py` | 新增 | 478 | `manage_files`（合并 `stat`/`mkdir`/`copy`/`move`/`delete`，末级链接操作、大文件流式复制、目录复制保链接、workspace 根与祖先保护、非空删除需显式 `recursive=True`、部分失败如实报告） |
| `src/autoagent/agent/builtins/files/tools.py` | 新增 | 539 | `FileTools` 门面类（7 个稳定 `FunctionTool`、`Iterable[Tool]`、`asyncio.to_thread` + 每调用独立 `threading.Event` 协作取消、锁外同步 `_notify_change` 异常隔离） |
| `src/autoagent/agent/providers/adapters/responses.py` | 更新 | 569 | 新增 `LLMToolResult` 图片内容数组编码 |
| `src/autoagent/agent/providers/adapters/chat_completions.py` | 更新 | 605 | 新增 `LLMToolResult` 非文本内容安全文本降级 |

`src/autoagent/agent/builtins/` 全部源码合计 **3,515 行**（8 个文件）。未修改 `models/`、`tools/`、`packages/autoagent-core/` 或任何只读文档；未实现 Rule Policy、`OperationResolver`、`Environment`、`Backend`、审批、Session/EventBus 或通用 `ToolOutput`。

---

## 2. V2 源码实际对照与复用/修正情况

已实际下载并逐行对照固定基线 `lilislight/AutoAgent` 提交 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f` 下 `autoagent/agent/files/` 的 5 个源码文件：

| V2 文件与位置 | 实际复用内容 | 本阶段按 PHASE4.1 的修正与简化 |
| --- | --- | --- |
| `group.py` (`FileTools`) | 构造期 `expanduser().resolve(strict=True)` 绑定已有目录、按实例独立配置与工具选择 | 去除 `ToolGroup` 与 `FileService` 抽象，直接作为普通 `Iterable[Tool]` class 接入 `ToolSet` |
| `tools.py` (`file_tools`, `_FileTool`) | 清晰的模型侧参数描述、错误恢复指引与不泄漏内部配置的设计 | 采用 7 个标准 `FunctionTool` + `Annotated`/`Field(description=...)`，去除动态 Schema 改写、隐式 `ToolContext` 与 `ToolOutput` |
| `models.py` (`FileEdit`, `FileManagement`) | `FileEdit` 的精确匹配与 `replace_all` 语义、`manage_files` 合并低频管理操作的思路 | 去除 `FileToolsConfig`、`expected_version` 与 `FileManagement` discriminated union；`manage_files` 采用共性参数并严格校验非法组合 |
| `service.py` (`_resolve`, `_bytes`, `_decode`, `_read`, `_change`, `_write`, `_edit`) | 相对/绝对路径处理、`O_NONBLOCK` + `fstat` 拒绝特殊文件、UTF-8/BOM/UTF-16 LE/BE 与 NUL 校验、临时文件同目录原子写与权限位保留、写入前字节复核、原文批量非重叠编辑 | 区分末级目录项与真实目标（内容操作跟随有效链接且在 `target.parent` 原子写，管理操作作用于末级链接）；`read_file` 改为流式增量解码（支持 >8 MiB 文件，默认 2000 行、2000 字符单行截断，去 `column`/版本号）；`edit_file` 修复重叠歧义（`aaa` 中 `aa`）、CRLF/CR/混合换行局部保留、单次 `O(N)` 拼接、合法 no-op 且无变化不通知；`write_file` 默认创建/覆盖且不强制读取旧大文件；Diff 改为区间/线性有界算法并拆分 LLM 紧凑 diff 与独立 UI `FileChange` 回调 |
| `service.py` (`resource_locks`) | 跨实例共享的进程内规范化路径互斥锁与排序防死锁 | 简化为 64 个固定分片锁，引入 20 ms 轮询的 `cancel_event` 取消感知等待，且回调严格在锁释放后执行 |
| `service.py` (`_ignore_spec`, `_entries`, `_list`, `_search`, `_manage`) | `pathspec.GitIgnoreSpec` 嵌套/继承/否定规则、`regex` 库每行匹配 `timeout`（受剩余总预算约束）、惰性遍历、跳过二进制/不可读文件的有界诊断与不完整声明 | 去除 Cursor、目录指纹、权限过滤、搜索 `mode`；`glob` 实现严格大小写敏感 POSIX 段式匹配与前缀剪枝，显式忽略搜索根可进入并仅剥离阻塞该祖先的父 `.gitignore` 规则；`grep` 改为默认正则（`regex=True`）+ `context` 合并行输出；`manage_files` 扩展支持目录复制/移动/递归删除及 workspace 根与祖先保护 |
| `operations.py` | 仅作架构对照参考 | 严格按要求未实现 `OperationResolver` 与 Rule Policy |

---

## 3. 默认内部预算与性能/内存边界验证

### 3.1 默认资源预算（均为构造期资源保护参数，不暴露给模型）

- `max_output_bytes`：50 KiB（LLM 文本输出上限，按 UTF-8 完整字符截断）
- `max_file_bytes`：8 MiB（完整 `edit_file` 输入输出与 `write_file` 新内容上限；不限制流式 `read_file` 或 `manage_files` 复制/移动/删除）
- `max_image_bytes`：8 MiB（图片原始字节上限，独立于文本预算）
- `max_scan_bytes`：64 MiB（`read_file` 偏移扫描与 `grep` 累计扫描上限）
- `max_entries`：10,000（`list_directory`/`glob`/`grep` 累计检查项上限，含过滤与未匹配项）
- `search_timeout_seconds`：10.0 s（协作式搜索/读取时间预算）
- `regex_timeout_seconds`：5.0 s（单次 `regex.search` 上限，且不超过剩余搜索预算）
- `max_diff_bytes`：50 KiB（独立于 LLM 文本输出的 UI `FileChange.diff` 预算）
- 内部常量：`DEFAULT_READ_LIMIT = 2000`、`DEFAULT_MAX_LINE_CHARS = 2000`、`DEFAULT_MAX_GREP_LINE_CHARS = 65_536`

### 3.2 实测性能与内存证据

测试环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`pathspec 1.1.1`、`regex 2026.12.10`（使用 `tracemalloc` 与 `time.perf_counter` 实测）：

| 负载场景 | 实测耗时 | 峰值托管内存（`tracemalloc`） | 结论 |
| --- | ---: | ---: | --- |
| 12 MiB 文本文件流式 `read_file`（`offset=100001, limit=50`） | 630.5 ms | 677.3 KiB | 不受 8 MiB 编辑上限阻断，跳过前置 10 万行内存恒定有界 |
| 40,000 行重复文本 `edit_file` + 区间 Unified Diff（2 处修改） | 44.0 ms | 8,008.0 KiB | LF 快速路径 + 区间 hunk diff 规避二次复杂度与逐字符映射开销 |
| 20 层深层目录 / 12,000 个不匹配文件 `glob`（`max_entries=10000`） | 284.5 ms | 49.3 KiB | 惰性遍历严格在预算处停止并声明扫描不完整，内存随深度线性有界 |
| 灾难性回溯正则 `(a|aa)+$`（`regex_timeout_seconds=0.2`） | 201.0 ms | — | 由 `regex` 底层超时精准终止，未挂起工作线程 |

---

## 4. 跨模块与真实 Core 集成验证

1. **包内单元测试**（新增 3 个文件 11 项综合用例，加 2 项 Adapter 多模态工具结果用例）：
   - `packages/autoagent-agent/tests/test_builtins_files_content.py`：公开接口、7 工具顺序与独立性、Schema 无内部泄漏、`FileEdit` 严格校验、导入隔离、路径/链接/FIFO、编码/流式大文件/超长行/字节预算/4 种图片格式与签名、原子写入与大旧文件覆盖、批量编辑/重叠歧义/CRLF/BOM/UTF-16/no-op/外部修改冲突。
   - `packages/autoagent-agent/tests/test_builtins_files_search_and_manage.py`：`list_directory`、`glob`（`*` vs `**`、零层 `**`、字符类、大小写敏感、嵌套 `.gitignore` 继承与否定、默认忽略目录与显式根、循环链接、预算）、`grep`（正则/字面/Unicode 大小写、两类 `include`、上下文合并、跳过诊断、回溯超时、超长行不完整提示）、`manage_files`（5 种操作、非法参数组合、大文件流式复制、目录复制保链接、末级链接不误删目标、workspace 及祖先保护）。
   - `packages/autoagent-agent/tests/test_builtins_files_concurrency_and_callbacks.py`：`FileChange` 全生命周期通知与 JSON 往返、锁释放后触发回调断言、回调异常隔离、跨 `FileTools` 实例并发 `edit_file` 无丢更新、等待锁取消不提交与临时文件清理、扫描取消传播 `CancelledError` 及性能断言。
2. **真实 Core + Provider 跨包集成**（`tests/test_file_tools_core_integration.py`）：
   - PNG -> `FileTools.read_file` -> `LLMToolResult` -> 分别通过 `HTTPLLMProvider(ResponsesAdapter())` 与 `HTTPLLMProvider(ChatCompletionsAdapter())` + `MockTransport` 验证请求体编码与降级契约。
   - 真实 `Workflow` + `Map(max_concurrency=3)` 并行执行 `write_file` / `edit_file` / `read_file` -> 每调用独立 `ContextVar` 收集 -> `UserEvents(call_output=...)` 产出 `UserEventSpec(type="file.changed", data=...)` 写入 `EventSink`（含 `UserEvent.to_json()`/`from_json()` 往返）-> `OutputBinding` 仅将 `LLMToolResult` 送入 Turn 2 对话（不含 `file_changes`）-> 同时验证独立 `SimpleQueue` 收集与取消不伪造 `call_output` 事件。
3. **可运行离线 Example**（`packages/autoagent-agent/examples/file_tools_core_workflow.py`）：完整演示独立 `SimpleQueue` 回调、PNG 多模态双 Adapter 编码与真实 Core `Map` + `ContextVar` + `UserEvents` 闭环。
4. **合入 Core UserEvent 简化后的既有根集成测试修复**：`731042f` 合入 Core UserEvent 简化（`kind`/`payload` -> `type`/`data`）后，既有 `tests/test_agent_core_integration.py`（L62）与 `tests/test_provider_core_integration.py`（L131–132）仍访问旧属性导致失败；本轮已按当前 Core `UserEvent(type, data)` 契约同步更新这 2 处测试接收器断言，保持全部原行为覆盖。

---

## 5. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pathspec 1.1.1`、`regex 2026.12.10`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 新增 `pathspec==1.1.1`、`regex==2026.12.10` 并更新 `uv.lock` |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（59 passed, 0 warnings） | 原 46 项 + 2 项 Adapter 多模态 + 11 项 FileTools 综合测试 |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（59 passed, 0 warnings） | 独立包依赖声明（含 `pathspec`/`regex`）验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（889 passed, 0 warnings） | 59 项 agent + 11 项根 `tests/` Core 集成 + 819 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次代码格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（54 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（12 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 6 个示例 | 全部通过（exit 0, 0 warnings） | 含新增 `file_tools_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 12 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/requirements/PHASE3.3.md`、`PHASE4.1-FILE-TOOLS-DRAFT.md`、`PHASE4.1.md`、`docs/reviews/PHASE1-REVIEW.md`，以及 `packages/autoagent-core/docs/` 下 8 份只读设计/需求/评审文档），遵循 `AGENTS.md` 未作改动。

---

## 6. 已知限制、偏差核查与未验证事项

1. **设计偏差核查**：经逐项对照 [PHASE4.1.md](../requirements/PHASE4.1.md) 与 [DESIGN.md](../DESIGN.md)，未发现需求冲突或语义偏差；所有公共签名、默认预算、路径/链接策略、Provider 协议增量及 `FileChange` 契约均与定稿文档一致。
2. **阶段范围边界**：本阶段不实现 Rule Policy、`OperationResolver`、独立 `Environment`/`Backend` 抽象、审批/挂起运行时、Session 级 Diff 聚合、Snapshot/Undo 或 OS 级沙箱隔离；`workspace` 仅作为路径解析基准。
3. **并发与文件系统边界**：进程内分片锁协调跨 `FileTools` 实例的同目标写入，但不提供跨进程文件锁、多文件目录事务、掉电回滚或恶意 TOCTOU 竞争防护；协作式取消不能中断阻塞中的 OS syscall，提交后不回滚；`on_change` 回调在 I/O 工作线程同步运行，不保证跨调用全局顺序或 exactly-once 事务语义。
4. **编码与媒体边界**：文本仅支持严格 UTF-8（含 BOM）与带 BOM 的 UTF-16 LE/BE，不自动探测无 BOM 其他编码；图片仅支持 PNG/JPEG/GIF/WebP，暂不支持 PDF/Office/音视频；`read_file` 超长单行仅展示前缀并截断，不支持水平续读；`grep` 对超过 `65,536` 字符的单行标记为跳过并声明扫描不完整。
5. **未验证事项**：本次所有测试均在 Ubuntu Linux 上执行，Windows 平台特有的 junction/reparse point、驱动器路径与 `os.replace`/权限位行为仅按 Python 3.12 跨平台 API 编写（含 `is_junction`、`os.path.normcase`、`O_BINARY` 兼容分支），尚未在真实 Windows 宿主实测；仓库未配置独立静态类型检查器（`mypy`/`pyright`）；Provider 集成验证使用离线 `httpx.MockTransport`，未发起真实远端 API 请求。
6. **验收状态**：本报告仅记录实际实现与验证证据，不代表 Phase 4.1 已验收；提交并推送至 `agent-rebuild` 交由 Review Agent 审查与项目负责人确认。
