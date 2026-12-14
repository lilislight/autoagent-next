# Agent Phase 4.1 File Tools 重新实现报告

## 补充小修复（基于 `5b063e9`）

以 `agent-rebuild` 的 `5b063e9` 为基线，完成三项最小范围修复，不重构搜索模块、不新增依赖或抽象、不恢复根目录集成测试：

1. **显式搜索根的 `/**` 子树忽略规则**：`pathspec` 将 `build/**`、`**/build/**` 等规则编译为以 `/` 结尾但不含 `ps_d` 分组的正则，此前 `_file_search.py:_explicit_root_spec()` 仅检查 `ps_d` 分组而遗漏此类规则。现扩展判断为 `ps_d` 命中或编译正则以 `/` 结尾，使显式搜索被此类规则忽略的目录及其子目录可正常进入，同时保留 `**/build/**` 对更深同名目录的命中、其他路径/后缀/否定规则，以及 `*` 等全局通配符语义。Built-in 源码现为 1,728 行（`_file_search.py` 增加 3 行）。
2. **针对性回归测试**：在 `tests/test_file_tools.py` 新增 `test_glob_and_grep_enter_explicit_subtree_gitignored_roots`，用 `glob` 与 `grep` 共同覆盖 `build/**`、`**/build/**`、`build/nested/**`、`/build/nested/inherited.py`、`*.log`、`!/build/nested/saved.log` 及父级 `*` + `!kept.py` 规则在工作区扫描、显式根和深层显式根下的行为。
3. **独立示例格式**：用 `ruff format` 统一 `examples/` 下四个独立示例的格式（`file_tools.py`、`providers.py`、`tools.py` 重排，`models.py` 原已合规）。

### 验证结果

| 项目 | 实际结果 |
| --- | --- |
| `uv run pytest packages/autoagent-agent/tests/test_file_tools.py` | 24 项通过 |
| `uv run pytest packages/autoagent-agent/tests` | 70 项通过 |
| 隔离 Agent 包 pytest（`--isolated --package autoagent-agent --no-dev --with pytest --with pytest-asyncio`） | 70 项通过 |
| 工作区全量 `uv run pytest` | 896 项通过 |
| `uv run ruff check .` 与全仓 Python 文件（100 个）`ruff format --check`、`git diff --check` | 全部通过 |
| 四个独立示例（`models.py`、`providers.py`、`tools.py`、`file_tools.py`） | 均通过 |

环境为 Linux x86_64、CPython 3.12.16。本次为小范围修复，未重新运行构建和性能基准；macOS、Windows、实际 Windows junction 及真实 Provider API 未实机验证。等待后续审查与负责人确认，不视为已验收。

## 最终审查修复

以远程分支的 6207b51 为基线。新增回归在基线上得到 6 项失败、2 项通过，确认三项审查问题。修复后 FileTools 的 23 项测试全部通过。交付范围按 AD-013 执行，验证由 Agent 包内测试和独立组件示例覆盖。 [审查记录](../reviews/PHASE4.1-REIMPLEMENTATION-REVIEW.md) · [Phase 4.1 需求](../requirements/PHASE4.1.md)

| 问题 | 复现与修复 |
| --- | --- |
| F1 · Read → Edit | Read 把 CRLF 和 CR 展示为 LF，基线 Edit 在原文上按字面查找，跨行选段会匹配失败或漏掉歧义。纯 CRLF 或 CR 文件按原换行转换 LF 参数，混合文件把 LF 匹配映射回原文区间并逐个保留匹配的原换行。新增行复用区间最后一个换行，区间无换行时使用文件首个换行。含 CR 的显式参数按字面处理。测试覆盖 UTF-8/UTF-16 BOM、原文字节、no-op 无通知、歧义、replace_all 和跨 edit 重叠检查。 |
| F2 · 显式搜索根 | 搜索已被父级规则忽略的目录时，基线进入目录后仍把其所有后代视为忽略。显式根只解除命中其自身或祖先的继承目录排除效力，沿用 pathspec 已编译的匹配规则与优先级。Glob 与 Grep 共同验证继承排除、局部规则、否定规则、同一规则对更深目录的独立命中，以及工作区发现仍跳过该目录。 |
| F3 · Unified Diff | 基线把单独的 CR 当作补丁行尾，导致 hunk 缺少 LF 行界。前后版本任一含单独 CR 时，省略 Diff 并设置 diff_truncated。纯 LF、CRLF 和无尾换行继续生成标准行界和标记。测试同时验证文件成功修改、回调与工具返回。 |

改动集中在原有编辑和 Diff 函数、目录搜索的继承规则，以及 Agent 包内测试。按 wc -l 统计，Built-in 源码由 1,608 行增至 1,725 行，运行依赖仍为已锁定的 regex 与 pathspec。LF 编辑继续使用原生字符串查找与替换，只有混合换行的必要路径会生成紧凑的 CRLF 位置索引。

### 验证结果

| 项目 | 实际结果 |
| --- | --- |
| uv sync --locked --all-packages | 通过 |
| Agent 包内 pytest | 69 项通过，其中 FileTools 23 项 |
| 隔离 Agent 包 pytest（--isolated --package autoagent-agent --no-dev） | 69 项通过 |
| 工作区全量 pytest | 895 项通过 |
| Ruff lint、本次修改文件的 Ruff 格式、Git 空白检查 | 通过 |
| 全仓 Ruff 格式 | 基线已有 3 个独立示例和 13 份 Markdown 的格式差异 |
| Agent sdist 和 wheel | 构建通过，验证两份产物均含 FileTools 和 py.typed，wheel 保留命名空间 |
| AD-013 的四个独立示例 | models.py、providers.py、tools.py、file_tools.py 均通过 |

环境为 Linux x86_64、CPython 3.12.16。macOS、Windows、实际 Windows junction 和真实 Provider API 未运行。

### 代表性性能复测

同机同依赖顺序运行原有脚本，对比 6207b51 与本次修复源码。每项预热一次、计时三次，另用 tracemalloc 记录一次 Python 峰值分配。原始记录含源码 SHA-256。 [基线原始数据](../../benchmarks/phase4.1-file-tools/linux-cpython312-review-baseline.json) · [修复后原始数据](../../benchmarks/phase4.1-file-tools/linux-cpython312-review-fix.json)

| 负载 | 基线中位耗时（ms） | 修复后中位耗时（ms） | Python 峰值（字节，基线 → 修复后） |
| --- | ---: | ---: | ---: |
| 普通 Edit 和 Diff | 0.591 | 0.709 | 118,495 → 118,495 |
| 密集单项等长替换 | 1.215 | 1.369 | 2,407,925 → 2,408,197 |
| 密集双项替换并缩短 | 312.166 | 325.173 | 1,544,662 → 1,544,638 |
| 拒绝理论超大扩张 | 0.708 | 0.642 | 1,221,557 → 1,221,949 |
| Read 跳到大文件末尾 | 61.418 | 61.146 | 41,440 → 41,440 |
| Grep 扫描大文件到末尾 | 526.172 | 528.236 | 44,351 → 44,351 |
| 病理 Glob | 8.100 | 8.033 | 22,647 → 22,647 |
| 病理 Grep include | 7.823 | 7.684 | 16,176 → 16,192 |

本次样本中，密集单项编辑增加 0.154 ms，双项编辑增加 13.007 ms（约 4.2%），编辑峰值分配最大变化为 392 字节。Read、Grep 的峰值分配与基线相同。测量限于现有脚本的负载和单一 Linux 环境，未单独计时混合换行或大规模继承忽略规则。

## 重新实现首轮记录

本次从 `agent-rebuild` 的 `e6325b6` 开始，按 [Phase 4.1 正式需求](../requirements/PHASE4.1.md) 和 [AD-012](../DECISIONS.md#ad-012--phase-41-撤回首次实现以-v2-为起点简化重新实现2026-12-13) 重建七个工具。交付包括通用 Provider 编码、文件变更回调、有界 Diff 与真实 Core 组合示例。

## V2 复用与实现规模

逐个阅读了 [V2 指定提交的文件工具目录](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files) 中的六个源码文件，并从下列成熟逻辑改造实现。

| V2 来源 | 实际复用及适配 |
| --- | --- |
| `group.py`、`tools.py`、`models.py` | 保留工作目录绑定、精确编辑参数及错误恢复提示，直接用绑定方法构造现有 FunctionTool。 |
| `service.py:43–96,112–128` | 保留规范化路径、进程内路径锁和 `fnmatchcase`。锁表改为固定分片并支持等待时取消，Glob 只按路径段匹配并处理 `**`。 |
| `service.py:233–405` | 移植普通文件句柄检查、BOM 解码、编号 Read、同目录临时写入与替换、原文 `find`/重叠检查以及 `difflib.unified_diff`。Read 用标准缓冲与严格增量解码。Edit 使用原生 `count` 预估扩张，单编辑走原生替换，多编辑惰性合并区间。 |
| `service.py:459–744` | 保留 `os.scandir` 深度优先遍历、`GitIgnoreSpec` 的基于目录规则和继承、`regex.compile/search(timeout=...)`。输出采用有界文本，Grep 合并匹配上下文。 |
| `service.py:745–790` | 保留统一管理入口及路径等值检查，按新版契约补充链接末项处理。管理大文件和目录使用 `pathlib`、`shutil.copy2/copytree/rmtree`，跨文件系统移动在重命名失败后复制再删除。 |

以 `wc -l` 计，V2 参考目录为 **1,055 行**。新版 Built-in 源码为 **1,608 行**，包含 384 行工具绑定、343 行内容和 Diff、379 行发现和搜索、257 行共享路径及有界 I/O、240 行管理操作和 5 行导出。相对 V2 的增量主要用于七工具的 API、分段 Glob、按需大文件读取、取消边界、目录与链接语义和 FileChange。实现去掉了 V2 的服务协议、执行权限规划、目录指纹、版本前置条件、游标和旧结果 DTO。Provider、示例、测试及基准脚本独立于上述行数。

运行依赖只新增 V2 采用的 `regex` 和 `pathspec`，uv 锁定版本分别为 `2026.12.10` 和 `1.1.1`。文件操作使用 Python API，遵循操作系统的权限与文件系统行为。

## 验证结果

| 项目 | 实际结果 |
| --- | --- |
| `uv sync --all-packages` | 通过，依赖锁由 uv 生成 |
| Agent 包测试及新增 Core 集成测试 | 分别为 61 项和 1 项通过 |
| 隔离 Agent 包测试 | 61 项通过 |
| 工作区全量 pytest | 890 项通过 |
| Ruff lint、全仓 Python 格式、改动报告格式及 Git 空白检查 | 通过 |
| `ruff format --check .` | 报告 12 个已有 Markdown 文件的代码块格式差异 |
| Agent sdist 和 wheel | 构建通过，确认 FileTools 和 `py.typed` 入包，命名空间布局符合约定 |
| Agent 六个离线示例 | 通过 |

文件回归覆盖 BOM、换行、读取行区间、链接、不可读旧文件、精确匹配、外部修改检查、大规模扩张拒绝、密集批量替换、嵌套 Gitignore、Grep 上下文与正则超时、目录管理和部分失败。取消测试分别等待目标锁、拦在原子提交前及已进入批量复制时，检查文件状态与实际回调。跨文件系统移动用模拟 `EXDEV` 触发真实复制和源删除。

离线测试把同一 PNG 工具结果送入两种 Adapter，检查 Responses 内容块、Chat Completions 文本降级及原 DTO。Core 示例用真实并行 Workflow 和每次调用独立的 ContextVar，分别校验 Conversation 工具结果与 `file.changed` 的 type/data。两处既有根目录集成测试只对齐当前 Core 的事件字段。

## 性能与驻存

在 Linux x86_64、CPython 3.12.16 和四个可见逻辑 CPU 的环境中执行。每个工作负载预热一次、计时三次，另以 `tracemalloc` 采集一次 Python 峰值分配。扫描文件为 14,400,017 字节，候选匹配在 240,000 行之后。密集测试为 600,000 字节原文，每项编辑有 300,000 次匹配。病理 Glob 和 include 工作负载各检查 100 个具有长共同前缀的文件名。

| 负载 | 最终中位耗时（ms） | 最终 Python 峰值（字节） |
| --- | ---: | ---: |
| 普通常规 Edit 和 Diff | 0.706 | 118,495 |
| 密集单项等长替换 | 1.331 | 2,407,925 |
| 密集双项替换并缩短 | 313.522 | 1,544,662 |
| 拒绝超过 1 GB 的理论扩张 | 0.583 | 1,221,557 |
| Read 跳到大文件末尾 | 62.346 | 41,440 |
| Grep 扫描大文件到末尾匹配 | 539.918 | 44,351 |
| 病理 Glob | 8.095 | 22,647 |
| 病理 Grep include | 7.684 | 16,176 |

首轮测量发现，普通 Edit 的有界读取会按最大请求分配约 8 MiB。改为按实际文件大小读取，并在增长时分块续读后，同样工作负载的峰值从 8,421,168 降至 118,495 字节。拒绝扩张的测试同时检查源文件字节未变。Linux 两轮原始记录包含源码 SHA-256 与依赖版本。耗时用于描述此工作负载和机型，峰值为 Python 跟踪分配。 [运行脚本](../../benchmarks/phase4.1-file-tools/run_file_tools.py) · [优化前样本](../../benchmarks/phase4.1-file-tools/linux-cpython312-before-sized-read.json) · [最终样本](../../benchmarks/phase4.1-file-tools/linux-cpython312-final.json)

## 已知边界与未验证项

- macOS、Windows 和实际 Windows junction 行为未实机运行。目录复制会明确拒绝标准库无法可靠重建类型的嵌套 Windows 目录链接。跨卷移动用模拟 EXDEV 验证。
- 标准库批量操作开始后可能继续完成。管理工具在可确认时报告部分副作用，回调按成功变更发布。路径锁覆盖进程内同一规范化路径的 Write/Edit，原子替换及编辑复核依赖文件系统提供的行为。
- Grep 对超过可完整匹配长度的行给出诊断，Diff 对过大或复杂的文本明确省略。Provider 的编码验证均为离线请求，真实 API 及跨平台性能未测。
