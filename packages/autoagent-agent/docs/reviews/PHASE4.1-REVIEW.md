# Agent Phase 4.1 — 实现代码审查（需修复）

> 审查基线：`a1044eff1ed1406cdd49f61fb10299ed02cc8298`，agent-rebuild；正式需求基线 `25685f9`。
> 结论：架构符合已确认方向，暂不验收；修复下列问题后复审，不重构通用 Tool/Core 契约。
> 证据：固定提交源码、正式 PHASE4.1、实现报告及新增测试源码。当前审查容器 GitHub DNS 失败，无法 checkout/独立执行完整仓库。实现报告记录 agent/isolated 59 passed、workspace 889 passed、lint/build/examples 通过；全仓 format 12 处已有文档差异未通过。以下两项最小复现独立执行，其他为确定的源码推导或明确的平台风险，不冒充全量实测。

## 1. 已符合的设计

普通 FileTools、七个 FunctionTool/Iterable、Workspace、manage_files、regex/pathspec、无 CLI、FileEdit 严格 Schema、合法 no-op、Provider 通用编码、线程工作与分片锁、FileChange 独立回调/解锁后通知、Core type/data 示例。未引入 Rule Policy/Environment/Service/ToolOutput 或改变 Core。Provider 两个 Adapter 的实际编码符合 AD-010；不要求额外模型/协议重构。

## 2. 必须修复的缺陷

源码路径以下均相对于 packages/autoagent-agent/src/autoagent/agent/builtins/files/，行号对应审查基线。

### B1 — Edit 结果预算在巨大结果分配之后检查（高）

`_content.py:458–566`：replace_all 先累积全部 norm_matches、planned、pieces，再 join/encode，最后检查 max_file_bytes。有效输入可使结果膨胀数个数量级，例如 1 MiB 的 a 文本、old_text="a"、new_text 为 1 MiB 字符串、replace_all=True，理论输出 1 TiB，远早于最终大小检查可能 OOM；即使没有膨胀，数百万单字符匹配也生成大量 Python 对象。循环中缺少逐批取消检查。CRLF 的逐字符 Python int 列表映射进一步增加内存（后者可作为有证据的优化，不强制重构）。违反 §4.3/§4.4/§5.3 的有界构建与取消要求。

修复：在分配替换内容/累积计划和 join 之前按编码准确或保守地计算并执行输出预算；限制中间表示的实际开销，采用紧凑区间、分批或等价算法，不能增加未经批准的任意匹配数限制。处理大量匹配时协作取消，结果超限无修改、无通知。回归测试使用较小预算构造大扩张，不实际申请巨量内存，覆盖合法高密度 no-op 与 replace_all。

### B2 — Diff 编辑分组合并实际为二次复杂度（高）

`_common.py:717–727`：每次合并重叠窗口使用 [*prev_spans, sp]，不断复制已累积列表。大量相邻 edit/replace_all 触发 O(n²)，即使输出预算很小仍完成所有分组和后续处理；build_edit_diff 没有 cancel_event。实现报告的 40000 行仅两处修改无法验证高密度修改。build_text_diff 的 create/delete 也先展开全部 hunk_lines 后才应用输出预算（537–585）。

修复：原地追加内部组或等价线性构建，按预算生成 diff，避免输出前全量构造 hunk 文本；长循环协作取消，允许在 UI diff 计算预算耗尽时无 diff/明确截断，不能把合法文件操作变成失败。测试密集修改、重复内容、创建/删除大量行、小 diff 预算及取消。记录实际耗时/峰值内存；不引入 Diff 框架。

### B3 — Glob/include 使用无超时的回溯正则（高）

`_search.py:37–74,116–166,871`：每个 * 直接转为 [^/]*，通过标准 re.match 执行。用户可传 a*a*...a*b，对 36 个 a 的文件名产生灾难性回溯；循环 deadline 和 cancel_event 无法中断正在执行的匹配。独立最小复现：按源码规则转译 pattern="a*"*18+"b"，匹配 "a"*36，子进程 0.5s 未返回并被终止。另 ^foo$ 配合 match 会接受 "foo\\n"，并非完整路径段匹配。Grep include 同样使用此匹配器。

修复：采用有界或非灾难性回溯的段匹配，如标准 fnmatch.translate/fullmatch 的安全实现或等价 DP；保持大小写、字符类、** 与路径分隔语义，不用 CLI，不限制正常合法 Glob。覆盖复杂不匹配模式、include、换行文件名（适用平台）、取消/时间预算。

### B4 — 可选 UI Diff 及 no-op 检测使合法 Write 失败（高）

`_content.py:338–392`：覆盖普通文件时，只要 need_change 或旧文件大小等于新文件，就强制 read_bounded_bytes；读权限不足时直接失败，即使目标目录允许原子替换文件、覆盖本来无需读旧文件。on_change 的有无改变写入能力。build_text_diff/build_edit_diff 的可选 UI 部分也未隔离生成异常，违反 §5.2/§9.2。此非要求绕过 OS 权限；应允许 OS 本来允许的原子替换。

修复：旧内容探测仅是可选 no-op/Diff 信息，读取失败或超过预算时允许正常覆盖，已确认变化照常通知，diff/additions/deletions 未知为 None；只捕获适当的可预期读取/解码/预算异常，取消正常传播，不吞真实提交错误。UI Diff 失败不阻止合法操作，已知相同才报告 no-op。回归覆盖可写父目录、不可读旧文件（非 root 或受控模拟）、回调有无等价、可选 diff 失败与真实写入失败。

### B5 — Windows junction/reparse 管理操作可能遍历并删除链接目标（高，平台风险）

`_manage.py:113–190,318–326,424–441`：copy tree 用 S_ISLNK/S_ISDIR 分类，delete tree 用 entry.is_symlink()/is_dir(follow_symlinks=False)；Windows junction 不等同于普通 symlink，lstat 可能呈目录类型，显式 delete/递归 delete 进入目标而不是删除链接目录项；copy tree 也可能跟随 junction。现有 is_link_path/is_link_entry 已检测 junction，但管理逻辑没有使用。显式 stat/move 的类型与 copy_symlink_entry 也须检查。未在真实 Windows 验证，不能断言实际损害已发生；源码缺少要求的分支是确定的。

修复：末级 junction/reparse 与普通目录统一按真实链接类型分类，绝不遍历其目标；可可靠处理的链接以平台正确 API 操作自身，不能可靠保留/删除的明确拒绝，不要求新增全平台链接框架。回归真实 Windows（或具备可运行的条件测试并诚实披露未运行），尤其外部目标目录内容不变。同步修复 cross-filesystem directory move 使用不检查取消的 shutil.rmtree（380）：复用已有安全协作删除，部分成功明确报告，勿引入事务。

### B6 — 文本输出预算与 Read limit 有绕过（中高）

`_content.py:150–212,260–300`，`_search.py:424–625,644–932`，`tools.py:47–91,195–240,458–530`：构造允许任意正 max_output_bytes；write/manage 成功字符串没有预算处理，read 空/越界/扫描不足早返回、glob/grep 无匹配早返回也未限制，长 pattern/路径/诊断可超预算；其他分支通过整体尾部截断可能删除截断或不完整说明。read 在检查 limit 前处理 budget_hit 并追加该行：例如扫描预算只读到 "a\\nbbb"、文件后续仍有内容、limit=1 时，已返回第一行后还可能追加第二行片段，违反 limit。

修复：所有 LLM 文本成功结果（图片中的元信息也适用）一致执行字节预算，保留完整诊断/摘要，太小无法表示有效结果时明确错误；不把截断的路径伪装为可使用路径。Read 达到 limit 先处理续读边界，不能额外追加行。回归小预算、长路径/模式、多诊断/零匹配、空/越界、write/manage、limit 与 scan budget 同时触发，确保不误报完整。

### B7 — Unified Diff 缺失文件末尾无换行的语义（中高）

`_common.py:511–512`：_ensure_nl 无条件补 LF，未生成标准 "\\ No newline at end of file" 标记，导致 before="a"、after="a\\n" 生成 -a/+a 两行完全相同的展示；diff_truncated=False 仍无法准确表达文件真实变化。独立最小复现：按该逻辑构造 diff，使用 GNU patch --dry-run 对无尾换行的 a 文件，退出 1（Hunk failed）。这是 source-derived 验证，不是仓库 pytest。CR-only/其他 Unicode splitlines 边界也需按实际逻辑行契约明确处理，不强制重做 diff 模块。

修复：完整 diff 正确表示尾换行和可见变化；truncated 明确只供展示；无法生成有效标准文本 patch 时返回 None 或明确截断，不冒充完整。测试无尾换行新增/删除、普通修改、完整 diff 的标准解析/应用（可在测试中用纯 Python 或 fixture 验证；运行时无 CLI 依赖）。无需实现 Undo/Patch Apply 工具。

## 3. 非阻塞建议和审查注意

- _common/_search/_content 等合计 3515 行远超过 V2 文件模块约 1000 行；新版功能范围、流式、回调与平台保护确实更多，不能只凭行数判为过度设计。先修 B1–B7，收敛重复渲染及路径分类逻辑，不要求全量重构或公共抽象。
- _search._load_gitignore 的 GitIgnoreSpec.from_lines 在读取异常保护之外；非法规则是否抛异常取决于 pathspec 行为，建议用实际依赖补测。默认 ignore_directories 在 yield 前跳过整个目录；检查明确的目录发现语义与现有需求/测试，不擅自改变过滤默认值。
- 新测试 11 项综合用例覆盖较广，但 889 passed 不代表边缘契约已满足；增加独立回归用例而非只扩大现有超长综合测试。Windows/真实 API 未验证维持披露。
- 不要求改变 no-op、read 默认值、七工具清单、第三方依赖、Provider 文本降级或 on_change 的语义；禁止引入 Rule Policy、环境/服务层或文件事务。正式设计和历史文档保持不变。

## 4. 修复及复验

以本审查及 PHASE4.1 为准，针对性修复 B1–B7，补充回归和性能证据，更新实现报告；复跑受影响包、隔离包、根集成、全量 pytest、lint/format（披露既有文档差异）、build 与示例。Windows 相关用例如无环境，报告未执行及替代验证，不能写成已实测。提交后复审；负责人确认前不标记验收。不因测试/性能优化缩减已确认合法用法。
