# AutoAgent Agent — Phase 4.1 File Tools 正式实现需求

> 状态：负责人确认设计，待实施与审查；尚未验收。
> 分支：agent-rebuild；定稿基线 `731042f3184295d312c137e02dfe767ab3d1a35d`（已合入 Core User Event 简化）。
> 本文取代 [评审草案](PHASE4.1-FILE-TOOLS-DRAFT.md) 的实现要求；草案保留历史。V2 固定参考：lilislight/AutoAgent refactor `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f`。
> 依据：负责人确认的评审修订及后续讨论。最终保留七个工具，允许 Python 第三方库，不依赖 CLI；no-op 合法，增加 FileChange 回调及 Provider 多模态结果处理。Rule Policy 后续单独设计。

## 1. 目标与边界

提供生产级可用、接口简单的本地文件工具，复用已有 FunctionTool、ToolSet、LLMContent；不独立建设 Environment、FileService、Backend Protocol、ToolGroup、专用 Tool 子类、ToolOutput、ToolContext、事件总线、版本/Cursor、沙箱、宿主与 Session。允许第三方 Python 库 regex、pathspec，声明在本包 pyproject.toml 并通过 uv 更新 lockfile；不调用 shell、grep、rg、fd、git 等 CLI，不为将来可能切换 CLI 提前抽象。文件工具可独立使用，不依赖 Provider、Core Invocation 或 Policy。未来实现需保持工具外部语义，不能以实现方便缩减合法能力。

## 2. 公共接口与资源配置

公开 `autoagent.agent.builtins.files` 及 `autoagent.agent.builtins` 的 FileTools、FileEdit、FileChange；可公开 FileChangeHandler 类型别名。根 agent/__init__ 保持轻量。内部按业务组织 tools、_search、_edit 等私有实现，不强制文件拆分。

```python
from autoagent.agent.builtins import FileTools
from autoagent.agent.tools import ToolSet

files = FileTools(workspace="/projects/demo", on_change=handle_file_change)
all_tools = ToolSet(files)
selected = ToolSet([files.read_file, files.edit_file, files.grep])
```

- 构造参数：workspace: str | Path（必需），max_output_bytes: int = 50 * 1024，ignore_directories: Iterable[str] = DEFAULT_IGNORE_DIRECTORIES，on_change: Callable[[FileChange], None] | None = None（keyword-only）。其他预算作为少量内部默认值，可按需增加清楚的构造期资源参数，不建配置框架，不暴露给 LLM。限制不应无故影响不相关操作。
- workspace 通过 expanduser().resolve(strict=True) 绑定已有目录，公开稳定只读 Path 属性，不调用 os.chdir。相对路径始终相对于 workspace。忽略目录配置复制为独立不可变值。
- 七个公开属性均为稳定的 FunctionTool 实例，实例间独立，迭代按下表顺序返回七个 Tool；无需新增 ToolSet API。同名冲突遵循已有契约。
- 所有涉及磁盘 I/O 的 handler 为 async，内部通过 asyncio.to_thread 调用同步 Python I/O，不修改 FunctionTool、不增加专用线程池。关键参数使用 Annotated/Field(description=...) 生成 Schema；工具 docstring 清楚说明用途、路径、索引、匹配、截断、错误恢复；嵌套 FileEdit 禁止未知字段。不得将 self、workspace、内部预算、回调暴露给模型。
- operation_resolver=None，默认不绑定任何 Policy；权限不在本阶段。workspace 是路径基准，不是安全沙箱。

## 3. 工具清单与签名

以下是模型可见签名；不要求对外暴露同名普通 Python 方法。返回文本或现有多模态内容。

| Tool | 参数 | 返回 |
| --- | --- | --- |
| read_file | path, offset=1, limit=2000 | 带行号文本或 TextContent + ImageContent |
| write_file | path, content | 创建/覆盖确认 |
| edit_file | path, edits | 修改摘要与紧凑有界 diff |
| list_directory | path=".", limit=200 | 直接子项 |
| glob | pattern, path=".", limit=200 | 匹配文件、目录或链接路径 |
| grep | pattern, path=".", include=None, regex=True, ignore_case=False, context=0, limit=100 | 匹配行和上下文 |
| manage_files | operation, path, destination=None, overwrite=False, recursive=False | stat/mkdir/copy/move/delete |

不为低频管理操作暴露五个独立工具，也不使用 discriminated union。核心能力不得被 CLI 缺失阻塞。

## 4. 共同契约

### 4.1 路径和类型

- 支持本机语义的相对/绝对路径、..、~；空路径、NUL、无法解析路径明确报错。输出路径在 workspace 内优先相对，否则绝对，明确可直接再次传给工具的基准。不得依赖字符串前缀判断路径归属。
- 共享私有路径解析，区分末级目录项与解析后的真实目标。Read/Write/Edit 显式有效普通文件链接跟随真实目标，悬空链接报错；显式目录链接可作为 List/Glob/Grep 根，显式文件链接可作为 Grep 单文件目标。递归发现不得跟随文件/目录链接、junction/reparse point；List 可显示链接，Glob 可匹配链接本身，Grep 不读取递归发现的链接。
- Manage 的 stat/move/delete/copy 对末级链接本身操作（复制目录保留内部链接，不能可靠保留的类型报错）；不能因统一 resolve 而删除链接指向的目标。拒绝特殊文件（FIFO、socket、设备等）作为文本或普通文件数据源；打开后按平台检查实际类型，避免明显阻塞风险。不承诺抗恶意路径竞争、硬链接别名或跨进程安全隔离。
- 不提前建设授权锚点、目录 fd 链、根目录指纹或资源绑定框架。

### 4.2 输出与错误

- 普通成功结果为 str/TextContent；图片为 list[LLMContent]。普通异常交给 FunctionTool 转成 is_error=True，保留 call_id/name 与可纠正错误信息。取消等 BaseException 正常传播。搜索部分成功应明确标注不完整与原因；未完整扫描不能报告全范围无匹配。不得新增通用结果 metadata 或利用 native 保存业务 Diff。
- 输出包含范围/路径、匹配行号、数量及截断信息；数量是实际返回/扫描结果，不假称全量计数。UTF-8 输出按完整字符截断，预留摘要空间。

### 4.3 资源预算（默认值）

| 范围 | 默认值 |
| --- | --- |
| LLM 文本输出（含行号、摘要、诊断） | 50 KiB，可由 max_output_bytes 调整 |
| Read 返回行数 | 2000 |
| Read 单行展示 | 2000 Unicode 字符 |
| Read 偏移扫描预算 | 64 MiB、10 s 协作式 |
| 完整 Edit 输入及输出、Write 新内容 | 8 MiB |
| 图片原始数据 | 8 MiB（独立于文本，考虑 Base64 膨胀） |
| Grep 累计扫描 | 64 MiB |
| List/Glob/Grep 遍历检查项 | 10000，含被过滤和未匹配项 |
| List/Glob/Grep 时间预算 | 10 s 协作式 |
| Regex 单次匹配 | 不超过 5 s 且不超过剩余搜索预算（参考 V2） |
| UI Diff | 独立有界预算，默认建议 50 KiB，不能强制与 LLM 文本输出共用 |

资源限制是资源保护而非权限。普通大文件流式 Read、copy/move/stat/delete 不受完整 Edit/Write 的 8 MiB 上限限制。所有扫描在遍历/读取中执行限制，禁止为截断先无界加载完整文件/树/结果。预算过小须给出明确错误或有意义的有限结果。协作时间预算不是 OS syscall 硬超时。实现报告记录具体内部预算、内存和性能证据；不凭空声称达到 CLI 性能。

### 4.4 并发与取消

- 所有磁盘 I/O 走 asyncio.to_thread；每次调用独立 threading.Event。外层 try/finally 设置取消信号，线程在获取锁、遍历、读取、构建、临时写入及提交前检查；扫描应尽快停止。锁等待采用有界轮询或等价可取消等待，取消后不能继续取得锁并提交。不能中断已阻塞的 syscall，已完成副作用不回滚，提交竞态可能令调用方不知道最终结果。
- Write/Edit 以规范化真实目标路径作为进程内共享固定分片锁键（例如 64 个），跨 FileTools 实例有效；Windows 适当规范大小写。Edit 持锁完成读取、匹配、构建、原始字节复核、替换；同目标 Write 互斥。管理操作对同一显式路径尽可能协调，涉及多锁时去重并按固定顺序获取，不保证任意祖先目录或跨进程事务。外部修改的检查不是 CAS；不承诺消除检查与替换之间的竞争。
- 回调在释放文件锁后运行，见 §9。

## 5. 内容工具

### 5.1 read_file

```python
async def read_file(path: str, offset: int = 1,
                    limit: int = 2000) -> str | list[LLMContent]: ...
```

- offset/limit 为正整数，1-based 行号；不提供 column。文本支持严格 UTF-8（含 BOM）、BOM 标记的 UTF-16 LE/BE；解码后 NUL 视为二进制，不静默替换非法字符。无 BOM 其他编码暂不自动探测。按块增量解码、读取、跳过前置行，不全量加载、不使用无界 readline 或仅为统计总行数遍历全文。保留空行和实际行号，展示统一 LF。
- 单行超过 2000 字符时仅展示前缀并附 `[line truncated, N chars total]`（若预算内无法得知 N，明确长度未知）；按块跳过该行剩余字符至换行。此版不支持超长单行的水平续读，不能称内容完整。达到输出预算/行数时给出下次 offset（若当前行尚未展示，不能静默跳过）；如单行因字节预算需截断，也须显式标明。到 EOF/空文件/offset 越界分别说明。扫描预算不足以到达 offset 时明确报错或报告已扫描位置与限制，不给不可达位置的误导续读提示。
- 图片 PNG/JPEG/GIF/WebP，校验 MIME/最小格式签名，限制实际读取字节（含增长情况），使用现有 ImageContent(data=base64_string, mime_type=...)；成功固定返回 [TextContent(text="File: <path> (image/<type>, <N> bytes)"), ImageContent(...)]，不返回裸 ImageContent。图片 offset/limit 不用于分页，明确不适用。PDF/Office、音视频、其他二进制、非普通文件暂不支持。Provider 契约见 §8。

### 5.2 write_file

```python
async def write_file(path: str, content: str) -> str: ...
```

- 文件不存在则创建，存在则完整覆盖，自动创建父目录；无需先读、无 overwrite/append/version 参数。以 UTF-8 写入，保留传入字符串换行与末尾换行；可覆盖其他编码或普通二进制旧文件，空字符串合法。新内容大小超限在任何副作用前报错。旧文件大于编辑限制仍可覆盖；不得为 Diff 强制读取大旧文件或拒绝合法写入。
- 在解析后的真实 target.parent 创建临时文件，对 target 执行 os.replace（而非链接路径），尽量保留已有权限位；清理临时文件，不能先截断旧文件。原子发布仅限目标文件，父目录创建可能在失败时保留；不承诺 inode/硬链接/ACL/掉电事务。成功返回路径、created/updated、写入字节数。若已知内容完全相同可报告无实际变化；未比较旧内容时不得声称确认相等。

### 5.3 edit_file

```python
class FileEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    old_text: str = Field(min_length=1, description="Exact original text without read line labels.")
    new_text: str = Field(description="Replacement text; empty deletes the match.")
    replace_all: bool = Field(default=False, description="Replace all non-overlapping occurrences.")

async def edit_file(path: str, edits: list[FileEdit]) -> str: ...
```

- 可继承本包严格 Model 或显式 extra=forbid；edits 非空。new_text 为空合法，old_text==new_text 合法，仍执行匹配及区间验证。全部结果无变化则不写入、不发变更通知，明确返回 no changes；混合 no-op 与有效修改正常应用。
- 所有 edit 基于同一原始文本匹配，默认必须唯一，包括重叠出现的歧义（aaa 中 aa 两个起点）；replace_all 按左到右非重叠匹配。不同 edit 的选中区间不可重叠，相邻合法；不顺序匹配新文本、不模糊匹配。先完整验证并检查结果大小，按排序区间一次性构建；任一失败不修改原文件。
- Read 展示的 LF 应可匹配 CRLF/CR 文件：匹配时规范化换行并映射回原始区间，未修改区段保持原始内容，替换区段 LF 采用该区段首个换行风格，否则文件首个风格或 LF。保留 BOM、UTF-16 字节序、编码、混合换行的未修改部分、末尾换行状态，不全文件重写换行。与 Write 共享真实目标同目录原子发布；替换前复核原始字节，发现外部修改报错。
- 成功返回 edit 数、实际替换/变更摘要和紧凑有界 unified diff（无变化无需 diff）。优先利用已知编辑区间生成；不强制全文件高复杂度比较。Diff 计算及输出均有预算；超限保留摘要并标注截断。失败提示 edit 序号、未匹配/歧义/重叠及如何纠正。

## 6. 目录与搜索

### 6.1 list_directory

path=".", limit=200；只返回直接子项，含隐藏项、默认忽略目录本身、类型、普通文件大小、链接标记；空目录明确说明。os.scandir 惰性读取，按预算返回，部分结果标注原因。不添加递归/过滤/Cursor 参数。

### 6.2 glob

pattern, path=".", limit=200；path 为目录。pattern 是相对于搜索根的 POSIX 风格路径 Glob，支持 *、?、字符类及完整路径段 **（零层或多层）。* 不跨分隔符，*.py 仅根直接子项、**/*.py 包括根及深层；大小写敏感且跨平台一致。绝对 pattern、.. 段不合法，外部搜索通过 path 指定。可匹配文件、目录、链接本身，不跟随发现的链接。按 pattern 尽量剪枝，结果路径可直接传给文件工具；不先建立全量列表。

### 6.3 grep

```python
async def grep(pattern: str, path: str = ".", include: str | None = None,
               regex: bool = True, ignore_case: bool = False,
               context: int = 0, limit: int = 100) -> str: ...
```

- 默认正则（第三方 regex 库），regex=False 为字面搜索；pattern 非空，按逻辑行匹配，不做跨行正则。Schema 明确默认语义与 literal 使用方式。正则编译错误明确反馈；使用 V2 的 regex.compile/search(timeout=...)，单次超时不得超过剩余预算。不能仅依赖标准库 re 和循环超时。字面模式可用普通字符串及 Unicode 大小写匹配；正则 ignore_case 语义清楚且测试。
- path 可为单文件或目录，目录递归。include 无分隔符匹配任意深度文件名（如 *.py），含 / 相对根匹配 Glob。每个匹配行只计一次；返回实际行内容、路径和 1-based 行号。context 默认 0 非负（建议上限 20），邻接上下文合并不重复，context 行不计入匹配 limit，但计入字节预算。超长行展示截断或受匹配预算跳过时明确说明搜索不完整；不能用展示截断的前缀冒充完整搜索。
- 使用流式有界解码，与 Read 编码语义一致。跳过二进制、解码失败、不可读、过长或特殊文件时输出有界诊断/数量并明确扫描范围；显式单文件错误直接报告。匹配超时/预算耗尽应明确停止原因，保留已经获得的部分结果（如有）。不提供 mode/count/Cursor；截断时建议缩小 path、include 或调整 limit。

### 6.4 遍历和 Gitignore

- List/Glob/Grep 共享必要的私有遍历及路径匹配逻辑，无 SearchBackend。默认不递归进入目录：
```python
DEFAULT_IGNORE_DIRECTORIES = (
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", "target",
)
```
- ignore_directories 允许覆盖，空集合关闭这组默认目录过滤；不默认排除全部隐藏文件。显式指定被忽略目录作为搜索根仍可进入，其内部按正常规则过滤；List 直接子项不因递归规则隐藏。
- 使用 pathspec 的 GitIgnoreSpec，参考 V2 _ignore_spec/_entries 支持嵌套 .gitignore、规则继承、相对于规则文件目录匹配、否定规则与 Git 的被忽略父目录语义；在 workspace 内的子根考虑从 workspace 到搜索根的继承规则，显式搜索根优先允许进入；不要求模拟全局 git config、Git index 或调用 git。默认目录剪枝与 .gitignore 规则的关系明确且测试，空 ignore_directories 不等同于关闭 Gitignore。显式单文件访问不被发现过滤限制。规则读取同样受预算，失败不能无声宣称完整搜索。
- 不跟随递归发现的链接/junction；所有检查项计入预算，遍历惰性，结果尽量稳定但不承诺并发文件系统一致快照或全局排序的部分结果。未完整扫描必须明确原因。

## 7. 文件管理（单一工具）

```python
async def manage_files(
    operation: Literal["stat", "mkdir", "copy", "move", "delete"],
    path: str,
    destination: str | None = None,
    overwrite: bool = False,
    recursive: bool = False,
) -> str: ...
```

| operation | 使用参数 | 语义 |
| --- | --- | --- |
| stat | path | lstat 类型、大小、修改时间，链接及目标信息可用时提供 |
| mkdir | path | 自动建父目录；已有目录成功无变化，文件冲突报错 |
| copy | path, destination, overwrite | 复制普通文件或目录，目标为完整路径 |
| move | path, destination, overwrite | 移动/重命名文件或目录，目标为完整路径 |
| delete | path, recursive | 文件/链接直接删除；非空目录需显式 recursive=True |

destination 在 copy/move 必需，其他 operation 无需；不支持无意义的非默认参数组合时应明确错误而非静默误用。底层使用 pathlib/os/shutil，避免将 shutil.move 的“移动进已有目录”当作完整目标语义。默认不覆盖；overwrite=True 允许明确替换普通文件，目录目标已存在时明确拒绝合并/替换（无需实现目录覆盖矩阵）。支持复制/移动非空目录至不存在目标、跨文件系统移动按 shutil 能力，不要求目录事务或回滚。检测同一文件/路径、目标在源目录内部等危险冲突；保护 workspace 根及其祖先不被 move/delete；链接操作针对目录项本身，不误伤真实目标。大文件复制不得整体加载，删除不要求读取全部内容。管理操作父目录、覆盖、异常和取消的实际行为需清楚说明；部分成功后失败报告失败及已知副作用，不假称无变化；不承诺完整子文件变更清单或跨进程 no-clobber 保证。非空目录删除必须显式 recursive=True。

## 8. Provider 前置增量（通用 Tool Result 契约）

不新增 Provider-aware FileTools，不修改 LLMToolResult/Content Models/FunctionTool，不引入额外模式或厂商兼容抽象。以当前标准 Adapter 为基础，先完成这一小增量并回归，再实施文件工具。

- ResponsesAdapter：全部为 TextContent 时保持既有纯字符串 output（包括原有空结果行为）；含 ImageContent 时按原顺序将 TextContent/ImageContent 编码为 function_call_output.output 内容数组（input_text、input_image，data:<mime_type>;base64,<data>，detail=auto）；保持 call_id，不改历史 DTO，不自动注入消息。音频/视频目前仍不支持，明确 ProviderProtocolError。
- ChatCompletionsAdapter：标准 role=tool 不支持非文本。对于任意 LLMToolResult 中的 Image/Audio/Video（以及未来不能编码的非文本内容），保留原文本顺序，追加明确说明哪些类型不能传输给模型的文本错误；无文本时也必须生成错误文本。仍是同一条 role=tool、原 tool_call_id，不抛出仅因结果非文本导致的 ProviderProtocolError，不丢弃提示、不伪造 user message、不把 Base64 当普通文本发送，不修改 LLMToolResult 或 is_error（工具执行成功与协议无法传输不同）。其他不支持的输入 Message/Reasoning 等保持原错误契约。原生 provider_options 覆盖、流式/非流式、消息分组等已有行为不变。
- 示例 Responses：
```json
{"type":"function_call_output","call_id":"call_001","output":[{"type":"input_text","text":"File: screenshot.png"},{"type":"input_image","image_url":"data:image/png;base64,...","detail":"auto"}]}
```
- 示例 Chat：
```json
{"role":"tool","tool_call_id":"call_001","content":"File: screenshot.png\n[Error: Image tool results are not supported by the Chat Completions protocol. The image could not be delivered to the model.]"}
```
以上能力适用于所有工具，不只 FileTools。Phase 2.2/2.3 历史需求与验收保留，现行契约由 DESIGN 与本增量明确。

## 9. FileChange 与 Diff（独立于 LLM 结果）

### 9.1 公开契约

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

Model 使用本包现有类型；path 为规范化绝对路径（内容操作真实目标，链接管理为实际被操作目录项），destination 为 copy/move 的完整绝对目标，未知行数为 None。无 invocation/session/tool_call ID、无通用 metadata、无 Core 依赖。独立于模型输出；消费者负责存储、聚合、UI 和关联。没有 on_change 时无需生成额外 UI Diff。Edit 的紧凑 LLM Diff 仍独立按 §5.3 提供。

### 9.2 生成、提交及通知

- Write 创建/覆盖、Edit 实际修改、mkdir 新建、copy/move/delete 成功产生相应 FileChange；read/list/glob/grep/stat、已存在 mkdir、Edit 无实际变化不通知。已知无变化的覆盖不产生虚假 modify；Write 未比较旧内容的覆盖可报告实际发布行为，不要求读取大文件确认相等。目录级操作只产生目录级通知，不遍历子文件生成事件；部分失败不发虚假整操作成功通知。
- 文本 create: 空→新内容，modify: before→after，delete: 原内容→空；copy/move 记录源目标；二进制/目录可无 Diff。Unified Diff 使用普通标准格式，保留新增/删除行数（不能确认则 None）；预算内生成，可基于已知修改区间，限制计算时间/内存而非只在最后截断。截断标记 diff_truncated=True，截断的 patch 仅供展示，不能作为可应用的完整 patch。超过预算、编码不支持或无法获取旧内容时可无 Diff，仍报告实际变更；不能因 UI Diff 失败阻止合法文件操作。
- 在文件操作期间有界获取 before/after 或变更区间，尽可能于提交前准备 Diff，只有实际提交成功后才调用回调，且在释放文件锁之后执行。取消发生在提交前不得通知，提交后不回滚并仍尽可能通知实际副作用。回调在执行 I/O 的工作线程中同步调用，多个调用可并发；回调抛普通 Exception 时记录日志，不将成功的文件操作变为失败。回调不提供持久化、全局顺序、重放、事务一致性。消费者自行保证线程安全；不可假设回调发生顺序等同于跨调用提交顺序。
- FileTools 无订阅管理器或 EventBus。典型实现如下（省略实际路径、锁、编码和写入处理）：

```python
def _notify_change(self, change: FileChange) -> None:
    if self._on_change is None:
        return
    try:
        self._on_change(change)
    except Exception:
        logger.exception("File change callback failed")

# Inside synchronous edit handler:
# acquire lock; read, validate, prepare after/diff; atomic write; release lock
# after successful commit only:
if change is not None:
    self._notify_change(change)
# return ordinary LLM-facing text
```

直接使用线程安全队列：
```python
from queue import SimpleQueue
changes = SimpleQueue()
files = FileTools("/project", on_change=changes.put)
```

如需向 asyncio loop 通知，消费者可用 loop.call_soon_threadsafe；回调为同步函数，不隐式 await coroutine。

### 9.3 Core User Events 组合示例（不新增 SDK 公共编排契约）

Core 当前 UserEventSpec(type, data)，UserEvent 信封仅 invocation_id/sequence/timestamp/type/data。UserEventContext 仍提供 mapper 的执行位置及 value。不能使用旧 kind/payload 或假设 UserEvent 自动携带 node_id。FileTools 本身不知道 Core，只有上层 Operator 需要关联 Tool Call。使用普通 ContextVar 每次调用独立收集，asyncio.to_thread 会传播 context；不得用共享实例列表或全局当前 call_id。示例：

```python
from contextvars import ContextVar
from autoagent.core.user_events import UserEventContext, UserEventSpec, UserEvents

current_changes: ContextVar[list[FileChange] | None] = ContextVar(
    "current_changes", default=None
)

def collect_change(change: FileChange) -> None:
    collected = current_changes.get()
    if collected is not None:
        collected.append(change)

files = FileTools("/project", on_change=collect_change)
tools = ToolSet(files)

async def execute_tool(call: LLMToolCall):
    collected: list[FileChange] = []
    token = current_changes.set(collected)
    try:
        tool = tools.get(call.name)
        if tool is None:
            raise ValueError(f"Unknown tool: {call.name}")
        result = await tool.ainvoke(call)
        return {
            "result": result,
            "file_changes": [c.model_dump(mode="json") for c in collected],
        }
    finally:
        current_changes.reset(token)

def map_file_changes(ctx: UserEventContext):
    output = ctx.value
    if not output["file_changes"]:
        return None
    return UserEventSpec(
        type="file.changed",
        data={
            "tool_call_id": output["result"].call_id,
            "changes": output["file_changes"],
        },
    )

user_events = UserEvents(call_output=map_file_changes)
```

由真实 Workflow Node 的 call_output mapper 产生 UserEvent，OutputBinding 只将 result 放入 Conversation；file_changes 不进入 LLM Context。业务确需 node_id/scope 等时 mapper 可自行从 ctx 取出写入 data，不要求 FileTools 提供。示例与测试按当前 Core 实际 Node/Operator/Codec API 组合，不引入新 Core 契约或正式 Agent Loop。
- 不同并行 Tool Call 拥有独立收集器；正常返回前回调结束。线程可能在取消后仍执行已开始的提交/通知；取消的 Operator 未正常返回时 call_output 不一定产生事件。需要可靠记录实际外部副作用的应用应直接连接独立消费者，而非只依赖 call_output。回调及 Core Event 均非文件系统事务，不承诺全局顺序、exactly-once、回滚或故障重放。
- Phase 4.1 实现 FileChange、回调和有界 Diff，提供独立回调与真实 Core 组合示例/测试；不将 ContextVar 封装为公共 ToolContext，不实现 Diff UI、Session 聚合、Workspace Snapshot、Undo/Redo。

## 10. V2 源码复用指引（必须实际对照）

| V2 位置（autoagent/agent/files） | 保留或修正 |
| --- | --- |
| group.py / FileTools | workspace 初始化及独立选择工具；去 ToolGroup、FileService |
| tools.py / file_tools、_FileTool | 参数说明、恢复提示；七个普通 FunctionTool，无动态 schema、隐式 Context |
| models.py / FileEdit、FileManagement | 精确匹配和管理操作共性；不移植 discriminated union、版本参数或 policy config |
| service.py / _resolve、_target | 相对及绝对路径；不移植权限锚点；末级链接按操作区分 |
| _bytes、_decode、_read（约 233–319） | 类型、BOM、NUL、图片、行号；改为有界流式、2000 行、单行截断，去 version/column |
| _change、_write（约 320–378） | 临时文件、权限位、冲突检查、清理、diff；真实目标原子发布；Write 默认覆盖，不要求读取旧大文件；UI Diff 改回调 |
| _edit（约 379–405） | 原文匹配、replace_all、区间校验、一次提交；修复重叠歧义、CRLF、no-op、单次构建 |
| resource_locks（约 67–96） | 跨实例同目标互斥；简化为固定分片锁，取消感知 |
| _ignore_spec、_entries、_list、_search（约 459–744） | pathspec Gitignore 继承与否定、regex 超时、惰性遍历、有界诊断；去 cursor、指纹、权限过滤、mode；返回实际匹配行 |
| _manage（约 745–790） | 保留合并工具思路；简化共性参数，支持普通文件和目录，明确目标冲突及递归删除 |
| execute（约 791–823） | 清晰 I/O 错误；复用 FunctionTool 转换，不恢复独立 service dispatcher |
| operations.py | 仅留作未来 Rule Policy 参考，本期不实现 |
| V2 ToolOutput/tool_metadata | 只借鉴模型内容与 UI 数据分离；不恢复旧结构，FileChange 独立回调 |

源码链接（固定版本）：
- [group.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/group.py)
- [tools.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/tools.py)
- [models.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/models.py)
- [service.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py)
- [operations.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/operations.py)

其他框架参考（上轮源码核查时的 main；外部项目会变化，不将其作为验收契约）：
- [Pi Read](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/read.ts)：轻量参数、行范围、图片、输出截断、流式读取。
- [Pi Edit](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/edit.ts)：原始文本的批量非重叠编辑及串行化；不照搬工具扩展层。
- [Pi Find](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/find.ts)、[Pi Grep](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/grep.ts)：文件发现、匹配行输出及上下文；其 CLI 实现不进入本阶段。
- [Deep Agents FilesystemBackend](https://github.com/langchain-ai/deepagents/blob/main/libs/deepagents/deepagents/backends/filesystem.py)：根目录绑定、原生文件操作、Python 搜索 fallback；不引入 Backend/Middleware。此处只参考功能实现，不复制接口体系。

## 11. 实施与验收

顺序：① Provider 前置增量与 fixture 回归；② FileTools/路径/Schema、Read/Write/Edit；③ List/Glob/Grep（regex/pathspec）；④ manage_files 与回调/Diff；⑤ 独立示例、真实 Core Workflow 与 Provider 集成、统一验收。可逐步提交，不拆成额外架构阶段，不提前实现 Rule Policy。

| 范围 | 必测行为 |
| --- | --- |
| 公开接口 | 7 个稳定 FunctionTool、迭代/选择/同名冲突、构造参数不泄漏、关键参数 schema description、FileEdit 未知字段拒绝；无需 policy/provider/core 运行 |
| 路径 | 相对/绝对/../~、独立 workspace、全局 cwd 无影响、非法初始化、路径可复用、显式链接/悬空链接、junction 不递归 |
| Read | 默认 2000、offset/limit/EOF/空行、UTF-8 多字节/BOM、UTF-16 LE/BE、CRLF、错误编码/NUL/特殊文件、超过 8 MiB 的流式读取、超长行截断不误报完整、扫描与输出预算、图片 MIME/签名/大小/base64 与固定两部分 |
| Write | 创建父目录、覆盖/空文件/旧大文件、真实目标链接仍保留、权限位、UTF-8/换行、大小超限无副作用、临时文件清理、失败不损坏旧文件 |
| Edit | 原始内容批量、唯一与重叠出现、replace_all、跨 edit 重叠、后项失败全不提交、no-op/混合 no-op、删除、BOM/CRLF/混合换行、末尾换行、真实目标链接、冲突检测、紧凑有界 diff |
| List/Glob | 直接子项/隐藏/链接/空目录、*.py vs **/*.py、零层 **、* 不跨层、匹配路径可回传、默认忽略目录/空配置/显式根、嵌套 Gitignore/否定/继承、循环链接、预算及部分结果 |
| Grep | 正则默认/字面特殊字符、非法正则、灾难性回溯超时、ignore_case、include 两种模式、单文件/目录、匹配行/上下文合并、每行一次、Gitignore、跳过/失败诊断、超长行不误报完整、扫描/输出/时间预算 |
| Manage | 五个 operation 共用 schema、必需 destination、mkdir 幂等、复制大文件/二进制/目录、完整目标语义、覆盖与冲突、移动/重命名、删除递归开关、workspace 根及祖先保护、末级链接不误删目标、部分失败真实报告 |
| 线程与取消 | 磁盘工作不阻塞 loop；glob/grep/read 取消传播 CancelledError 并协作退出；等待锁取消不再提交；提交前取消清理；提交后不回滚；不同实例同目标并发 Edit/Write 无进程内丢更新 |
| FileChange | 未绑定无额外 UI diff；create/modify/delete/copy/move、目录级、无变化/失败不误报、删除/创建文本 diff、二进制/大文件无 diff 或截断、独立预算、回调在成功与解锁后、异常不改变结果、并行安全收集、取消后已提交尽可能通知 |
| Provider | 文本旧 fixture 不变；Responses 文本+图片及纯图片顺序编码、音视频仍报错；Chat 纯/混合非文本转 tool 错误文本、call_id/顺序保留、无伪造 user/no base64、原 DTO 不变；多 tool call、流式/非流式和原生覆盖回归 |
| 集成 | PNG → FileTools → LLMToolResult → 两种 Adapter 请求验证；真实 Core Workflow 并行 Tool Call → ContextVar → call_output type/data → sink，事件正确关联，Conversation 只收 result；取消不假称事件事务；独立 Queue 示例 |
| 依赖与包 | regex/pathspec 正确声明并 uv 更新 lock；无 CLI 调用、无新通用层；独立包安装/导入/构建，现有 Models/Tools/Provider/Core 集成回归 |

测试用临时目录及 fixture/MockTransport，无真实网络或 LLM；平台缺失链接能力的跳过须说明。按根 AGENTS.md 执行 uv sync --all-packages、包内 pytest、隔离包 pytest、workspace pytest、ruff check/format --check、uv build --package autoagent-agent，记录实际结果。真实 Core 跨包集成测试放根 tests。性能验证使用大文本、深层目录、大量不匹配项、重复文本 diff 和正则超时，检查输出/扫描/内存/取消行为有界并报告环境和结果，不要求达到 rg 性能。不得编造测试通过数。

## 12. Review 重点及后续边界

检查有无 V2 必要能力退化、功能因简化而不合理受限、链接/原子写入/匹配/取消正确性、预算不完整提示、回调不影响已提交副作用、Provider 协议语义及 Core 最新 type/data 集成。实现报告记录 V2 实际复用位置、任何偏差、未支持能力及验证证据。

后续 Rule Policy 讨论 workspace/external、OperationResolver、递归搜索子路径授权、审批期间 TOCTOU、未创建路径归属和真实 OS 隔离；不在本期实现，不宣称当前 FileTools 是安全沙箱。Shell/终端、其他工具、Agent 编排、Session 级 Diff/Undo 均单独设计。Phase 3.3 的正式验收状态不因本次确认自动变更。Coding Agent 不改需求/设计/路线图或宣布验收；Review Agent 审查及负责人确认后方可验收。
