# Phase 4.1 实现与验证报告 — File Tools 与 Provider 多模态工具结果增量（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 4.1 初版实现及第一轮审查问题 **B1–B7** 的全部针对性修复、独立回归测试与性能/内存复验，提交供 Review Agent 复审与项目负责人验收（本报告不代表最终验收）。
>
> 审查修复基线：`a8a6885`（审查文档 [PHASE4.1-REVIEW.md](../reviews/PHASE4.1-REVIEW.md)，针对初版提交 `a1044ef`；正式需求基线 `25685f9`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[PHASE4.1.md](../requirements/PHASE4.1.md)、[PHASE4.1-REVIEW.md](../reviews/PHASE4.1-REVIEW.md)、[DESIGN.md](../DESIGN.md)（§5.9–5.10、§7–8）、[DECISIONS.md](../DECISIONS.md)（AD-009 至 AD-011）、[ROADMAP.md](../ROADMAP.md)。

---

## 1. 审查缺陷 B1–B7 修复摘要

严格保留已确认的公开接口、七个 `FunctionTool`、`ToolSet`、Models、Provider 增量及 Core 契约，未新增架构抽象或人为功能限制，逐项修复 [PHASE4.1-REVIEW.md](../reviews/PHASE4.1-REVIEW.md) 提出的 B1–B7 及 `.gitignore` 规则解析防护建议：

| 编号 | 修复位置 | 具体修复内容 | 回归验证 |
| --- | --- | --- | --- |
| **B1** | `_content.py`（`edit_file_sync`、`_normalize_lf_with_map`） | 使用紧凑 `array('I')` 坐标与共享替换模板池（每条 `FileEdit` 最多 3 个 EOL 变体）；在 `replace_all` 扫描循环内实时累加非重叠 `edit_new_bytes`，一旦 `bom_len + edit_new_bytes > max_file_bytes` 立即终止，并在分配 `pieces`/`after_text`/`after_bytes` 前精确验证最终字节数；纯 no-op 快速返回不分配输出缓冲；CRLF 映射改用 `array('I')`；在匹配、排序校验与拼接循环每 1,024/2,048 步检查 `cancel_event`。 | `test_b1_edit_prebudget_high_density_and_cooperative_cancel`（含 64 KiB->4 GiB 与性能脚本 1 MiB->1 TiB 预截断、多编辑联合超限、5 万次合法 no-op/replace_all、协作取消） |
| **B2** | `_common.py`（`build_edit_diff`、`build_text_diff`、`_emit_bounded_lines`） | `build_edit_diff` 重叠窗口分组改为原地 `list.append`（消除 `O(K^2)` 列表拷贝）；`build_text_diff` 纯 create/delete 与大改写均改为惰性生成器流式写入预算；两个 Diff 函数均支持 `cancel_event` 定期检查；达到 `max_bytes` 立即停止后续 hunk 计算与输出，提前终止时 `additions`/`deletions` 如实置 `None`（不返回偏小部分计数）。 | `test_b2_dense_diff_linear_streaming_budget_and_cancel`（5,000 行连续相邻修改、30,000 行创建/删除小预算、协作取消） |
| **B3** | `_search.py`（`_SegmentMatcher`、`_CharClass`、`_GlobMatcher`、`_compile_include_filter`） | 移除 `re.compile`/`re.match` 段匹配，改用纯迭代双指针 `_SegmentMatcher`（最坏 $O(P \cdot S)$、零递归、零正则回溯、支持 `*`/`?`/`[...]` 否定与范围、全段精确匹配不误匹配末尾 `\n`）；`glob` 与 `grep(include=...)` 共用该匹配器。 | `test_b3_glob_and_include_non_backtracking_and_newline_names`（`"a*"*18+"b"` 匹配 `"a"*36` 实测 0.50 ms、含换行文件名、字符类边界） |
| **B4** | `_content.py`（`write_file_sync`、`edit_file_sync`）、`_manage.py`（`delete`） | `write_file_sync` 中可选旧内容读取捕获 `(OSError, ValueError)`（不吞 `OperationCancelledError`），不可读/超预算时允许正常原子替换，`FileChange` 仍发通知且 `diff`/`additions`/`deletions` 为 `None`；仅在确认内容相等时报 `No changes`；`write_file`/`edit_file`/`delete` 的可选 UI Diff 生成统一异常隔离（仅透传取消），不因 UI Diff 异常破坏已合法提交的文件操作。 | `test_b4_write_unreadable_old_file_and_ui_diff_failure_isolation`（受控 `PermissionError` + POSIX 非 root `chmod 0o000`、有无回调等价、UI Diff 异常隔离、真实提交失败仍报错） |
| **B5** | `_common.py`（`is_junction_path`/`is_junction_entry`）、`_manage.py` | 新增 `_classify_path`/`_classify_dir_entry` 将 `symlink` 与 Windows `junction` 显式区分于普通 `directory`：`stat` 报告 `Type: junction`；显式与递归 `delete` 对 junction 仅调用 `os.rmdir` 删除链接项本身、绝不遍历其目标；`copy` 与跨文件系统 `move` 显式拒绝 junction；跨文件系统目录 `move` 用取消感知的 `_delete_directory_tree` 替换 `shutil.rmtree`。 | `test_b5_junction_classification_and_cross_fs_move_cancel`（Linux 受控模拟 junction 分类/删除/递归删除/复制拒绝 + `EXDEV` 跨文件系统移动取消验证；真实 Windows 宿主未执行，见 §6 披露） |
| **B6** | `_common.py`（`enforce_output_budget`、`abbreviate_preview`）、`_content.py`、`_search.py`、`_manage.py`、`tools.py` | `read_file_sync` 改为先检查 `len(rendered_lines) >= limit` 再处理 `budget_hit`，避免 `limit` 与扫描预算同时触发时追加多余行片段；所有 7 个工具（含 `read_file` 图片元信息/空文件/越界/扫描不足早返回、`write_file`、`edit_file`、`list_directory`、`glob`/`grep` 零匹配与长 pattern/多诊断、`manage_files` 全部 5 操作）统一执行 `max_output_bytes`，保留完整截断/不完整提示，绝不输出半截路径，预算过小明确报错。 | `test_b6_output_budget_all_tools_and_read_limit_boundary`（`limit=1` + `max_scan_bytes=6`、超长 pattern、多诊断、全 7 工具极小预算边界） |
| **B7** | `_common.py`（`split_eol_lines`、`_format_diff_line`、`build_text_diff`、`build_edit_diff`） | 行切分改用严格 EOL 正则（仅切分 `\r\n`/`\r`/`\n`，不按 `\u2028`/`\x0c` 拆行）；无尾换行行按标准 Unified Diff 输出 `\ No newline at end of file`；纯 CR 文件标记 `diff_truncated=True`（仅供展示不冒充无损 LF patch）。 | `test_b7_unified_diff_trailing_newline_and_patch_apply_and_gitignore_guard`（纯 Python 严格 patch 应用器验证增/删尾换行、无尾换行编辑/上下文/创建/删除、`\u2028`、纯 CR 及 `.gitignore` 解析错误诊断） |

---

## 2. 实际实现与模块结构摘要

### 2.1 Provider 前置增量（AD-010 / PHASE4.1 §8）

- **`ResponsesAdapter`**（`src/autoagent/agent/providers/adapters/responses.py`）：纯文本维持字符串 `output`；含 `ImageContent` 时按序编码为 `function_call_output.output` 的 `input_text`/`input_image` 数组；音频/视频仍抛 `ProviderProtocolError`。
- **`ChatCompletionsAdapter`**（`src/autoagent/agent/providers/adapters/chat_completions.py`）：非文本工具结果保留原文本顺序、原 `role="tool"` 与 `tool_call_id`，追加清晰文本错误说明，不抛异常、不伪造 `user` 消息、不泄漏 Base64、不改输入 DTO 或 `is_error`。

### 2.2 Built-in File Tools 源码规模

在 `packages/autoagent-agent/pyproject.toml` 声明 `pathspec>=0.12,<2` 与 `regex>=2024.0.0` 并经 `uv sync --all-packages` 锁定（`pathspec==1.1.1`、`regex==2026.12.10`）；无外部 CLI 调用；`src/autoagent/agent/__init__.py` 保持轻量不导入 `builtins`。

| 文件 | 变更类型 | 行数 | 职责说明 |
| --- | --- | ---: | --- |
| `src/autoagent/agent/builtins/__init__.py` | 新增 | 10 | 公开导出 `FileChange`、`FileChangeHandler`、`FileEdit`、`FileTools` |
| `src/autoagent/agent/builtins/files/__init__.py` | 新增 | 17 | 公开导出 `DEFAULT_IGNORE_DIRECTORIES`、`FileChange`、`FileChangeHandler`、`FileEdit`、`FileTools` |
| `src/autoagent/agent/builtins/files/models.py` | 新增 | 92 | `FileEdit`、`FileChange`、`FileChangeHandler` 与默认预算常量 |
| `src/autoagent/agent/builtins/files/_common.py` | 新增/修复 | 1,006 | 路径解析、平台链接/junction/特殊文件防护、64 分片取消感知锁、流式增量行解码、输出预算辅助、原子写与外部复核、标准有界 Unified Diff |
| `src/autoagent/agent/builtins/files/_content.py` | 新增/修复 | 918 | `read_file`、`write_file`、`edit_file`（预预算、紧凑数组、可选探测/UI Diff 隔离、严格输出预算） |
| `src/autoagent/agent/builtins/files/_search.py` | 新增/修复 | 1,103 | `list_directory`、`glob`、`grep`、非回溯 `_SegmentMatcher` 与嵌套 `pathspec.GitIgnoreSpec` 遍历 |
| `src/autoagent/agent/builtins/files/_manage.py` | 新增/修复 | 584 | `manage_files`（5 操作合并、junction 分类、取消感知跨文件系统移动、workspace 根保护） |
| `src/autoagent/agent/builtins/files/tools.py` | 新增/修复 | 541 | `FileTools` 门面类（7 个稳定 `FunctionTool`、`Iterable[Tool]`、`asyncio.to_thread` + 独立 `threading.Event`、锁外同步回调） |

`src/autoagent/agent/builtins/` 全部源码合计 **4,271 行**（8 个文件）。未修改 `models/`、`tools/`、`packages/autoagent-core/` 或任何只读文档；未实现 Rule Policy、`OperationResolver`、`Environment`、`Backend`、审批或通用 `ToolOutput`。

---

## 3. V2 源码对照与复用/修正情况

已对照固定基线 `lilislight/AutoAgent` 提交 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f` 下 `autoagent/agent/files/` 的 5 个文件：

| V2 文件与位置 | 复用内容 | 按 PHASE4.1 的修正与简化 |
| --- | --- | --- |
| `group.py` (`FileTools`) | `expanduser().resolve(strict=True)` 绑定目录、实例独立配置与工具选择 | 去除 `ToolGroup` 与 `FileService`，直接作为 `Iterable[Tool]` 接入 `ToolSet` |
| `tools.py` (`file_tools`, `_FileTool`) | 清晰的模型侧参数描述、恢复指引、不泄漏内部预算 | 7 个标准 `FunctionTool` + `Annotated`/`Field(description=...)`，去动态 Schema 与隐式 `ToolContext` |
| `models.py` (`FileEdit`, `FileManagement`) | `FileEdit` 精确匹配/`replace_all`、`manage_files` 合并管理操作 | 去除 `FileToolsConfig`、`expected_version` 与 discriminated union；共性参数加非法组合校验 |
| `service.py`（内容与锁） | `O_NONBLOCK`+`fstat`、UTF-8/BOM/UTF-16/NUL 校验、原子写/权限位/外部复核、跨实例同目标互斥 | 区分末级链接与真实目标；流式大文件 `read_file`；`edit_file` 修复重叠歧义/CRLF/no-op/预预算与紧凑坐标；64 分片取消感知锁；`on_change` 锁外同步回调与独立 UI Diff |
| `service.py`（发现与管理） | `pathspec.GitIgnoreSpec` 嵌套/继承/否定规则、`regex` 单次超时、惰性遍历与诊断 | 去 Cursor/指纹/权限过滤/`mode`；非回溯 `_SegmentMatcher`；`manage_files` 支持目录复制/移动/递归删除、junction 防护与 workspace 保护 |
| `operations.py` | 仅作后续参考 | 本期不实现 `OperationResolver` 与 Rule Policy |

---

## 4. 性能与内存边界实测证据

测试环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`pathspec 1.1.1`、`regex 2026.12.10`（`tracemalloc` + `time.perf_counter` 实测）：

| 负载场景 | 实测耗时 | 峰值托管内存（`tracemalloc`） | 结论 |
| --- | ---: | ---: | --- |
| **B1** 1 MiB `"a"` -> 每处替换为 1 MiB（理论 1 TiB）`edit_file` 预预算拦截 | 8.96 ms | 5,203.5 KiB | 扫描阶段即触发 `max_file_bytes` 中止，未分配巨大结果，无写入无回调 |
| **B2** 5,000 行连续密集相邻 `edit_file` + 双 Diff（50 KiB 上限） | 504.28 ms | 3,347.9 KiB | 原地线性合并 + 预算早停，无二次复杂度或无界内存增长 |
| **B3** 病理 Glob `"a*" * 18 + "b"` 匹配 `"a" * 36` | 0.50 ms | — | 非回溯双指针段匹配，彻底消除指数级正则回溯 |
| 12 MiB 文本文件流式 `read_file`（`offset=100001, limit=50`） | 536.36 ms | 600.9 KiB | 不受 8 MiB 编辑上限阻断，流式跳过 10 万行内存有界 |
| 40,000 行重复文本 `edit_file` + 区间 Diff（2 处修改，前轮实测） | 44.0 ms | 8,008.0 KiB | LF 快速路径 + 区间 hunk diff 规避二次复杂度 |
| 20 层深层目录 / 12,000 不匹配文件 `glob`（`max_entries=10000`，前轮实测） | 284.5 ms | 49.3 KiB | 惰性遍历严格在预算处停止并声明不完整 |
| 灾难性回溯正则 `(a\|aa)+$`（`regex_timeout_seconds=0.2`，前轮实测） | 201.0 ms | — | `regex` 底层超时精准终止 |

---

## 5. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pathspec 1.1.1`、`regex 2026.12.10`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | `pathspec==1.1.1`、`regex==2026.12.10` 锁定一致 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（66 passed, 0 warnings） | 原 59 项 + 新增 7 项独立 B1–B7 回归测试（`test_builtins_files_review_regressions.py`） |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（66 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（896 passed, 0 warnings） | 66 项 agent + 11 项根 `tests/` Core 集成 + 819 项 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次代码格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（55 files already formatted） | 全部源码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（12 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 6 个示例 | 全部通过（exit 0, 0 warnings） | 含 `file_tools_core_workflow.py` |

> **既有无关格式问题披露**：`uv run ruff format --check .` 报告的 12 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/requirements/PHASE3.3.md`、`PHASE4.1-FILE-TOOLS-DRAFT.md`、`PHASE4.1.md`、`docs/reviews/PHASE1-REVIEW.md`，以及 `packages/autoagent-core/docs/` 下 8 份只读文档），遵循 `AGENTS.md` 未作改动。
>
> **合入 Core UserEvent 简化后的既有根集成测试修复**：前轮已将 `tests/test_agent_core_integration.py` 与 `tests/test_provider_core_integration.py` 中 2 处旧 `UserEvent.kind`/`payload` 更新为当前 Core 的 `type`/`data`，保持全部原覆盖不变。

---

## 6. 已知限制、未验证平台与验收边界

1. **未验证平台（重要披露）**：本轮全部测试均在 **Ubuntu Linux x86_64** 上执行。B5 中 Windows `junction`/`reparse point` 的分类、删除、递归删除与复制拒绝分支已通过可控 monkeypatch 回归测试验证逻辑路径，但**尚未在真实 Windows 宿主环境执行**（Windows 真实 junction、`os.replace` 跨卷、`O_BINARY` 与 ACL 行为仍需在 Windows 环境中补充实测）。
2. **其他未验证事项**：仓库未配置独立静态类型检查器（`mypy`/`pyright`）；Provider 集成测试均使用离线 `httpx.MockTransport`，未发起真实远端 API 请求。
3. **设计范围与并发边界**：本阶段不实现 Rule Policy、`OperationResolver`、独立 `Environment`/`Backend`、审批/挂起运行时、Session 级 Diff/Undo 或 OS 沙箱隔离；进程内分片锁不提供跨进程文件事务或掉电回滚；协作式取消不能中断阻塞中的 OS syscall；`on_change` 回调在 I/O 工作线程同步运行，不保证跨调用全局顺序或 exactly-once 事务语义。
4. **验收状态**：本报告仅记录实际实现、B1–B7 修复及验证证据，不代表 Phase 4.1 已验收；提交至 `agent-rebuild` 交由 Review Agent 复审及项目负责人确认。
