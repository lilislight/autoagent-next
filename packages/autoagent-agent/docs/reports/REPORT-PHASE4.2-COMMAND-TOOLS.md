# Agent Phase 4.2 CommandTools 实现报告

## 审查修复与三平台 CI 验证（基于 `d000911`）

对照 [PHASE4.2-REVIEW.md](../reviews/PHASE4.2-REVIEW.md) 完成 F1–F3 最小范围修复、针对性回归测试，并建立长期三平台 GitHub Actions CI 工作流（`.github/workflows/sdk-cross-platform.yml`），在 Linux、macOS、Windows 上实机触发验证。不新增依赖、不引入新抽象、不修改只读文档或 Core 源码。

### 1. F1–F3 修复内容与回归

| 问题 | 修复内容 | 针对性回归 |
| --- | --- | --- |
| F1 · 符号链接与 `..` 词法折叠 | 移除 `commands.py` 中 `_search_path_dirs` 与 `_resolve_program` 对显式路径、`PATH` 相对目录及 `shutil.which` 返回值的 `os.path.normpath` 调用，构造基于有效 `cwd` 的绝对候选并交由 OS 解析符号链接与 `..`，同时不 `resolve()` 最终程序符号链接以保留 `.venv/bin/python` 语义。 | `test_symlink_parent_traversal_in_explicit_path_and_path_env`：POSIX（Linux/macOS）验证 `./link/../run` 与 `PATH="link/.."` 执行真实目标 `outside/run` 及 `py_alias` 符号链接身份保留；Windows 验证目录符号链接 `.\link\target`、`PATH="link"` 及 Win32 原生 `GetFullPathNameW` 行为。 |
| F2 · Windows 有效 `cwd`/`PATH`/`PATHEXT` 查找 | 在 `commands.py` 新增 `_windows_pathext`、`_windows_candidate_names`、`_search_path_dirs`、`_resolve_windows_program`（POSIX 路径继续使用标准库 `shutil.which`）。Windows 仅使用本次有效 `cwd`、`env` 中覆盖的 `PATH`/`PATHEXT`（大小写不敏感，遵循 `NoDefaultCurrentDirectoryInExePath`）返回绝对路径，不再回退读取父进程 `os.getenv("PATHEXT")` 或父进程 `os.curdir`。 | `test_windows_program_lookup_helpers`（全平台候选/路径解析单测）+ `test_windows_effective_cwd_pathext_env_powershell_and_taskkill`（Windows 实机验证宿主与子进程不同 `cwd`、空格/Unicode 路径、`PATHEXT` 顺序与收窄覆盖、大小写不敏感 `env`、可用 PowerShell 7/5.1 UTF-8 输出及 `taskkill` 树清理）。 |
| F3 · 初始 `stdin` 引用释放 | 移除 `_process.py:LocalProcess` 上的 `self._stdin_data` 实例属性，将初始 `bytes` 改为局部参数传给 `_initial_input(data)`，写入或异常/取消后在 `finally` 清空 `self._feed = None`。 | `test_initial_stdin_is_released_after_delivery`：向已完成与 `keep_stdin_open=True` 运行中进程分别发送 4 MiB 初始 stdin，验证 `not hasattr(handle, "_stdin_data")`、`handle._feed is None`、`gc.get_referents` 无残留大块对象且 `tracemalloc` 当前内存远低于输入大小，同时后续 `write`/`close_stdin` 顺序正常。 |

修复后源码规模：`commands.py` 856 行、`_process.py` 485 行、`builtins/__init__.py` 12 行（CommandTools 源码合计 1,348 行）；无新增依赖，`FileTools` 与 `autoagent-core` 源码未作改动。

### 2. 三平台 GitHub Actions CI 实机验证

新增 [.github/workflows/sdk-cross-platform.yml](../../../../.github/workflows/sdk-cross-platform.yml)（`matrix.os`: `ubuntu-latest`、`macos-latest`、`windows-latest`，Python `3.12`，`fail-fast: false`，`permissions: contents: read`，使用 `actions/checkout@v4`、`astral-sh/setup-uv@v5`、`uv sync --locked --all-packages`）。

- **首轮 CI（提交 `2e09b4d`）**：[Run 49245429187](https://github.com/lilislight/autoagent-next/actions/runs/49245429187)
  - `ubuntu-latest`（[Job 151502024473](https://github.com/lilislight/autoagent-next/actions/runs/49245429187/job/151502024473)）：通过（32s）。
  - `macos-latest`（[Job 151502025073](https://github.com/lilislight/autoagent-next/actions/runs/49245429187/job/151502025073)）：通过（26s）。
  - `windows-latest`（[Job 151502024980](https://github.com/lilislight/autoagent-next/actions/runs/49245429187/job/151502024980)）：907 通过、3 失败、1 跳过。暴露 1 处测试预期差异（Win32 `GetFullPathNameW` 原生先词法折叠 `..` 再解析符号链接，故 `test_symlink_parent_traversal_in_explicit_path_and_path_env` 的 Windows 分支误按 POSIX 语义断言）以及 2 处 `autoagent-core` 独立 Windows 失败。
- **二轮 CI（提交 `999e00c`，修正 Windows 符号链接测试预期并拆分 Agent / 示例 / Core 步骤以获取完整 Windows 证据）**：[Run 49245841179](https://github.com/lilislight/autoagent-next/actions/runs/49245841179)

| 平台与 Runner 环境 | Job 链接与状态 | Agent 包测试（含 FileTools 24 项 & CommandTools 15 项） | 独立示例（5 个） | Core 包测试（826 项） | 跳过项与原因 |
| --- | --- | --- | --- | --- | --- |
| `ubuntu-latest` · `Linux-7.0.0-1020-azure-x86_64-with-glibc2.43` · Python `3.12.16` · `uv 0.13.15` | [Job 151503414746](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414746) · **通过（35s）** | **84 passed, 1 skipped**（隔离包同结果；全仓 910 passed, 1 skipped；lint/format/build 均通过） | 全部 5 个通过 | **826 passed** | `test_windows_effective_cwd_pathext_env_powershell_and_taskkill`（Windows 专属实机测试） |
| `macos-latest` · `macOS-26.7.3-arm64-arm-64bit` · Python `3.12.10` · `uv 0.13.15` | [Job 151503414630](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414630) · **通过（29s）** | **84 passed, 1 skipped** | 全部 5 个通过 | **826 passed** | `test_windows_effective_cwd_pathext_env_powershell_and_taskkill`（Windows 专属实机测试） |
| `windows-latest` · `Windows-2025Server-10.0.26100-SP0` · Python `3.12.10` · `uv 0.13.15` | [Job 151503414047](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414047) · **失败（36s，仅 Core 步骤失败）** | **84 passed, 1 skipped**（FileTools 24 项、CommandTools 14 项含 PowerShell/PATHEXT/cwd/taskkill 全部通过） | 全部 5 个通过（含 `file_tools.py`、`commands.py`） | **824 passed, 2 failed** | `test_posix_process_group_and_escaped_inherited_pipe_cleanup`（POSIX 进程组与信号专属测试） |

### 3. 发现的 `autoagent-core` 独立 Windows 缺陷（未修改，待负责人决策）

按审查要求 §4.3，本轮未修改 `autoagent-core`，如实记录三平台 CI 在 `windows-latest` 暴露的 Core 独立问题（Linux 与 macOS 均 826/826 全通过）：

1. **`packages/autoagent-core/tests/test_subworkflow.py:784`**（`test_pause_and_checkpoint_recompile_nested_segment_in_place`，两轮 CI 均复现）：`assert restored_sink.runtime[-1].timing.elapsed_ns > 0` 失败（`AssertionError: assert 0 > 0`）。原因定位：Windows 下 `time.monotonic_ns()` 依赖系统时钟滴答（约 15.6 ms 粒度），短耗时阶段内两次采样差值为 `0`。
2. **`packages/autoagent-core/tests/test_stream.py:292`**（`test_empty_stream_does_not_finish_after_attempt_deadline[async-suppresses-cancellation]`，Run 49245429187 复现）：`TimeoutPolicy(0.02)` 下 `assert events == ["iterate", "closed"]` 失败，实际得到 `["iterate", "closed", "finish"]`，与 Windows 短超时的时钟/调度粒度相关。
3. **`packages/autoagent-core/tests/test_execution.py:641`**（`test_timeout_discards_late_results_and_finishes_operator[False]`，Run 49245841179 复现）：`assert 'completed' == 'failed'`，同样属于 Windows 下短超时与事件循环时钟粒度的竞态问题。

因上述独立 Core 问题，`windows-latest` 整条 CI Job 仍呈红色（Agent 测试与全部 5 个独立示例均已绿色通过）；后续是否单独修复 Core 的 Windows 时钟/超时测试由负责人决定。

### 4. 修复后本地验证与性能复测

本地 Linux x86_64（CPython `3.12.16`）最终复验：

- `uv sync --locked --all-packages`：通过
- `uv run pytest -rs packages/autoagent-agent/tests`：84 passed, 1 skipped
- 隔离 Agent 包 pytest（`--isolated --package autoagent-agent --no-dev --with pytest --with pytest-asyncio`）：84 passed, 1 skipped
- 全量工作区 `uv run pytest -rs`：910 passed, 1 skipped
- `uv run ruff check .` 与全仓 105 个 Python 文件 `ruff format --check`：全部通过
- `uv build --package autoagent-agent` 与全部 5 个独立示例：全部通过

同脚本复测性能，原始记录见 [linux-cpython312-review-fix.json](../../benchmarks/phase4.2-command-tools/linux-cpython312-review-fix.json)（基线 `999e00c`）：

| 负载 | 初版中位耗时（ms） | 修复后中位耗时（ms） | Python 峰值分配（字节，初版 → 修复后） |
| --- | ---: | ---: | ---: |
| `large_output_16mib` | 41.357 | 47.568 | 2,641,274 → 2,641,025 |
| `concurrent_8x1mib` | 37.644 | 37.209 | 4,271,053 → 4,142,253 |
| `paginated_read_1mib` | 17.620 | 17.564 | 1,495,126 → 1,495,156 |

内存峰值与延迟均无退化。当前等待 Review Agent 复核及负责人最终确认，未自行宣布验收或合并 `main`。

---

## 首轮实现记录（基线 `ed263b2`）

本次以远程 `agent-rebuild` 的 `ed263b2` 为基线，按 [PHASE4.2.md](../requirements/PHASE4.2.md)、[DESIGN.md §7–8.5](../DESIGN.md) 与 [AD-013 / AD-014](../DECISIONS.md) 实现本地命令执行与进程管理工具 `CommandTools`，并通过 `autoagent.agent.builtins.commands` 与 `autoagent.agent.builtins` 导出。

## 1. V2 源码复用与删除旧架构

逐一阅读了固定提交 [lilislight/AutoAgent@63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution) 中的 `local.py`、`manager.py`、`service.py`、`tools.py`、`group.py`，直接移植适用的成熟实现并按 Phase 4.2 契约调整：

| V2 来源（`63a22a0`） | 实际复用与适配 |
| --- | --- |
| `local.py:15–84`（`settle`、`LocalProcess`、`_collect`、`_append`、`_boundary`） | 复用 `settle` 抗取消清理、增量 UTF-8 解码（`errors="replace"`）、绝对字节偏移、有界尾部保留与 UTF-8 字符边界对齐。按新契约合并为单管道（`stderr=STDOUT`），底层改用 CPython `bytearray` 简化 O(1) 边界对齐与前部裁剪，去除双流索引和 `output_log`。`settle` 补充清理完成后重抛取消语义。 |
| `local.py:85–107`（`_initial_input`、`write`） | 复用输入串行锁、`drain()` 反压、关闭 stdin 及 `BrokenPipeError`/`ConnectionResetError` 处理，并确保后续 `write` 等待初始 stdin 写完后再提交，避免 `yield_seconds=0` 时的顺序竞争。 |
| `local.py:108–192`（`_stop`、`_stop_once`、`_monitor`、`wait`、`terminate`） | 复用 POSIX `start_new_session=True` + `os.killpg`（SIGTERM 宽限后 SIGKILL）、Windows `taskkill /PID /T /F` 兜底、硬超时独立监控、继承管道有界清理与 `asyncio.shield` 等待。改用公开 `loop.subprocess_exec` + `SubprocessStreamProtocol.process_exited` 事件与公开 `transport.close()`，去掉 V2 的 10ms 轮询和私有 `process._transport` 访问，并支持 `timeout=None` 无硬期限。 |
| `local.py:193–247`（`read`） | 复用非消费式 Cursor 读取、`asyncio.Condition` 等待、过期偏移标记、`has_more` 与截断诊断；输出精简为单个 `output` 字符串，去除逐行 Preview、双流合并和日志摘要。 |
| `local.py:248–276`（`_windows_process_options`、`spawn`） | 复用 Windows 隐藏控制台选项（`powershell.exe` 隐藏窗口 vs `CREATE_NO_WINDOW`）及标准管道参数，合并 `stderr=STDOUT`。 |
| `manager.py:14–140`（`ManagedProcess.stop`、`ProcessManager.start`/`get`/`records`/`aclose`/`_close_all`） | 复用单事件循环亲和检查、启动前同步容量预留、仅淘汰最早已完成记录、`shield` 启动取消清理及 `aclose` 与启动并发竞争处理。 |
| `service.py:74–239`（`_directory`、`_binary`、`_shell_binary`、`default_shell`、`shell_description`、Shell argv 与 PowerShell UTF-8 前导） | 复用目录与可执行文件解析、Windows PowerShell `SYSTEMROOT`/`WINDIR` 查找、Bash `--noprofile --norc -c` 与 PowerShell `-NoLogo -NoProfile -NonInteractive -Command` + Windows UTF-8 前导脚本。按新契约允许 `cwd` 指向工作区外目录、完整继承当前 `os.environ` 并覆盖 `env`（保留 Windows 键大小写语义），解析程序路径时保留符号链接路径以兼容虚拟环境（如 `.venv/bin/python`）。 |
| `service.py:245–377`、`tools.py:111–137`、`group.py:10–31` | 复用 `execute` 的 yield/取消清理、`manage_process` 五类操作与 5 秒写入反压期限，以及 `execute_command` / `manage_process` 两工具语义。按新契约改为 `command: str \| list[str]`、首次读取从 `cursor=0` 开始、普通 `dict` 返回与 `async with`/`aclose`。 |

**删除的 V2 旧架构**：

- `ExecutionService` / `LocalExecutionService`、`LocalExecutionBackend` / `ExecutionCapabilities` / `ResolvedExecution`
- `ToolGroup`、`_ExecutionTool`（自定义 Schema 改写和 `_prepare`）、`ToolContext`、`OperatorCallContext`、`ToolOutput`、`ToolBusinessError`
- `Session` / `Invocation` 绑定、`scope`、Host 级全局配额、`terminate_invocations`、`root_identity`
- `models.py` 联合命令/管理 DTO（`ExecCommand` / `ShellCommand` / `ProcessRequest`）、`logs.py`、`preview.py`
- 环境变量白名单、`cache_directory`/`temp_directory` 专用重定向、固定 600 秒上限与 `.bat`/`.cmd` 硬禁止

## 2. 实现规模与依赖

- **新增源码**（`wc -l`）：
  - `src/autoagent/agent/builtins/_process.py`：484 行（异步子进程、合并管道、有界 `bytearray` 缓冲、非消费 Cursor、超时监控与平台清理）
  - `src/autoagent/agent/builtins/commands.py`：802 行（`CommandTools`、Shell/路径/环境解析、实例级记录管理与两个 `FunctionTool` 绑定方法）
  - `src/autoagent/agent/builtins/__init__.py`：12 行（新增 `CommandTools` 导出，净增 7 行）
  - CommandTools 新增源码合计 **1,293 行**（对照 V2 execution 10 个文件约 1,209 行，且包含完整类型注解与字段描述）；`FileTools` 源码未作修改。
- **测试、示例与基准**：
  - `tests/test_command_tools.py`：11 组真实子进程与边界回归测试
  - `examples/commands.py`：独立使用示例（AD-013）
  - `benchmarks/phase4.2-command-tools/run_command_tools.py` 与原始测量结果
- **依赖**：无新增第三方依赖，仅使用 Python 3.12+ 标准库与既有 `pydantic`；`pyproject.toml` 与 `uv.lock` 未改动。

## 3. 验证结果

环境：Linux x86_64（`Linux-7.0.0-44-generic-x86_64-with-glibc2.43`）、CPython `3.12.16`、4 个可见逻辑 CPU。

| 项目 | 实际结果 |
| --- | --- |
| `uv sync --locked --all-packages` | 通过 |
| `uv run pytest packages/autoagent-agent/tests/test_command_tools.py` | 11 项通过 |
| `uv run pytest packages/autoagent-agent/tests` | 81 项通过 |
| 隔离 Agent 包 pytest（`--isolated --package autoagent-agent --no-dev --with pytest --with pytest-asyncio`） | 81 项通过 |
| 工作区全量 `uv run pytest` | 907 项通过 |
| `uv run ruff check .` | 全部通过 |
| 全仓 Python 文件（105 个）`ruff format --check` 与本次新增报告格式检查 | 全部通过 |
| `uv run ruff format --check .` | 报告 14 个既有只读 Markdown 文档的代码块格式差异，未改动只读文档 |
| `uv build --package autoagent-agent` | sdist 与 wheel 构建通过，已校验两产物包含 `commands.py`、`_process.py`、`py.typed` 且无 `autoagent/__init__.py` |
| 全部五个独立示例（`commands.py`、`file_tools.py`、`models.py`、`providers.py`、`tools.py`） | 均运行通过 |

测试覆盖：两工具 Schema 与导出、字面 `list[str]`（空参/空格/Unicode/元字符）、Bash 管道/重定向/无状态、缺失 Shell 时 `list[str]` 仍可用、相对/外部 `cwd` 与显式相对程序、环境继承与覆盖不污染父进程、非零退出、`yield_seconds` / `read` / `wait` 不重启、无输出长命令、`cursor=None` 空缓冲等待、合并 stdout/stderr、无换行输出、跨块 UTF-8 与非法字节替换、超过 pipe 与 `max_retained_bytes` 的连续输出淘汰、UTF-8 非字符边界对齐、多消费者非消费重读与分页、初始/持续/关闭 stdin 与写入反压超时及取消、硬 `timeout` 与 `timeout=0` 覆盖、终态 `terminate` 不覆写 `exited`、启动中/交付前/交付后/终止中取消语义、POSIX 进程组与脱离会话继承管道的有界清理、跨实例隔离、并发容量预留、仅淘汰已完成记录、`list` 截断、`aclose` 幂等及与启动竞争、跨事件循环拒绝。

## 4. 代表性性能验证

使用 [run_command_tools.py](../../benchmarks/phase4.2-command-tools/run_command_tools.py) 在上述 Linux 环境执行（每项预热 1 次、计时 3 次，另以 `tracemalloc` 采集一次 Python 峰值分配）。原始数据见 [linux-cpython312-initial.json](../../benchmarks/phase4.2-command-tools/linux-cpython312-initial.json)（含源码 SHA-256）。

| 负载 | 输出总量（字节） | 保留量（字节） | 中位耗时（ms） | Python 峰值分配（字节） |
| --- | ---: | ---: | ---: | ---: |
| `large_output_16mib`（单进程持续输出 16 MiB，`max_retained_bytes=1 MiB`） | 16,777,216 | 1,048,576 | 41.357 | 2,641,274 |
| `concurrent_8x1mib`（8 并发各 1 MiB，`max_retained_bytes=256 KiB`） | 8,388,608 | 2,097,152 | 37.644 | 4,271,053 |
| `paginated_read_1mib`（1 MiB 输出分 21 页 50 KiB 读取） | 1,048,576 | 1,048,576 | 17.620 | 1,495,126 |

结果显示：持续输出 16 MiB 时 Python 峰值内存维持在约 2.52 MiB，不随总输出线性增长；8 并发子进程与 21 页分页读取均在数十毫秒内完成且清理无残留。

## 5. 平台限制与未验证事项

- **未实机验证平台**：仅在 Linux x86_64 上运行测试与基准；macOS 与 Windows（包括 `pwsh.exe` / `powershell.exe` 5.1 UTF-8 前导、隐藏控制台选项、`PATHEXT` 查找、`taskkill /T /F` 及 Windows 大小写不敏感环境覆盖）均按标准库及 V2 成熟逻辑实现，尚未在对应操作系统实机验证。
- **OS 进程清理边界**：POSIX 依赖 `start_new_session=True` 与进程组信号；若后代进程主动创建新会话（`start_new_session=True`）脱离进程组，清理时无法保证终止该脱离进程，但 `_monitor` 会在清理超时后关闭本地管道 transport 并在结果 `error` 字段给出明确诊断，不会永久挂起。Windows 进程树清理为 `taskkill /T /F` best-effort。
- **未纳入范围**：按 AD-014 与正式需求，未实现 Rule Policy、OperationResolver、PTY/ConPTY、持久 Shell、日志落盘管理器、远程后端、Core Workflow 或跨进程恢复。
- **验收状态**：本次仅完成实现、验证与报告提交，等待后续审查及负责人确认验收。
