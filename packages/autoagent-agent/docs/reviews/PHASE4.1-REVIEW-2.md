# Phase 4.1 第二轮审查 — 正确性、跨平台与实现简化

> 审查基线：`406e079b8e4e9ed68997dc689e1d7ffc6bc14dc1`；正式需求 `25685f9`；前轮审查 [PHASE4.1-REVIEW.md](PHASE4.1-REVIEW.md)。
> 结论：保留公共架构和全部既定功能，暂不验收。下一轮进行有边界的实现简化及剩余缺陷修复，不继续以复杂补丁堆叠，不引入新公共抽象。
> 证据：固定提交源码、正式需求、实现报告、回归测试。实现报告记录 agent/isolated 66 passed、workspace 896 passed、lint/build/examples 通过，全仓 format 12 处既有文档差异；Windows 未实机验证。本次 git ls-remote 因 GitHub DNS 无法解析，未独立运行完整仓库测试；通过 GitHub 接口审阅源码，并在本地 CPython 3.13.5 执行明确标注的最小分配模式复现及标准库实验，非完整仓库基准。

## 1. B1–B7 复验

| 项目 | 结果 |
|---|---|
| B1 | 扩张输出预预算、紧凑坐标、取消检查已修；高密度合法编辑中间对象开销仍突出，见 R1 |
| B2 | 分组反复列表拷贝已消除，输出惰性生成；仍先构建大量 spans/group/line offsets 等对象，见 R1 |
| B3 | 旧指数回溯已消除；自定义 _CharClass/_SegmentMatcher 可考虑用标准库简化，见 S2 |
| B4 | 旧内容读取和可选 UI diff 异常已隔离，符合 |
| B5 | junction 显式分类及删除、跨卷目录移动协作删除已修；Windows symlink 类型、其他 reparse 及部分失败仍需核查，见 R2 |
| B6 | 主要输出分支与 read limit 顺序已修；继续保留全部预算与诊断测试 |
| B7 | 无尾换行标记及严格逻辑行已修；纯 CR 明示展示而非完整 patch，符合 |

Provider、七个 FunctionTool、FileChange 回调、Core UserEvents(type,data) 组合不需要重设计。

## 2. 宿主及平台依赖审查

pyproject.toml 当前新增依赖仍只有 regex、pathspec（上一轮已确认），没有额外 SDK、CLI、pywin32/ctypes/fcntl/winreg 或 Linux 专用第三方模块。已有 httpx/pydantic/Core 依赖不变。regex 包含本地扩展，需受支持平台 wheel 或正常构建环境，不是指定 OS 或外部 grep 依赖。代码没有 Host/Session/Agent App 耦合。

O_NONBLOCK、O_BINARY、fchmod、is_junction、normcase、os.replace 是标准库及平台能力差异，保留必要处理，不将“跨平台”误解为禁止使用 os。集中在少量私有文件操作/分类函数，按能力判断；不引入 Windows/Linux backend、额外宿主专用库或 CLI。支持矩阵以 Python >=3.12 的 Linux/Windows/macOS 为目标，未实测不宣称已验证；普通本地文件语义不承诺恶意路径竞争/所有文件系统特性。

## 3. 剩余必须处理的问题

### R1 — 高密度合法 Edit 仍产生过量中间对象（高）

_content.py:576–918：使用四个 array('I') 保存坐标、模板与 edit id，但后续 pieces 每匹配存两项，并逐个构建普通 dataclass AppliedSpan；多 edit 的 sorted(range(match_total), key=tuple) 又产生大量 Python 对象；_common.py:784–1006 build_edit_diff 再生成 line_starts/group/spans，并重新构建修改后的 chunk，LLM/UI 两次调用。这意味着小文件的合法密集等长替换仍可使用远超文件大小的内存，输出预预算无法保护此场景。多条重叠 replace_all 在排序后才发现冲突，坐标总数还会随 edit 条数增长。

本地 CPython 3.13.5 用与源码相同的四数组、pieces、非 slots AppliedSpan 的分配模式（不含实际文件 I/O、解码、Diff）复现：10 万个单字符等长替换，结果 10 万字节，tracemalloc 峰值 18.44 MiB；30 万次结果 30 万字节，峰值 55.88 MiB。此为独立分配模式实验，不能当作仓库端到端测量。按规模可知默认 8 MiB 文件仍有极高内存风险，不应运行有风险的极端 OOM 复现。实现报告中的 5000 行密集修改不足以代表数百万单字符匹配。

修复原则：利用匹配迭代、原文有序合并/紧凑区间及有界输出 builder，尽量提前检测跨 edit 重叠，不再为每个字符匹配额外创建完整 Python 对象；使用已完成的 before/after 或紧凑变更数据生成共享有界 Diff，避免再次重建整块输出。保留预预算、原文匹配、重叠歧义、合法 no-op、CRLF/BOM、取消及原子写，不增加任意匹配数上限。对原有 1 TiB 理论扩张及合法密集等长/缩短/多 edit/no-op 测试，增加不同规模的实际峰值/耗时记录，避免随匹配数产生巨额对象开销。

### R2 — 平台语义仍不完整（高，真实 Windows 未执行）

_manage.py:115–135、137–190：复制链接仅 os.symlink(os.readlink(...), dst)，未保留目录 symlink 的 target_is_directory。Windows 上目标尚不存在（悬空目录链接、相对链接或目录复制过程中目标尚未创建）时默认会创建 file symlink，而非原目录 symlink。Python 3.12 官方 os.symlink 文档明确此区别：https://docs.python.org/3.12/library/os.html#os.symlink 。可利用 lstat 的 Windows 文件属性或现有信息保留链接类型；不能可靠处理时按需求明确失败，不引入平台专用依赖。普通 POSIX 链接行为不变。

_common.py:64–84 与 _manage.py:60–75：目前主要识别 symlink/junction，未覆盖其他不能可靠分类的 Windows reparse point；不能将未知目录型 reparse 当作普通目录递归。基于标准库可观察的 st_file_attributes/st_reparse_tag 等能力处理；对 OS 无法可靠识别的类型如实声明边界，不承诺全部 reparse 防御。核查 _search 遍历与管理统一分类。增加真实 Windows 条件测试（目录 symlink/悬空链接、junction 目标不变），macOS/Linux 基础 smoke。可使用跨平台 CI 验证；没有环境就报告未执行，不能用 Linux monkeypatch 冒充 Windows 实测。另核查 Windows drive-relative 路径（如 D:foo）是否意外依赖进程 cwd；按 workspace 语义明确拒绝歧义或正确解析，不禁止正常绝对/相对路径。

### R3 — 部分文件操作失败诊断仍有遗漏（中）

_manage.py:137–192：创建目标目录后，若第一项复制失败，created_root=True 但 copied_entries=0，不报告已创建目标目录；复制只读目录时先按源权限创建目标，非 root 下可能导致后续无法创建子项。跨文件系统文件/链接移动（约 455–470）复制成功后源 unlink 失败，没有像目录分支那样明确告知目标已复制、源未删除。修正这些普通文件操作语义，采用成熟标准库语义或少量辅助逻辑，保持协作取消与不承诺目录事务。测试第一项失败、跨卷 unlink 失败、只读源目录复制（适用平台/权限）。不能把部分结果当完整成功，不要求完整变更审计清单。

## 4. 有边界的简化任务（必须评估并落实可保留语义的简化）

源码从初版 3515 行增长到 4271 行（+756，约21.5%）。V2 约1061行，功能范围不同，不以行数硬性验收，不因简化删除功能。当前复杂度主要集中于内容/Diff、搜索、工具门面，而非公共架构。

### S1 — 工具门面

tools.py:541 行，七个 _make_* 工厂内再定义 async handler、_op 闭包，重复透传 workspace/预算/cancel_event 与 callback。优先使用直接 bound async methods + FunctionTool 包装（现有 FunctionTool 支持）及现有 _run_io；可在一个私有 mutation wrapper 内统一正常返回和变更通知。注意回调仍在 I/O 工作线程、提交及解锁之后；取消后实际副作用通知不应因回调移到 await 之后而丢失。保留 Schema 描述和稳定工具实例，不新增装饰器框架、工具基类或通用结果 DTO。

### S2 — 搜索

_search.py:1103 行；_CharClass/_SegmentMatcher（40–147）自行实现标准通配字符语义，_GlobMatcher 再实现段级 DP。建议优先用标准 fnmatchcase 或 fnmatch.translate 的段匹配，保留必要的 **/路径段匹配及剪枝即可。CPython 3.13.5 本地实验 a* 重复18次+b 与36字符文件名，fnmatchcase 约0.25ms，末尾换行不误匹配。不要据此宣称所有模式都有硬超时；需验证最低支持 Python 3.12、超长/未闭合括号等病理输入、原字符类语义（尤其 ^、!）及取消/预算。标准库无法保留现有语义时可使用已引入 regex 的有限匹配或保留必要最小逻辑，不强制换库、不新增依赖。避免另写完整 glob parser。共享 List/Glob/Grep 输出构建和诊断预算，保留 .gitignore/pathspec、显式根规则与有界遍历；不为简化改成无界 rglob、CLI 或删减匹配能力。

### S3 — Read/文本处理

_common.py 的增量行读取（251–433）每次循环同时 find LF 和 CR，纯 LF 密集短行会反复扫描剩余 chunk。建议使用已有 codecs 增量解码配合单次 EOL 分隔扫描（re.finditer 或等价），保留跨 chunk CRLF、BOM/UTF-16、超长单行与扫描预算、取消和严格解码。不要改成无界 readline/read_text/splitlines，也不要再造文本编码框架。只有一套逻辑行定义。

### S4 — Edit/Diff 与公共 helper

当前 build_text_diff、build_edit_diff 多套大小窗口、序列匹配、输出和行号处理，且 Edit 两次计算。优先让两条路径共用有界 Diff 生成/渲染；可对小规模使用 difflib，巨大改写用线性前后缀或紧凑已知区间，超预算返回明确截断/None。按需生成一个有界结果，UI/LLM 分别施加预算和路径标签，不能让 UI Diff 的失败或预算改变正常写入语义。不要全量 SequenceMatcher 无界计算，也不恢复 V2 metadata/ToolOutput。可使用简单 dataclass/函数，不新增 DiffEngine、BudgetManager、Renderer 框架。

### S5 — 管理操作与平台共性

保留 shutil/pathlib/os 成熟能力；copy、atomic_write 共享真正可复用的临时文件/分块/权限/清理逻辑，平台分类集中；不要求为每个操作编写自己的 OS 模拟。若使用 shutil.copytree/rmtree 等必须保持明确的协作取消、链接不跟随、目标冲突和部分失败诊断；不能为缩减行数牺牲已确认语义。无需实现跨进程锁、CAS、权限沙箱或目录事务。

## 5. 验收与交付

一次性完成 R1–R3 及 S1–S5 中可实际简化的部分，优先删重复算法/包装，非必要不扩大范围。S 项具体算法是审查建议，非新公共契约；如果选择保留现有算法，须以真实语义/性能证据说明理由，不按 LOC 指标硬删。记录模块代码量、移除的重复逻辑、保留复杂性的理由、性能与内存对照。保持七个工具、已有依赖、参数默认值、合法操作、回调/Core/Provider 行为不变；禁止提前实现 Rule Policy、Environment、Backend 或新增宿主专用库/CLI。

复跑已有 B1–B7 回归及新增测试，包/隔离/全量、lint/format/build/examples；跨平台实际验证优先 Windows，记录未执行项。测试重点是 observable contract，不为内部重构写过度 mock。更新实现报告，负责人确认前不标记验收，不修改正式需求/架构/历史审查。下一轮以成熟能力、可维护性、内存与正确性为准，不仅看测试数量。
