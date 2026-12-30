# Phase 6 — Skills 实现报告

## 交付范围

基线为 `agent-rebuild` 的 `93ef52b`。实现提交为 [`3727384`](https://github.com/lilislight/autoagent-next/commit/372738467bd745a4a5b0e54bd515a18a628ef4cc)。本报告记录实现与验证证据，提交负责人审查。

`autoagent.agent.skills` 公开以下五个对象。

| 对象 | 实际接口和行为 |
| --- | --- |
| `SkillMetadata` | 继承现有 Pydantic `Model`。必填 `name`、`description`，可选 `license`、`compatibility`、`allowed_tools`，以及默认空字典的 `metadata`、`extensions`。支持 JSON 往返，YAML 的 `allowed-tools` 映射到 `allowed_tools`，未知字段保留在 `extensions`。 |
| `Skill` | 结构化 Protocol，公开 `metadata`、`name`、`description`、`location`，以及同步方法 `read()`、`list_resources()`、`read_text(path)`、`read_bytes(path)`。 |
| `DirectorySkill(directory: str \| Path)` | 提供已解析的绝对 `directory`、主文档 `path` 和字符串 `location`。构造时解析元数据。`read()` 保留现有 Markdown 正文及换行，资源列表和内容按调用时的文件系统读取。 |
| `discover_skills(roots, *, on_error=None)` | 按传入 root 顺序扫描直接子目录，每个 root 内按目录名排序。同一实际目录只加载一次。默认抛出发现异常，传入回调可报告错误并继续。同名冲突时保留先发现的有效项，缺依赖和回调本身的异常直接传播。 |
| `render_skill_catalog(skills)` | 按输入顺序以 `name`、`description`、`location` 生成 XML 目录。空输入返回空字符串。支持任意符合 `Skill` 的实现，保留输入重复项。 |

资源路径由 Skill 根目录解释。列表使用 `/`，包含嵌套和隐藏资源，支持读取合法的内部文件及目录链接，遍历时跳过目录链接和外部文件链接。POSIX 上与 Windows 路径语法冲突的合法文件名可用 `./` 显式表示。实际读取使用普通文件 I/O，文本按 UTF-8 解码并接受 BOM，二进制保留原始字节。`examples/skills.py` 在临时目录中演示发现、Catalog 和直接读取。

Frontmatter 采用宽松加载，保留名称原值及扩展数据。PyYAML 负责 YAML 语法和类型，重复键检查发生在 merge 展开前，合法 merge 可覆盖继承的值。无法用 JSON 表达的值会报出文件位置。扩展字段的解释、Skill 选择、Prompt 组合和执行由调用方控制。

## V2 源码复用

逐段核对了正式需求 §5 指定的固定提交 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f`，沿用了以下实现思路。

| 固定源码 | 沿用与调整 |
| --- | --- |
| [models.py 17–34](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/models.py#L17-L34) | 沿用标准元数据字段和 `extensions`，移除严格命名约束和自动 invocation flag。 |
| [parser.py 11–81](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/parser.py#L11-L81) | 复用 UTF-8 BOM 解码、Frontmatter 切分、懒加载 `SafeLoader`、字段映射和带位置的错误报告。保留正文首尾与原始换行，允许 YAML alias 和 merge，移除自定义大小、节点和目录名约束。 |
| [skill.py 24–145](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/skill.py#L24-L145)、[sources.py 65–137](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/sources.py#L65-L137)、[files.py 13–45](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/files.py#L13-L45) | 沿用构造时解析元数据、实时文件读取、目录遍历和解析后检查归属的做法。以 `pathlib`、`os.scandir` 和普通文件 I/O 实现，去除 Source、分页、哈希、快照和句柄防护层。 |
| [skillset.py 65–117](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/skillset.py#L65-L117) | 复用显式 roots、直接子目录、稳定排序和同名冲突检查。用返回普通列表的函数和可选回调替代 `SkillSet` 与诊断对象。 |
| [rendering.py 21–26](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/rendering.py#L21-L26) | 沿用最小目录信息的组织方式，增加 `location`，直接返回标准库转义后的 XML 文本。 |

本阶段未移植 V2 的 Runner、Snapshot、Operations、Skill Tools 和其他 Source 实现。

## 实现规模与依赖

生产模块 4 个文件，共 428 物理行，含注释与空行。独立测试 558 行，示例 56 行。既有 CI 增加三平台 Skills 专项及示例，并在 Linux 检查隔离包、全仓和构建产物。

唯一新增第三方依赖为 `skills` extra 中的 `PyYAML>=6,<7`，由 `uv.lock` 锁定为 `6.0.4`。仅实际解析 YAML 时导入 PyYAML。基础安装可以导入 Skills 模块、使用 `SkillMetadata` 和渲染 Catalog。实际解析缺少依赖时会提示安装 `autoagent-agent[skills]`。构建后的 wheel `METADATA` 与 sdist `PKG-INFO` 均声明 `Provides-Extra: skills`，PyYAML 的依赖标记为 `extra == 'skills'`。

## 本地验证

Linux，Python 3.12.16，uv 0.13.12。测试与构建命令均从仓库根目录经 uv 执行。

| 验证项 | 结果 |
| --- | --- |
| Skills 专项，开启 `skills` | 36 通过，0 跳过。包含内部和外部符号链接用例。 |
| 独立 `examples/skills.py` | 通过，输出发现结果、XML Catalog、元数据、资源路径、模板和正文。 |
| 隔离 Agent，基础安装 | 89 通过，39 跳过。 |
| 隔离 Agent，开启 `skills` | 121 通过，7 跳过。 |
| 隔离 Agent，开启 `mcp` | 95 通过，33 跳过。 |
| 全仓，基础安装 | 934 通过，39 跳过。 |
| 全仓，同时开启 `mcp` 与 `skills` | 972 通过，1 跳过。 |
| `uv lock --check`、`ruff check .`、`ruff format --check --exclude '*.md' .` | 通过，格式检查覆盖全仓 154 个代码文件。CI 的格式检查范围覆盖 118 个文件。 |
| `uv build --package autoagent-agent` | wheel 与 sdist 均成功构建，两个产物的 `skills` extra 元数据检查通过。 |

基础和单 extra 环境按实际安装跳过其余 extra 的用例。同时开启两个 extra 时，唯一跳过的是既有的 Windows PowerShell 专用 CommandTools 用例。另行运行的 `ruff format --check .` 会检查受保护历史 Markdown 中的 Python 代码块，基线有 16 份文件会被重排，沿用已有 CI 的代码格式检查范围。

## GitHub Actions 三平台验证

矩阵验证的代码提交为 `a089202`，包含实现 `3727384` 和 CI 的基础安装修正。Linux 全仓基础测试由 `uv run --locked --all-packages --exact pytest -rs` 启动，移除此前专项测试安装的 extras，再单独运行同时开启 MCP 和 Skills 的全仓测试。[SDK Cross-Platform Tests Run 49313620386](https://github.com/lilislight/autoagent-next/actions/runs/49313620386)

| 平台 | Agent 基础 | MCP 专项 | Skills 专项 | Core | Skills 示例 | Job |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| Linux，Python 3.12.16 | 89 通过，39 跳过 | 7 通过 | 36 通过 | 845 通过 | 通过 | [151737535830](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151737535830) |
| macOS，Python 3.12.10 | 89 通过，39 跳过 | 7 通过 | 36 通过 | 845 通过 | 通过 | [151737535083](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151737535083) |
| Windows，Python 3.12.10 | 89 通过，39 跳过 | 7 通过 | 36 通过 | 845 通过 | 通过 | [151740224105](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151740224105) |

Linux CI 复核通过全部隔离环境、全仓两种安装方式、lint、格式检查和 wheel/sdist 元数据检查，测试计数与上面的本地结果一致。三个平台的 Skills 专项均执行了符号链接用例。

前两次 Windows 作业均通过 Agent、MCP 和 Skills 步骤，Core 均为 844 通过、1 失败。Core 的 `test_sync_and_async_stream_parity_with_a_chunk_mapper[timeout-timeout-async]` 预期超时失败，当次实际返回 `completed`。第三次原样重跑时 Core 全部通过，矩阵结论为 `success`。同一份 Core 代码在实现提交的 Windows 作业也曾全量通过，两个提交之间仅调整了 Linux 全仓基础测试的 uv 同步参数。[首次 Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151737535524) · [第二次 Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151738852932) · [实现提交的 Windows Job](https://github.com/lilislight/autoagent-next/actions/runs/49312800412/job/151734607726)

## 验证边界

资源归属检查采用调用时的路径解析，设计范围为普通目录文件访问。测试未验证恶意并发替换下的文件系统隔离。Catalog 遇到 XML 1.0 无法表达的字符时在渲染时明确报错，元数据加载仍遵守自身契约。正文和资源保持实时读取。性能基准不在本阶段交付范围内。

## F1 / F2 复审修复

修复以审查提交 `f4f324c` 为基线，生产代码和回归测试提交为 `a388abb`。本节记录本次验证，前文保留首次实现的证据。[复审意见](../reviews/PHASE6-REVIEW.md) · [修复提交](https://github.com/lilislight/autoagent-next/commit/a388abbb9a4aada8f3013c9bb827e25fa5786734)

- **F1。** 使用锁定的 PyYAML `6.0.4` 复现 `!!bool maybe` 的 `KeyError`，以及 `!!int ""`、`!!float ""` 的 `IndexError`。仅在 `yaml.load` 边界将这两类构造异常转换为带 `SKILL.md` 路径的 `ValueError`，保留原始 cause。回归覆盖直接构造、默认发现报错和 `on_error` 收到错误后继续发现有效 Skill。合法显式标签、alias 和 merge 的用例通过。
- **F2。** 复现了原根目录移动后被外部目录链接替换，列表返回外部文件而读取拒绝该文件的情况。`list_resources()` 在遍历前重新解析根目录路径，解析结果离开原根路径时明确报错。回归同时验证同路径普通目录替换后，正文、列表和资源仍实时读取，元数据仍为构造时的值。构造时通过目录链接定位 Skill 和读取内部资源链接的用例通过。

新增四个回归用例在修复前均失败，修复后全部通过。改动集中在现有解析和列举边界，继续使用锁定依赖和现有公开接口。

### 本地验证

Linux，Python 3.12.16，uv 0.13.12。

| 验证项 | 结果 |
| --- | --- |
| Agent 基础安装 | 89 通过，43 跳过。 |
| MCP / Skills 专项 | 分别 7 和 40 通过，均无跳过。 |
| 隔离 Agent，基础安装 | 89 通过，43 跳过。 |
| 隔离 Agent，开启 `mcp` | 95 通过，37 跳过。 |
| 隔离 Agent，开启 `skills` | 125 通过，7 跳过。 |
| 全仓，基础安装 | 934 通过，43 跳过。 |
| 全仓，同时开启 `mcp` 和 `skills` | 976 通过，1 跳过。 |
| 七个独立示例 | `models.py`、`providers.py`、`tools.py`、`file_tools.py`、`commands.py`、`mcp_tools.py`、`skills.py` 均通过。 |
| lint、format 和 lock | `ruff check .`、排除 Markdown 的全仓格式检查（154 个文件）、现有 CI 范围格式检查（118 个文件）及 `uv lock --check` 均通过。 |
| 构建与产物元数据 | wheel 与 sdist 构建成功，两个产物均只在 `skills` extra 声明 PyYAML。 |

基础和单 extra 安装按依赖配置跳过对应可选用例。Linux 双 extra 全仓测试中跳过的是既有 Windows PowerShell 专用用例。

### 三平台 CI

修复提交 `a388abb` 的三平台矩阵通过。首次 push 触发的运行中 Linux、Windows 通过，macOS 持续等待 runner。对同一提交手动触发既有工作流，三平台均通过后取消首次运行中仍排队的作业。[通过的 Run 49319764080](https://github.com/lilislight/autoagent-next/actions/runs/49319764080) · [首次 Run 49319043687](https://github.com/lilislight/autoagent-next/actions/runs/49319043687)

| 平台 | Agent 基础 | MCP 专项 | Skills 专项 | Core | 独立示例 | Job |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Linux，Python 3.12.16 | 89 通过，43 跳过 | 7 通过 | 40 通过 | 845 通过 | 7 通过 | [151759453292](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759453292) |
| macOS，Python 3.12.10 | 89 通过，43 跳过 | 7 通过 | 40 通过 | 845 通过 | 7 通过 | [151759452588](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759452588) |
| Windows，Python 3.12.10 | 89 通过，43 跳过 | 7 通过 | 40 通过 | 845 通过 | 7 通过 | [151759453267](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759453267) |

三个平台的 Skills 专项均执行了符号链接回归。Linux CI 的隔离环境、两种全仓安装、lint、format、构建及产物元数据检查均通过，与本地结果一致。Windows Core 本次通过，历史超时问题仍由 Core 负责人独立处理。
