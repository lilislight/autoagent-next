# AutoAgent Agent — Phase 4.1 File Tools（重新实现需求）

> 状态：首次实现已撤回，按本稿重新实现，未验收。
> 新实现起点：`25685f971eb901b0cfb10dd22a902bf573504488`，即首次正式需求定稿、尚未编写 Phase 4.1 代码的提交。
> 本稿取代原 PHASE4.1 的实现要求；原正式需求可从该提交查看。旧实现及两轮审查保留在 [agent-rebuild-filetools-first-attempt](https://github.com/lilislight/autoagent-next/tree/agent-rebuild-filetools-first-attempt)，只用于了解失败案例，不作为代码起点，不要求逐条照搬旧审查的算法建议。
> V2 参考固定版本：[lilislight/AutoAgent@63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files)。

## 1. 目标与实现原则

功能成熟、架构简单、尽可能复用成熟库。V2 文件工具已具备绝大多数基础能力，原模块约千行；新版第一次实现及修复分别增长至 3515/4271 行，不符合可维护性目标。本次不是从零设计另一个文件工具系统：先阅读并直接借鉴/移植 V2 中适用的文件操作、匹配、编码、搜索及错误处理代码，删掉不需要的层，再补充新契约。不可简单复制 V2 的旧框架，也不可把前两轮失败实现搬回。

- 优先 Python 标准库（pathlib/os/shutil/tempfile/fnmatch/difflib/codecs 等）及 V2 已用的 regex、pathspec。可使用成熟跨平台 Python 库，但新增其他依赖必须有实际理由并经负责人确认。不依赖外部 CLI、Shell、Git、rg、fd 或特定 Host/OS 的第三方库。平台相关标准库 API 按能力处理；不模拟完整文件系统。
- FileTools 是普通 class，直接绑定现有 FunctionTool（优先 bound methods），少量私有 helper 即可。不新建 Environment、Backend、Service Protocol、ToolGroup、ToolOutput、ToolContext、EventBus、执行引擎、DiffEngine、通用预算/渲染框架、文件版本、Cursor、权限锚点或跨进程事务。
- 不把内部算法、目录结构、数据结构、每次循环检查频率当成需求。先实现最直接可读的正确方案；仅对已证明的必要性能问题增加少量优化。以 V2 约千行量级为参考，鼓励低千行级的实现，不设硬性行数上限；若明显超出须在报告中说明实际新增能力及不可避免的复杂性。禁止用压缩格式、删注释、牺牲功能或拒绝合法用法来追求行数。
- Rule Policy、OperationResolver、审批、沙箱、Session/Host、其他 Built-in Tools 均不在本期。禁止改 Core/Models/FunctionTool/ToolSet 公共契约。已有 Phase 3.3 验收状态不改变。

## 2. 公共接口

公开 `autoagent.agent.builtins.files` 和 `autoagent.agent.builtins` 的 FileTools、FileEdit、FileChange；可公开 FileChangeHandler。根 agent/__init__ 保持轻量。

```python
files = FileTools(workspace="/project", on_change=handle_file_change)
all_tools = ToolSet(files)
selected = ToolSet([files.read_file, files.edit_file, files.grep])
```

构造参数 workspace: str | Path（必需），keyword-only max_output_bytes=50*1024、ignore_directories=DEFAULT_IGNORE_DIRECTORIES、on_change=None；其他预算使用内部常量或必要的简单可选参数，不建配置框架。workspace 绑定已存在的规范化目录，公开只读 Path，不改变 cwd。七个稳定 FunctionTool 属性按表中顺序迭代；Schema 说明关键参数及错误恢复，FileEdit 禁止未知字段，不暴露内部预算或回调。所有磁盘 I/O handler 为 async，内部统一 asyncio.to_thread；不创建专用线程池，不改变 FunctionTool 的同步函数契约。

## 3. 工具清单

| Tool | 模型可见参数 | 语义 |
| --- | --- | --- |
| read_file | path, offset=1, limit=2000 | 带行号的文本或 TextContent + ImageContent |
| write_file | path, content | 创建/完整覆盖 UTF-8 文件 |
| edit_file | path, edits | 批量原文精确替换 |
| list_directory | path=".", limit=200 | 目录直接子项 |
| glob | pattern, path=".", limit=200 | 匹配文件、目录和链接路径 |
| grep | pattern, path=".", include=None, regex=True, ignore_case=False, context=0, limit=100 | 内容匹配及上下文 |
| manage_files | operation, path, destination=None, overwrite=False, recursive=False | stat/mkdir/copy/move/delete |

FileEdit(old_text: str, new_text: str, replace_all: bool=False)：old_text 非空，new_text 可为空，edits 非空，允许 no-op。管理操作共用参数，不使用 discriminated union。普通返回 str，图片复用现有 Content；普通异常由 FunctionTool 统一转工具错误。

## 4. 公共行为

- 路径支持本机正常绝对/相对路径、..、~，相对路径以 workspace 为基准，返回路径可直接再次使用。workspace 不是沙箱。拒绝空路径、NUL 和无法解析/依赖隐式外部 cwd 的歧义路径。
- 内容操作跟随显式有效文件链接并操作真实目标，悬空链接报错；显式目录链接可作为搜索根。递归搜索/管理不跟随发现的目录链接或 junction；管理末级链接操作链接本身，不误删真实目标。不能可靠保留的特殊链接或 reparse point 明确报错。拒绝 FIFO、设备等作为普通数据源，不承诺恶意 TOCTOU 防护、所有平台特性或安全隔离。
- 默认 LLM 文本输出 50 KiB，Read 2000 行、单行展示 2000 字符；完整 Edit 输入/输出与 Write 新内容默认 8 MiB，图片 8 MiB；Read/Grep 扫描默认 64 MiB、搜索 10000 检查项/10 s、regex 单次匹配不超过 5 s 且不超过剩余预算；UI Diff 独立默认 50 KiB。预算用于防止资源失控，非权限。截断、跳过、预算不足须明确标记，不能伪造完整路径、完整扫描或全量计数；预算过小无法格式化时清楚报错。大文件管理不受 Edit/Write 上限限制。
- 并发：复用 V2 路径锁思路或简单固定分片锁，Write/Edit 跨实例同目标互斥，Edit 在一次持锁区间内完成校验及提交。长时间自行实现的扫描/编辑循环应协作取消，等待锁和原子提交前检查取消；已提交的外部副作用不回滚。**允许直接使用标准库批量 I/O（copy2/copytree/rmtree 等），只要求在调用边界及可自然插入的逐项边界检查取消，不要求为中断单次标准库操作而重写复制/删除引擎。** 已开始的批量操作可能继续至完成，取消不等于没有副作用。此为明确的实现取舍，不保证 syscall/标准库操作硬中断。
- 无跨进程事务、硬链接别名锁、完整目录快照或故障重放承诺。用普通 Python API 和尽量少的私有 helper 实现。

## 5. 内容操作

**read_file**：UTF-8（含 BOM）、BOM 标记 UTF-16 LE/BE，严格解码，NUL/不可解码的二进制明确报错。带 1-based 行号、offset/limit、EOF 或续读提示，超长单行可截断（无 column，明确内容不完整）。支持超过 8 MiB 的普通文本按需读取，读取量有界；不要求自研逐字节流式状态机，可复用 V2 有界读取、标准 buffered I/O/增量解码，按文件大小选择简单快路径。扫描预算内无法到达 offset 时说明限制。PNG/JPEG/GIF/WebP 做基本类型/大小检查，返回 [TextContent(路径/MIME/大小), ImageContent(base64, mime_type)]；其他媒体/文档暂不支持。

**write_file**：默认创建或完整覆盖，自动建父目录，无 prior-read、overwrite/version 要求；UTF-8 保留传入换行、空内容合法。文件大小超限在写入前报错。使用真实目标同目录临时文件 + os.replace，保留可保留的权限、清理临时文件，失败不先破坏原文件。旧内容探测仅用于可选 no-op/Diff，读不了旧内容不能阻止 OS 允许的覆盖。已知相同可不写入，未知时如实报告覆盖。

**edit_file**：优先复用 V2 精确替换思路；所有 edit 基于同一原文，唯一匹配（含重叠歧义）或 replace_all 左到右非重叠，跨 edit 区间不得重叠；全部校验成功再写。支持 CRLF/CR/LF、BOM/编码及未修改区域保留；no-op 合法，全部无变化不写不通知。使用原生字符串匹配/替换、有界构建等简单方法；在可能产生巨大结果之前检查预算，避免对每次字符级匹配创建多套对象/片段列表；不要为避免内存问题新增任意匹配数上限。提交前检查原始内容未被外部修改（非 CAS），复用 Write 原子替换与锁。返回修改摘要，预算允许时附紧凑 diff；Diff 过大或计算不合适时明确省略，不能阻止合法 Edit。无需实现独立 Patch 引擎。

## 6. 发现与搜索

- List 返回直接子项（包括隐藏项）、类型、普通文件大小、链接标记。Glob 的 POSIX 模式相对搜索根，支持 *、?、字符类、** 零层或多层；* 不跨路径段，大小写一致，结果路径可回传。优先 fnmatchcase/成熟匹配能力，必要时保留很少量路径段逻辑，避免自写字符类/完整 Glob 解析器及无超时灾难性回溯。
- Grep 默认使用 V2 的 regex.compile/search(timeout=...)，regex=False 为字面；path 可为文件或目录，include 不含 / 时匹配文件名，含 / 时匹配相对路径。按行匹配，每行计一次，返回实际匹配内容及行号，context 合并避免重复；跳过二进制/不可读/无法完整匹配的超长行应有诊断，部分结果标明不完整。不要将展示截断的行前缀当作完整匹配。
- 优先移植 V2 目录遍历和 pathspec GitIgnoreSpec 的嵌套规则/继承/否定规则处理，删除 cursor、权限过滤、全量排序/指纹等旧功能；显式指定根优先进入，显式文件访问不受发现过滤限制。默认忽略目录：.git、.hg、.svn、.venv、venv、node_modules、__pycache__、.pytest_cache、.mypy_cache、.ruff_cache、dist、build、target；构造参数可覆盖，不忽略所有隐藏文件。默认目录过滤和 .gitignore 为不同机制。
- 遍历和输出有界，不能先无界加载完整树、结果或文件；不要求复现 Git index/全局 config。不得为了预算做复杂搜索索引、分页系统或多套匹配器。

## 7. 管理操作

| operation | 参数与行为 |
| --- | --- |
| stat | path；类型、大小、修改时间，链接信息 |
| mkdir | path；自动建父目录，已有目录幂等 |
| copy | path, destination, overwrite；支持普通文件/目录 |
| move | path, destination, overwrite；移动或重命名，支持跨文件系统 |
| delete | path, recursive；文件/链接直接删，非空目录需 recursive=True |

destination 为完整目标路径，copy/move 必需，默认不覆盖，overwrite=True 支持明确替换普通文件，不合并/替换已有目录。保护 workspace 根及祖先不被移动或删除，检测相同路径、目录复制到自身内部等明显错误。优先直接使用 pathlib、shutil.copy2/copytree/move/rmtree 等成熟实现，按需要预检查目标、保留链接并处理错误；不要为每项操作编写自己的复制/删除遍历引擎。特殊链接处理按 §4，Windows 目录 symlink 的类型需正确保留或明确拒绝。部分失败如实报告已知副作用，不做目录事务、逐文件审计或回滚。标准库批量操作的取消边界按 §4。

## 8. Provider 前置增量（与原设计一致）

- ResponsesAdapter：纯文本保持原字符串 output；图片或文本+图片按原顺序编码 function_call_output.output 内容数组（input_text/input_image，data:<mime_type>;base64,<data>，detail=auto）；音视频仍明确 ProviderProtocolError。
- ChatCompletionsAdapter：非文本工具结果保留文本，追加明确说明无法传输的内容类型的文本错误提示，保留 role=tool、tool_call_id、顺序，纯非文本也产生错误文本。不得因工具结果多模态本身中止 Agent Loop、伪造 user message、传 Base64 文本或修改原 DTO/is_error。
- 通用 Adapter 行为，FileTools 不感知 Provider；其他协议错误、原生覆盖、流式/非流式既有契约不变。直接补齐原实现，不新建适配层。离线验证两种请求。

## 9. FileChange 与 Diff

```python
class FileChange(Model):
    operation: Literal["create", "modify", "delete", "move", "copy"]
    path: str
    destination: str | None = None
    is_directory: bool = False
    diff: str | None = None
    diff_truncated: bool = False
    additions: int | None = None
    deletions: int | None = None

FileChangeHandler = Callable[[FileChange], None]
```

on_change 是可选同步回调，在文件操作实际成功及释放锁之后由 I/O 工作线程调用；可并行，普通回调异常记日志，不影响已成功的文件操作。创建/覆盖/实际编辑、mkdir/copy/move/delete 通知对应变更；已知无变化及未提交失败不发虚假通知。目录操作只通知目录级。path/destination 为实际操作绝对路径，不包含 Session/Invocation/Tool Call 等上层字段。

Diff 优先复用 V2 difflib.unified_diff，使用简单有界计算：小型普通文本生成标准 unified diff（含无尾换行标记），大文本、密集改写或复杂比较在合理预算内提供紧凑 diff，无法保证时直接提供摘要及明确省略/截断标志；不要求完整大文件 diff，不要求强行生成精确行数（未知为 None），不为此实现专用 diff 算法、两套引擎或全文重复计算。文本创建/删除可用空内容比较，二进制/目录/移动/复制可无文本 diff。LLM 与 UI 输出预算独立，尽量共享计算；没有回调时无额外 UI Diff。可选 Diff 失败不得改变文件操作成功与否；截断 diff 仅供展示，不冒充可应用 patch。

独立用法：`FileTools("/project", on_change=SimpleQueue().put)`（消费者持有队列）。Core 组合示例保留：上层以 ContextVar 为每次 Tool Call 收集 FileChange，to_thread 传播 context，Operator 返回 result 与 file_changes，OutputBinding 只将 result 放入 Conversation，UserEvents.call_output mapper 产生 UserEventSpec(type="file.changed", data={"tool_call_id": ..., "changes": ...})。Core 信封仅 invocation_id/sequence/timestamp/type/data；业务按需提供其他字段。基于已合入的 Core External Interface Simplification（main eca12dd），通过 Invocation(..., user_event_handler=handle_user_event) 绑定同步 Callable（例如 events.append）；未绑定 Handler 时不执行 User Mapper。不得使用已删除的 EventSink、event_sink、user_event_enabled 或 event.kind/payload，也不需要 Core Codec 或 JSON 转换层。实现独立与真实 Core 示例/测试即可，不新增通用 ToolContext/EventBus/Agent Loop。取消后 Operator 可能无 call_output；已成功提交的文件变化尽可能通知，可靠审计由独立外部消费者负责，不保证全局顺序、持久化或 exactly-once。

## 10. V2 直接复用路线

以下固定链接均指向 V2 原始实现，必须实际阅读再开始编码。

| 源码 | 优先复用 | 不移植 |
| --- | --- | --- |
| [group.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/group.py)、[tools.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/tools.py)、[models.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/models.py) | 参数描述、workspace、FileEdit、管理操作共性 | ToolGroup、_FileTool、FileService、policy config/union |
| [service.py:43–96](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L43-L96) | glob_match、resource_locks 的简洁思路 | 服务协议 |
| [service.py:112–128](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L112-L128) | 路径解析 | 权限 plan、资源锚点 |
| [service.py:233–405](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L233-L405) | _bytes/_decode/_read、_change 原子写与 diff、_write/_edit 匹配校验 | version、column、ToolOutput、read-only 权限逻辑 |
| [service.py:459–744](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L459-L744) | _ignore_spec/_entries/_list/_search 的遍历、pathspec、regex、预算 | cursor、权限过滤、指纹、旧模式及输出 |
| [service.py:745–790](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L745-L790) | _manage 的共性操作 | 版本和权限分派 |

参考不是强制逐行复制。把 V2 成熟函数移植为普通 private functions/methods，优先删除旧复杂性；必要行为变化按本稿补齐。旧实现审查报告用于避免已知 OOM、Glob 回溯、Diff 可选性和链接问题，不再要求采用其中的专用算法。

## 11. 验收

先 Provider，再 FileTools，一次性完成，不拆成需要重新确认的阶段。测试以可观察行为为主，不为私有实现结构写大量 mock。

- 公开接口、Schema、七工具独立使用；原有模型/工具/Provider 无回归。
- Read 文本/图片、BOM/UTF-16、offset/limit、超长单行、大于 8 MiB 的文本、扫描与输出边界；Write 覆盖、原子提交、链接、不可读旧文件；Edit 原文批量、歧义/重叠、no-op、编码换行、预算、外部修改。
- List/Glob/Grep 通配语义、隐藏文件/嵌套 Gitignore、显式搜索根、regex 超时、匹配上下文、跳过诊断、未完整扫描、目录链接不递归；Manage 完整目标、覆盖、目录操作、递归删除、根保护及部分失败。
- 并发同目标、等待锁取消、提交前取消、批量操作取消边界；回调实际变更/无变化/失败、锁外调用、异常隔离、有界 Diff/无尾换行和无需 diff 时正常操作；ContextVar 并行独立及真实 Core type/data 集成。验证 PNG 经两 Adapter 的编码。
- 重点验证旧实现失败案例：理论巨大扩张不分配结果，合法高密度等长/缩短替换不产生巨量对象；病理 glob/include 不长时间卡住；可选 Diff 不阻止写入；正常大小文本及大文件扫描的内存/性能。只需代表性、可重复的基准与证据，不做独立 benchmark 框架。
- 不引入 CLI/平台专用依赖；Linux、Windows、macOS 为目标平台，至少提供可执行跨平台测试，优先验证实际 Windows junction/目录 symlink；未运行平台/真实 API 必须诚实披露，不以模拟宣称实机通过。
- 依 AGENTS.md 执行 uv sync --all-packages、包内及隔离包 pytest、全量 pytest、ruff check/format、uv build --package autoagent-agent、示例。既有 Agent/Provider 集成测试已按 Core type/data 和 user_event_handler 迁移；新示例及测试沿用当前接口，不改 Core 公共契约。
- 中文实现报告记录：V2 实际复用位置、删掉的复杂度、源码规模与偏离千行量级的理由、依赖、验证结果、实际限制。验收依据功能正确性、成熟度和可维护性，不以 LOC 或测试数量作为唯一指标。Coding Agent 不自行修改正式设计/需求或宣布验收。
