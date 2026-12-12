# Phase 4.1 重新实现审查（需少量修复）

> 审查源码基线：`99d0a961b4b59894fd997efe24ebd618ba7d1216`。正式需求：AD-012 简化重新实现、AD-013 基础组件测试及示例独立化。
> 结论：保留现有实现与架构，三项确定的功能缺陷需要针对性修复；暂不验收，不再次重写。
> 本轮已依负责人要求删除根 tests/ 六个临时 Agent/Core 集成测试（1827 行）和六个旧 Core Workflow 示例，替换为 Models/Provider/Tools/FileTools 四个独立使用示例。Core 与 Agent 包内测试未删除。历史需求/报告保留；现行测试要求按 AD-013，不再创建临时 Workflow 或根 tests/。
> 证据：固定提交的五个实现模块、公开导出、Adapter、包内测试与报告；本地 CPython 3.13.5 的标准库及已安装 pathspec 最小实验。容器 git ls-remote 因 GitHub DNS 失败，未独立 checkout/运行 pytest、新示例或全量 benchmark。实现报告的 61 项 Agent/隔离测试、890 项全量测试和性能数据属于原实现基线，不能作为本轮清理后的验证结果。Windows/macOS 未实机验证。

## 1. 架构及实现规模

Builtin 源码 1608 行（files.py 384、_file_content.py 343、_file_io.py 257、_file_manage.py 240、_file_search.py 379、__init__.py 5），V2 1055 行，撤回版本 4271 行。新版减少约 62.4%，相对 V2 的合理增量主要是七工具、回调、有界读写与平台链接处理。普通 FileTools 直接绑定 FunctionTool，无独立 Service、Backend、ToolGroup、ToolOutput、Policy/Host/Session 耦合。使用标准库 fnmatchcase、TextIOWrapper/BufferedReader、heapq.merge/BytesIO、difflib、tempfile、shutil；新增依赖仍仅 regex、pathspec，未发现 CLI 或特定宿主机专用第三方库。平台能力检查使用标准库，不要求为此再引入抽象。

源码确认单项 Edit 原生 count/replace、多个 Edit 惰性合并、Diff 小规模预算和可选失败隔离、原子写与工作线程锁外通知。报告给出 30 万次等长替换 1.331 ms / 2,407,925 bytes、普通 Edit 0.706 ms / 118,495 bytes、密集双项缩短 313.522 ms / 1,544,662 bytes 等证据。之前的巨量输出预分配、每匹配多个 Python 对象、重复自定义 Diff、Glob 指数回溯等设计问题实质改善。不要为剩余问题重写这些算法。

## 2. 必须修复

以下路径相对于 packages/autoagent-agent/src/autoagent/agent/builtins/，以审查基线函数名定位。

### F1 — Read 的换行展示与 Edit 精确匹配不一致（中高）

_file_io.py:text_stream 使用 TextIOWrapper(newline=None)，read_content 因此统一展示 LF；_file_content.py:edit_bytes 直接对 decode 后保留原始 CRLF/CR 的文本做 find/count/replace。普通 Windows 文件从 Read 获得的跨行文本（去掉行号）不能直接用于 Edit，替换中的 LF 也可能引入混合换行。现行 PHASE4.1 §5 要求支持 CRLF/CR/LF、保留编码/未修改区域及换行；原正式需求也明确 LF 展示可匹配 CRLF。当前测试仅匹配单行文字或显式给出 CRLF old_text，未覆盖 Read→Edit 实际使用。

本地最小验证：raw=b"first\r\nsecond\r\n"，标准 TextIOWrapper(newline=None) 读出 "first\nsecond\n"，原文 find("first\nsecond") 返回 -1。

修复：保留精确匹配、原文区间校验、replace_all 及 no-op；使 Read 展示的跨行文本可直接匹配原文，并让替换保持合理的原换行风格，保留显式 CRLF/CR 的合法使用。优先标准库和简单 fast path；只在确有 CR 的必要路径做规范化/索引映射，不为每字符创建大量 Python 对象。无需改公共参数或恢复旧复杂算法。回归：实际 Read 输出→Edit，多行 CRLF/CR、混合换行、BOM/UTF-16、无变化与重叠校验，密集 LF 快路径不退化。

### F2 — 显式搜索被 .gitignore 忽略的目录时仍过滤整个子树（中高）

_file_search.py:_entries 加载所有 workspace 内祖先 GitIgnoreSpec，并将原规则应用到搜索根内每个条目，没有解除直接针对显式根或其祖先的忽略条件。workspace/.gitignore 写入 build/，明确调用 glob(path="build", pattern="**/*.py") 或 grep(path="build",...)，祖先规则仍将 build/a.py 判为忽略，可能返回错误的无匹配。默认目录 ignore_directories 在显式根自身不应用，故只有默认过滤而无 gitignore 时可能正常。现行 §6 明确显式指定根优先进入；不应把显式访问当权限限制。

本地最小验证：GitIgnoreSpec.from_lines(["build/"]).check_file("build/a.py").include 为 True；源码确实直接使用该结果。现有测试覆盖显式 read 忽略文件及显式链接根，不覆盖被 gitignore 整体排除的目录作为 glob/grep 根。

修复：只解除使显式搜索根/其祖先被整体排除的规则影响，仍保留适用于根内子路径的其他继承规则、局部 .gitignore 和正常否定语义；不关闭全部 Gitignore，也不新建 Gitignore 引擎。补充 root build/、深层显式根、根内独立忽略规则、普通 workspace 搜索仍跳过该目录的回归。

### F3 — 纯 CR 或混合 bare CR 的 Unified Diff 不符合标准（中）

_file_content.py:add_diff 使用 StringIO(newline="").readlines() 和 difflib.unified_diff，并将以 CR 结尾的行视为正常已换行，不添加 LF 或省略标记。例 before="a\rb\r"、after="a\rc\r"，标准库生成 hunk body " a\r-b\r+c\r"，没有标准 LF 行边界；diff_truncated 仍为 False。现有混合 CR 测试只检查 diff 存在及无尾换行标记，并不验证 patch 格式。AD-012 允许复杂文本省略 Diff，无需专门实现 CR patch 算法。

修复：对不能可靠生成标准 Unified Diff 的 bare CR 文本明确省略并设置 diff_truncated=True，或用少量代码生成真实可解析的 diff；不要伪造完整 patch。普通 LF/CRLF 的无尾换行处理保持不变。补充标准格式/明确省略的回归；允许调整旧混合 CR 用例对 diff 非空的断言，但必须保留文件字节、BOM、编辑正确性断言。

## 3. 非阻塞检查与验证

- Provider Chat Completions 文本降级、Responses 原生图片结果按实际源码符合 AD-010，现有 PNG 包内测试覆盖纯图/混合/纯文本的大部分契约；建议将明确的音视频非文本降级及 Responses 不支持音视频的回归留在 Adapter 包内测试，不构造 Core Workflow。
- _file_manage 已使用 shutil 成熟复制/删除能力，拒绝不能可靠保存的 Windows 嵌套目录链接，识别 junction/未知 reparse point；保留新取消边界及部分失败诊断。Windows/macOS 实机验证仍缺失，不能宣称全平台已验证；不要求为此引入专用库或自研复制引擎。
- 不把无关可选增强升级为阻塞；如 glob 剪枝、输出美化或更多管理操作均非本轮重构目标。当前源码规模可接受，不设硬 LOC 上限。

## 4. 修复与复验

只针对 F1–F3 修复并补充精简的 Agent 包内回归，保留 V2/标准库复用及现有功能。避免新增公开接口、服务层、算法框架、宿主机依赖或临时 Core Workflow。按当前 AD-013 运行 Agent 包内、隔离包、workspace pytest、lint/format、build 及四个独立示例；代表性复测密集 Edit/Read/Grep（若改动影响性能），更新实现报告，披露平台和未执行项。报告 890 项是旧清理前基线，重新统计实际结果。正式设计/历史报告由 Plan/Review Agent 管理，负责人确认前不标记验收。
