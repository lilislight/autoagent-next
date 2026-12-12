# AutoAgent Agent — Phase 4.1 File Tools 设计与实现需求（评审草案）

> 状态：待 Review Agent 审查及负责人确认；不是已批准需求。
> 目标分支：`lilislight/autoagent-next` / `agent-rebuild`，核查基线 `6c3d0f70c4703fee1883dd3344fffffdb29cb27e`（Merge main into agent-rebuild）。
> V2 参考：`lilislight/AutoAgent` / `refactor`，固定提交 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f`。
> 本阶段先完成文件工具的功能与正确性；Rule Policy、OperationResolver、审批和安全隔离留后续阶段单独设计。

## 1. 目标、边界与基本原则

提供可直接组合到通用 Agent、Coding Agent、个人助理的本地文件工具，基于现有 `FunctionTool`、`ToolSet` 和 `LLMContent`。保持模型易用、开发者易组合、实现易维护。不是文件系统框架，也不是 Agent 专用 Runtime。

- 使用普通 `FileTools` class，初始化绑定 workspace；各 Tool 作为普通 `FunctionTool` 实例公开，可独立选择。
- 全部使用 Python 标准库（`pathlib`、`os`、`shutil`、`tempfile`、`io`、`codecs`、`base64` 等）；不调用 CLI、不下载 `rg`/`fd`，不增加第三方依赖。未来可替换搜索内部实现，但不得改变已约定的工具语义。
- 不引入 Environment、FileService、Backend Protocol、ToolGroup、专用 Tool 子类、隐式 Context、配置管理器或执行器。无需修改现有 Tools/Models/Core 公共契约。
- 不要求调用工具前先读文件，不要求版本号、Cursor、Session 或 Workflow；不维护读取记录、撤销历史或文件快照数据库。
- 不实现任何权限默认规则、权限绑定便捷 API、OperationResolver、Policy 逐文件过滤或授权计划。沿用现有 FunctionTool 的可选 policy 能力，但本阶段不配置、不求值、不更改它；测试直接调用 `ainvoke` 即可。
- workspace 是相对路径基准，不是访问边界；工具将以进程的 OS 权限执行。不得宣称是 sandbox。产品接入不可信 Agent 前需另行解决授权与隔离。
- 必须遵守仓库根和 package `AGENTS.md`。不以实现方便、性能或减少测试为由改变已约定语义。确有变更需求，先报告并取得负责人确认。

## 2. 公共接口与组织方式

建议放在 `autoagent.agent.builtins.files`，从该模块及 `autoagent.agent.builtins` 导出 `FileTools`、`FileEdit`（根 `autoagent.agent.__init__` 保持轻量）。内部模块按实际规模拆分，例如 `tools.py`、`_search.py`、`_edit.py`，不强制文件结构。

```python
from autoagent.agent.builtins import FileTools
from autoagent.agent.tools import ToolSet

files = FileTools(workspace="/projects/demo")
all_tools = ToolSet(files)
selected_tools = ToolSet([files.read_file, files.edit_file, files.grep])
```

```python
class FileTools:
    def __init__(
        self,
        workspace: str | Path,
        *,
        max_output_bytes: int = 50 * 1024,
        ignore_directories: Iterable[str] = (
            ".git", ".venv", "node_modules", "__pycache__",
        ),
    ) -> None: ...

    @property
    def workspace(self) -> Path: ...

    def __iter__(self) -> Iterator[Tool]: ...
```

- 每个公开工具属性为稳定的 `FunctionTool` 实例（不是每次访问重新构造）；普通 bound method 或闭包生成 JSON Schema，不将 `self`、workspace 或内部限制暴露给 LLM。迭代返回全部 11 个工具，顺序固定。
- 不继承 `ToolSet`；每个实例自己的 Tool 及其可变属性独立。允许相同 workspace 创建多个实例；不同 workspace 的同名工具不能直接放入同一个 ToolSet，遵循已有同名冲突语义。
- workspace 构造时 `expanduser().resolve(strict=True)`，必须是存在的目录，保持稳定且只读属性；不调用 `os.chdir()`。忽略目录配置复制为独立不可变集合/序列。
- 同步文件 I/O 可用同步 handler；较长的扫描、读写及目录复制建议采用 `async def` + `asyncio.to_thread` 适配，避免阻塞 Core 的 async 调度。不得增加全局工具线程池或修改 FunctionTool。取消等待并不保证停止已开始的线程或撤销文件操作；不承诺取消即回滚。

## 3. 工具清单（11 项）

以下是拟议的模型侧参数签名；不是必须公开的 Python 实现方法。默认值、返回格式和功能范围是本草案供审查的设计选择。

| Tool | 参数 | 结果 |
|---|---|---|
| `read_file` | `path, offset=1, limit=200, column=1` | 带行号文本或图片 |
| `write_file` | `path, content` | 创建/覆盖确认 |
| `edit_file` | `path, edits` | 批量编辑确认、可选有界 diff |
| `list_directory` | `path=".", limit=200` | 直接子项 |
| `glob` | `pattern, path=".", limit=200` | 匹配路径 |
| `grep` | `pattern, path=".", include=None, ignore_case=False, context=0, limit=100` | 匹配行及上下文 |
| `stat` | `path` | 文件/目录/链接属性 |
| `mkdir` | `path` | 创建目录 |
| `copy` | `source, destination, overwrite=False` | 复制确认 |
| `move` | `source, destination, overwrite=False` | 移动确认 |
| `delete` | `path, recursive=False` | 删除确认 |

正则表达式暂缓：`grep` 第一版只接受字面字符串，不暴露未实现的 `regex` 参数。原因是 Python `re` 无可靠的匹配超时，协作式扫描预算不能防止单次灾难性回溯；未来可随 CLI 或独立设计加入。与此前讨论相比，为避免超长行不可继续读取，Read 保留轻量的 `column` 参数（不是不透明 Cursor）。以上两点请 Review Agent 重点判断。

## 4. 共同契约

### 4.1 路径与符号链接

- 允许相对路径、绝对路径、`..`、`~`（按本机 `Path.expanduser` 语义）；相对路径相对于 workspace，不相对于进程 cwd。空路径、NUL、不能解析的路径返回明确错误。禁止使用字符串前缀判断路径关系。
- 共享私有路径处理逻辑，保留最后一级目录项身份与解析目标的区别：解析父目录，不盲目对所有操作的末级路径统一 `resolve()`。否则删除/移动链接可能误删/误移动目标。
- `read_file`、`edit_file`、`write_file` 对显式文件链接跟随有效普通文件目标；编辑/覆盖目标而非用普通文件替换链接。悬空链接在这三类操作中报错，避免意外创建目标。显式指定有效目录链接作为 list/glob/grep 的搜索根可以访问其指向的目录。
- 递归发现不跟随目录链接及文件链接；list 可显示链接，glob 可返回匹配的链接路径，但不得跟随其内容；grep 不读取递归发现的链接。显式指定普通文件链接作为 grep 目标时可以读取其内容。
- `stat` 报告末级链接本身（包括悬空链接）及目标信息（可获得时）；`delete`/`move` 操作末级链接本身；`copy` 复制链接本身，目录复制保留内部链接，不跟随目标。Windows junction/reparse point 不得被递归当成普通目录跟随；不能可靠保留的链接类型应明确报错。
- 仅按本机文件系统语义支持路径；不模拟其他 OS 路径，不展开 shell 变量或通配符（glob/include 除外）。路径输出使用一致、可再次传给工具的形式。内部可用 `Path`，返回的搜索路径优先 workspace 相对路径，外部资源返回绝对路径；不得返回含混的相对基准。
- 不引入 V2 的根身份指纹、授权锚点、目录 fd 链或安全沙箱；仍需基本的文件类型检查、防误操作与可预见的链接处理。本阶段不对恶意并发修改文件系统、硬链接别名或其他进程提供安全隔离保证。

### 4.2 返回与错误

复用 FunctionTool 自动转换：成功文本返回 `str`（或 `TextContent`）；图片返回现有 `ImageContent` 或 `list[LLMContent]`。不新增 FileToolResult、structured_content、metadata、专用异常层或 DTO 层。

错误通过抛出有明确消息的普通异常，由 `FunctionTool.ainvoke` 转换为 `LLMToolResult(is_error=True)`。不要用成功字符串伪装执行失败；搜索的部分结果属于成功但必须显式标记不完整。错误应区分不存在、类型不正确、编码不支持、目标冲突、编辑未匹配/歧义/重叠、资源限制和 OS I/O 错误，告诉模型如何纠正。无需为每一种错误定义 code enum。

搜索输出需包含范围/根路径、结果及截断原因；返回 `0 matches` 只有在搜索完整时才能表示无匹配。存在跳过或截断时用 `No matches in scanned files; search incomplete` 一类信息，避免误导。

### 4.3 资源限制与输出格式

建议初始默认值如下，可在评审中调整；不要创建十几个字段的 FileToolsConfig。限制是资源预算，不是权限，也不应成为无关工具的行为约束。

| 项目 | 初始值 | 适用范围 |
|---|---:|---|
| 文本输出上限 | 50 KiB（构造参数） | 所有文本结果，含行号、路径、截断说明等；保证 UTF-8 字符完整 |
| Read 默认行数 | 200 | Read；用户可调整，受输出预算约束 |
| 单次完整 Edit 输入/输出、Write 新内容 | 8 MiB | 需要整体加载的文本操作；不限制普通流式 Read、copy/move/stat/delete |
| 图片原始数据上限 | 8 MiB | Read image；Base64 约增加 1/3，独立于文本输出预算 |
| 搜索累计读取量 | 64 MiB | Grep |
| 遍历检查项上限 | 10,000 | list/glob/grep，包含未匹配和被过滤项 |
| 搜索协作式时间预算 | 10 s | list/glob/grep；非 OS I/O 的硬超时 |

- Read 支持读取大于 8 MiB 的文本文件；不能复制 V2 的先整文件加载再裁剪方式。可按块解码、跳过前置行并增量输出；避免 `read_text().splitlines()`、无界 `readline()` 或 `islice` 仍将超长单行整体装入内存的问题。
- Read 偏移扫描应有独立的资源保护策略（建议 64 MiB/次及 10 s 协作式预算），如果无法到达指定位置应明确报错，不得宣称读完；不能把 Read 和 Grep 的完整文件限制混为一谈。若需要超出扫描预算的随机定位，留作后续需求，不提前实现索引或状态化 Cursor。
- list/glob/grep 必须在收集结果时执行限制，不先建立全量文件树或完整匹配列表再截断。`limit` 为最大返回条目/匹配行数，正整数；同时受输出及扫描预算约束。
- 预留摘要空间，避免截断提示本身超过输出预算；过小、不足以返回一个最小结果及提示的构造参数应拒绝或明确错误。超长路径/单行也要有可理解的处理，不造成无界输出。
- 预算数值不是用户可控的隐藏参数；真正需要扩展时再增加构造选项。不得声称协作式时间预算可中断正在阻塞的系统调用。

## 5. 内容操作

### 5.1 read_file

```python
def read_file(path: str, offset: int = 1, limit: int = 200,
              column: int = 1) -> str | list[LLMContent]: ...
```

- offset、column 为从 1 开始的行/Unicode 字符位置；column 仅作用于首行，后续行从 1 开始；limit 是最多返回的逻辑行数（分片也计作一行）。offset/column/limit 必须为正整数。
- 文本支持严格 UTF-8（含 BOM）及 BOM 标记的 UTF-16 LE/BE（V2 已支持，保留）；不得静默用 replacement character 吞掉解码失败。文本含 NUL（解码后）视为不支持的二进制。无 BOM 的其他编码暂不自动推断。
- 保留空行及原始行号；输出显示 `N | ...`，行标签不属于实际内容。展示的行尾统一，编辑工具负责处理原文件换行。只显示实际读取范围，不为了报告总行数扫描全文件。
- 正常读取到 EOF 明确结束；空文件、offset 超出 EOF 返回明确说明；首行 column 超出有效字符范围应明确报错（位于行尾可继续下一行）。图片没有行分页，offset/column 非默认值时明确不适用。
- 行数达到 limit 或字节预算达到上限而仍有内容，返回下次 `offset` 和必要时 `column`。超长单行可继续读取，不允许静默跳到下一行或下一次调用仍返回同一片段。续读位置按字符而非 UTF-8 字节计算。
- 图片支持 PNG/JPEG/GIF/WebP；识别 MIME 并做最小格式签名检查，原始字节在上限内读入，Base64 编码为现有 `ImageContent(data=..., mime_type=...)`。不实现图像解码/缩放、PDF/Office/音视频解析。图片尺寸和模型兼容性由后续相关功能处理。
- 拒绝目录、FIFO、socket、设备文件等非普通文件；避免直接打开特殊文件造成挂起。对显式路径先检查类型，打开后按适用平台检查实际文件类型；POSIX 可采用非阻塞打开等标准库手段，不承诺完整抗恶意路径竞争。

示例：

```text
File: src/main.py
20 | def main():
21 |     config = load_config()
22 |     agent.run()
[More content available; continue with offset=23, column=1]
```

### 5.2 write_file

```python
def write_file(path: str, content: str) -> str: ...
```

- 创建不存在的文件或完整覆盖现有普通文件；自动创建父目录。不需要先 read，不提供 append、overwrite 参数或 expected_version。
- 内容以 UTF-8 写入，按传入字符串保留换行和末尾换行，不由 OS 默认转换。全量覆盖不是保留原编码的 Edit；即使旧文件是其他编码或普通二进制，也允许显式完整覆盖。旧文件大小不得成为无关的写入限制，不需要为了计算 diff 读取旧文件。
- 新内容超出限制时在创建目录或修改文件之前失败。空内容合法，可创建空文件或清空现有文件。
- 使用同目录临时文件 + `os.replace` 实现单文件原子发布（在 OS 支持的范围内）；失败清理临时文件，不能先截断旧文件。尽可能保留已有文件权限位；不保证保留 inode、硬链接关系、ACL、所有者或所有扩展属性；不承诺掉电后的持久事务。
- 已创建的父目录不属于原子写入事务，失败时可能保留，需如实说明。成功返回 path、created/updated、写入字节数等简明文本。

### 5.3 edit_file

```python
class FileEdit(BaseModel):
    old_text: str
    new_text: str
    replace_all: bool = False


def edit_file(path: str, edits: list[FileEdit]) -> str: ...
```

- edits 非空，old_text 非空；允许 new_text 为空（删除）或与 old_text 相同（合法 no-op）。仅编辑现存普通文本文件。
- 所有 edits 对同一份原始内容匹配，默认必须唯一匹配；`replace_all=True` 替换全部从左到右的非重叠匹配。即使替换后的内容能匹配另一 edit，也不得依次匹配新内容。
- 唯一性检查应识别重叠出现的歧义，例如 `aaa` 中的 `aa` 出现于两个起点，不应误认为唯一。replace_all 则遵循明确的非重叠语义。不同 edit 的选中区间不得重叠；相邻区间合法。不得使用模糊匹配或忽略空白。
- Read 展示的 LF 多行文本应能用于编辑 CRLF 文件。建议匹配时将 CRLF/CR 统一为 LF 并保留到原始字符串的区间映射；写回时未修改区段保持原字节/字符及换行风格，替换区段的 LF 采用被替换区段首个换行风格，若没有则采用文件首个换行风格（无则 LF）。显式混合换行可先规范化为 LF 再按上述规则处理，不做全文件换行重写。保留 BOM、UTF-16 字节序、原编码及未修改区域；不隐式添加末尾换行。
- 先验证所有匹配、重叠和结果大小，再一次性提交。建议排序区间后以片段 join 构建结果，避免反复复制整文件；限制内存与结果大小。任何验证失败都不修改原文件。
- 参考 V2：同一进程相同解析目标的 Write/Edit 互斥覆盖完整的读-改-写过程；应覆盖不同 FileTools 实例。简单的内部路径锁/固定数量分片锁即可，不设计公共 LockManager。普通 Copy/Move/Delete 对相同显式路径尽可能协调，不保证对任意祖先目录并发操作的全局事务。避免多锁顺序死锁。
- 参考 V2 `_change`：Edit 写入前尽可能重新核对原始内容，若发现外部改动则失败而非覆盖。无需公开版本号，检查不能消除检查与替换之间的跨进程竞争；不承诺跨进程 CAS。
- 与 Write 共享原子发布、权限位处理及临时文件清理逻辑。成功返回应用的 edit 数及实际替换数；可附有界 diff，但非必要契约，不为 UI 增加独立元数据。失败说明 edit 序号及未匹配/歧义/重叠原因，提示增加上下文或使用 replace_all。

## 6. 目录发现与内容搜索

### 6.1 list_directory

```python
def list_directory(path: str = ".", limit: int = 200) -> str: ...
```

仅返回直接子项：名称/可复用路径及类型，普通文件可附大小。包含隐藏项及默认忽略目录本身，不递归；符号链接应标明。使用 `os.scandir`，资源受限时标注部分结果。空目录明确返回空。无需 Cursor、递归模式、文件名过滤或完整 stat DTO。

### 6.2 glob

```python
def glob(pattern: str, path: str = ".", limit: int = 200) -> str: ...
```

- path 为目录；pattern 是相对于 path 的 POSIX 风格路径匹配表达式，不是 regex。禁止绝对 pattern 或 `..` 路径段（外部搜索通过 path 指定）。支持 `*`、`?`、字符类及完整路径段 `**`（零层或多层目录）。大小写明确区分，跨平台匹配一致。
- `*.py` 仅匹配搜索根直接子项；`**/*.py` 匹配根及各层；`src/**/*.py` 同理。`*` 不跨路径分隔符；支持匹配文件、目录或链接路径，不跟随递归链接。不要直接用 `fnmatch` 对全路径匹配而破坏 `*` 的层级语义，也不要无界收集 `rglob` 结果。
- 通过私有遍历函数实现，按 pattern 尽量剪枝；输出为可直接传给 read/stat 的路径，根内优先 workspace 相对。返回匹配项类型可选，截断时提示缩小 path/pattern 或提高 limit（若预算仍允许）。

### 6.3 grep

```python
def grep(pattern: str, path: str = ".", include: str | None = None,
         ignore_case: bool = False, context: int = 0,
         limit: int = 100) -> str: ...
```

- pattern 非空、单行字面字符串；不支持正则/多行匹配。大小写敏感默认；ignore_case 使用明确 Unicode casefold 语义。每个匹配行返回一次，不按出现次数重复。path 可为单个文件或目录；目录搜索递归。
- include 无分隔符（如 `*.py`）匹配任意深度文件名；含 `/` 时相对搜索根按 Glob 路径规则匹配；无 include 不限制文件名。明确此便利规则和 glob 本身 `*.py` 的不同。
- 返回路径、1-based 行号及匹配行文本；context 返回前后 N 行，默认 0，非负整数（建议上限 20）。相邻/重叠上下文合并，不重复输出；context 行不计入匹配行 limit，但计入输出字节预算。匹配行过长可截断并标明，read_file 可继续查看。
- 使用与 Read 共同的文本编码约定，逐块/逐行读取，严格计量扫描字节。普通目录搜索可跳过二进制、解码失败、无法读取的文件及超长行/不支持的特殊项，但须报告跳过数量/原因（有界示例），并标记搜索不完整；显式指定文件时编码/IO 错误直接报错。若对超长行截断扫描，不能宣称该行完整搜索。不得对整文件无界读取；可选使用增量匹配而非跳过长行。
- 若解码失败发生在已返回匹配的后部，不能把该文件当作完整搜索；明确部分结果。不要求全量扫描以计算总匹配数。扫描预算达到上限即停止并提示缩小范围。

示例：

```text
Search root: src
src/agent/tools.py:62: class FunctionTool:
src/agent/models.py:18: class FunctionToolDefinition:
2 matching lines (search complete).
```

### 6.4 共同遍历规则

- 使用共享的私有目录遍历/过滤逻辑，不设计 SearchBackend、Cursor、目录版本或查询指纹；结果顺序尽量稳定，可按目录项排序，但不得为了排序无界收集全部项。完整结果建议确定性排序；部分结果不承诺全局排序/一致快照。
- 默认不进入 `.git`、`.venv`、`node_modules`、`__pycache__` 等配置目录。忽略规则仅影响递归进入，不隐藏 list 的直接子项；glob 可以匹配目录本身。显式将被忽略目录作为搜索根时仍可搜索其内容；其内部遇到同名忽略目录按常规处理。允许初始化时传空集合关闭默认忽略。
- 不默认忽略所有隐藏文件；不实现 `.gitignore`、negation、继承和动态生成目录规则。此项是有意延后，而不是宣称行为等价于 Ripgrep。未来 CLI 必须显式对齐当前规则（不能无声启用默认 ignore/regex）。
- 不递归跟随链接、junction、特殊文件；目录消失、无法读取等情况提供有界诊断，显式根路径错误直接失败。预算统计所有访问的目录项，防止大量不匹配项导致无界搜索。
- 不保证完整仓库快照一致性，不返回 Cursor；结果不足时通过缩小路径、过滤或调整 limit 重新搜索。

## 7. 文件管理工具

本版不再用 V2 的 `manage_files(request: DiscriminatedUnion)`；各工具单独暴露。复制、移动、删除支持目录（较 V2 有意扩展），但不把 `shutil` 隐式语义直接暴露给模型。

| Tool | 具体语义 |
|---|---|
| stat(path) | 返回路径、类型、大小（文件）、修改时间（带时区或 UTC ISO 8601），链接目标（如可用）；不递归统计目录总大小。 |
| mkdir(path) | 自动创建父目录；已有同名目录成功（幂等），同名文件失败。 |
| copy(source, destination, overwrite=False) | 源为普通文件、目录或链接；destination 永远是完整目标路径，不是隐式的目标父目录。自动创建缺失父目录；目录复制保留链接，不跟随。 |
| move(source, destination, overwrite=False) | 移动文件、目录或链接；目标为完整路径；自动创建父目录。优先同文件系统 rename，跨文件系统可复制成功后删除源。 |
| delete(path, recursive=False) | 删除文件、链接或空目录；非空目录须明确 recursive=True。缺失路径报错。 |

额外约束：

- copy/move 默认不覆盖。`overwrite=True` 仅允许普通文件替换普通文件；目录对已有目标（即便同为目录）、文件/目录类型冲突、目标链接一律报错，不隐式 merge、不递归清空目标。此设计是有意简化覆盖契约，是否支持目录合并由评审确认。
- 同源目标、同一实际文件（如可检测的 hardlink）及将目录复制/移动到自身子树等情况在变更前拒绝；不允许直接移动/删除绑定的 workspace 根目录或文件系统根目录，也不得移动/递归删除其祖先导致 workspace 失效。此为工具生命周期及明显误操作约束，不是权限系统；应审查是否保留。末级链接删除只删除链接项。
- 不覆盖时，不能仅依赖 exists 检查再调用可覆盖的原语。采用适用平台的独占创建/无覆盖操作或等效方案；对于标准库无法跨平台原子保证的目录 rename 等情形，应明确并发保证边界并测试静态冲突，不声称绝对无竞争覆盖。
- 单文件复制支持二进制与大文件，不应用 Edit 的内存上限；使用流式复制。目录复制/跨文件系统移动/递归删除不承诺事务原子性；失败可能产生部分结果，应标明已知状态。跨文件系统移动必须先确认复制成功才删除源，不能在部分复制后删除源；不吞错误。能安全清理本次创建的临时产物时清理，不删除既存目标或并发生成的其他文件。
- 删除、移动不依赖读取文件内容；不要复制 V2 `_manage` 为版本校验而读取全部文件的行为。拒绝直接复制/读取设备、FIFO 等特殊文件；目录复制遇到不支持的特殊项应报错，不能静默复制缺失内容。
- 成功文本说明实际源/目标路径、操作类型；失败说明冲突及下一步。不引入文件事务或回滚框架。

## 8. V2 复用清单（实现时必须对照，不直接移植架构）

以下依据固定提交源码；实现 Agent 应实际阅读相关函数，判断哪些算法和测试可复用，而不是仅根据工具名称重新写一份功能缩水版。

| V2 位置 | 参考内容 | 新版差异与要求 |
|---|---|---|
| `files/group.py` — `FileTools` | 初始化绑定、工具可独立选择 | 普通 class + FunctionTool + iterable；移除 ToolGroup/Service。 |
| `files/tools.py` — 六个 handler | LLM 参数描述、错误恢复提示、Read/Write/Edit/Search 语义 | 直接生成 schema；简化参数，拆分 list/glob 和管理操作，不使用 `_FileTool` 动态 schema 或 ToolContext。 |
| `files/service.py` — `_resolve`, `_target` | workspace 相对路径、外部绝对路径 | 保留路径处理能力；不移植授权操作模型、scope 判定或身份锚点；末级链接按操作处理。 |
| `_bytes`, `_decode`, `_read`（约 233–319 行） | 普通文件检查、编码/BOM、NUL、图片、带行号及列续读 | 保留这些行为；Read 改为有界流式读取，不强制 8 MiB 文件整体上限，不输出 version。 |
| `_change`, `_write`（约 320–378 行） | 同目录临时文件、权限位、发布前冲突检查、清理 | 保留原子发布及 Edit 冲突检查；Write 默认覆盖且不读取旧文件，不要求 expected_version 或 metadata diff。 |
| `_edit`（约 379–405 行） | 原始内容匹配、replace_all、区间排序/重叠校验、一次提交、保留 BOM | 保留核心算法；修正重叠出现歧义、处理 Read/CRLF 兼容；尽量单次 join。 |
| `resource_locks`（约 67–96 行） | 多实例共享路径锁，按确定顺序取锁，释放清理 | 可复用思路或用简单分片锁；不需要外部 LockManager。 |
| `_entries`, `_list`, `_search`（约 483–744 行） | 惰性遍历、有限批次、过滤生成目录、不跟随目录链接、扫描及输出预算、部分成功 | 保留有界算法和诊断；删除 cursor、查询/目录指纹、gitignore 层级规则、权限过滤、mode、正则依赖。Grep 输出实际匹配行。 |
| `_manage`（约 745–790 行） | 明确目标冲突、显式删除、普通文件操作 | 拆为独立工具；支持目录与大文件；不读取待删除文件，不继承旧版仅普通文件传输限制。 |
| `execute`（约 791–823 行） | I/O 错误可理解，资源锁、结果边界 | 不依赖授权 plan、不建立独立 service dispatcher；借助 FunctionTool 的异常转换。 |
| `files/models.py` | FileEdit、资源预算及管理参数 | 只保留简洁 FileEdit；必要预算内部常量/少量构造参数。 |
| `files/operations.py` | 操作分类及 workspace/external | **本阶段不实现**；保留源码作为后续 Rule Policy 设计参考。 |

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

## 9. 与现有 Agent 基础设施的兼容性

基于 `agent-rebuild` 当前 [FunctionTool](https://github.com/lilislight/autoagent-next/blob/6c3d0f70c4703fee1883dd3344fffffdb29cb27e/packages/autoagent-agent/src/autoagent/agent/tools/function.py)、[ToolSet](https://github.com/lilislight/autoagent-next/blob/6c3d0f70c4703fee1883dd3344fffffdb29cb27e/packages/autoagent-agent/src/autoagent/agent/tools/toolset.py)、[Content Models](https://github.com/lilislight/autoagent-next/blob/6c3d0f70c4703fee1883dd3344fffffdb29cb27e/packages/autoagent-agent/src/autoagent/agent/models/content.py)。

- `FunctionTool` 从 Python 函数签名生成 Pydantic 参数 schema，支持 bound method、普通同步/异步函数；验证参数后执行并转换返回。使用该现有能力，不能为 FileTools 再造 schema/解析层。
- `ToolSet` 接受 Iterable[Tool]，支持普通组合与动态增删；无须新增 group API。
- `ImageContent` 的字段是 `data` 与 `mime_type`，不要复制 V2 的 `DataSource` 结构。
- 本阶段新增工具的 `operation_resolver=None`，不设置任何默认 Policy；不需要 Core API、Host、Session、Provider 或 LLM 调用才能使用文件工具。
- 为后续 Rule Policy 保留的仅是稳定 workspace 属性、清楚的 path 参数与统一路径处理；不预先增加 authorization context 或隐藏的执行计划。递归搜索如何处理子路径授权、审批期间路径变化及符号链接竞争，均属于后续阶段，不能把当前实现宣称为安全授权。

## 10. 实施顺序

属于同一个 Phase 4.1，可逐步提交但统一验收；不在本需求内提前开发 Policy。

1. 建立 FileTools、workspace 绑定、公共导出和简单共享路径/输出辅助函数；完成 ToolSet/schema 基础测试。
2. 实现 Read/Write/Edit，优先复用 V2 的编码、精确编辑、原子发布及并发处理经验；完成核心正确性测试。
3. 实现 List/Glob/Grep，重点测试匹配语义、路径可回传、过滤及有界搜索；不调用 CLI。
4. 实现 Stat/Mkdir/Copy/Move/Delete，测试目录、链接、覆盖和失败行为。
5. 提供最小可运行 Example，组合 FileTools + FunctionTool/ToolSet 与现有 Core Workflow（若需跨包验证，测试放在根 tests）。不创建新的 Agent Loop，不要求真实 LLM 或外部网络。
6. 完成正式验证及中文实现报告，列出实际复用的 V2 逻辑、任何偏差、未支持功能和真实测试证据。由 Review Agent 审查，负责人确认后验收。

## 11. 验收标准与测试覆盖

以可观察行为为主；不要只测试 Python 标准库自身，避免内部实现细节型 mock。测试使用临时目录，网络/真实 LLM 禁止。平台不支持某些链接测试时标记并说明，不能悄悄删除用例。

| 范围 | 必须覆盖的行为 |
|---|---|
| FileTools / schema | 11 项稳定工具实例；不暴露 workspace/self；参数必选/默认正确；独立实例、部分组合、同名冲突；无需 policy 或 core 执行环境。 |
| workspace | 相对、绝对、`..`、不同实例、进程 cwd 变化不影响绑定；不存在或非目录初始化失败；路径输出可再次传给工具。 |
| Read | 空文件、正常/越界 offset、limit、空行、UTF-8 多字节/BOM、UTF-16 BOM、CRLF、非法编码、二进制、图片 MIME/base64、大文件分段、超长行续读（无丢失/重复）、资源限制与特殊文件。 |
| Write | 创建父目录、覆盖、空内容、旧文件大于编辑上限仍可覆盖、权限位、UTF-8/换行、临时文件清理、失败不破坏原文件、大小超限先失败。 |
| Edit | 单处/多处、删除、replace_all、原始内容匹配、无匹配/多匹配/重叠出现/跨 edit 重叠、后一个 edit 失败时前一个未生效、BOM/CRLF/混合换行、无末尾换行、并发编辑、外部变动检测及失败清理。 |
| List/Glob | 直接子项、隐藏文件、目录与链接、空目录、`*.py` vs `**/*.py`、零层 `**`、`*` 不跨层、路径过滤、忽略目录及显式访问、链接循环、扫描/输出/结果上限。 |
| Grep | 单文件/目录、字面特殊字符、大小写、include 两种模式、匹配行号与内容、上下文合并、重复匹配计数、无匹配、跳过二进制/异常文件、预算限制及不完整结果、超长行、显式文件错误。 |
| 管理工具 | stat 普通/目录/链接、mkdir 幂等、复制二进制和大文件、目录复制与内部链接、移动/重命名、冲突与 overwrite、完整目标路径、自身/子树、删除空/非空目录、递归开关、workspace 根及祖先保护、悬空链接不误删目标。 |
| 并发及错误 | 同进程不同 FileTools 实例同路径的 Edit 不丢更新；失败返回 `is_error=True`；部分搜索明确提示；目录批操作非事务失败如实报告。 |
| 包兼容 | 无额外第三方依赖；不调用 CLI 或修改全局 cwd；已有 Tools/Models/Providers 测试继续通过；独立 package 安装/导入/构建；真实 Core 集成 smoke test。 |

建议验证命令（遵循根 AGENTS.md，按实际变更范围执行并记录）：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

性能验证：不要求先优化到 Ripgrep 水平。使用临时生成的深层目录、大文本及大量不匹配项，验证扫描预算和输出/内存不会随整个树或文件无限增长；记录环境、规模、实测数据、限制及任何未运行的验证。涉及正式 benchmark 时遵循根 AGENTS.md 的存档规则。不编造性能目标或测试结果。

## 12. Review Agent 重点审查项

请基于当前源码和 V2 原始实现独立评审本草案，不以本草案的存在作为设计已批准的证据。

1. 是否能直接使用当前 FunctionTool/ToolSet，是否无意中引入新的工具基础设施或修改已有契约？
2. V2 的哪些真实功能被保留、哪些被有意移除？是否还存在未识别的关键正确性退化？重点检查 V2 测试和真实行为，而不只是结构对比。
3. Read 的 column 续读、UTF-16 BOM、编码/换行与 Edit 的一致性是否值得保留？64 MiB Read 偏移预算可能限制超大文件后部随机访问，是否有更简单且不引入状态的解决方式？
4. Write 默认覆盖并创建父目录、Edit 原始内容批量匹配和锁的语义是否一致？是否能在不恢复版本框架的情况下保留必要正确性？
5. Glob/Grep 的匹配、忽略、输出路径、结果截断及搜索预算是否清晰可实现？暂缓 Regex、完整 gitignore 是否合适？是否存在未来 CLI 替换的语义隐患？
6. 11 个独立工具是否适当？目录操作、覆盖规则、workspace 根/祖先保护、链接行为是否必要且不过度限制合法用法？特别审查跨平台 no-clobber 与跨文件系统部分失败语义。
7. 是否有任何不必要的抽象、参数、重复验证、隐性限制或复杂机制？是否有可直接依赖标准库的简单实现而不损失已约定功能？
8. 是否完整排除 Rule Policy、OperationResolver、审批、授权和沙箱实现？后续加入权限时哪些风险需处理（只记录，不在本阶段实现）？

建议评审报告按「阻塞问题 / 应修改的功能语义 / 可选简化 / 后续权限议题 / 验收建议」分类，指出具体文件与源码依据，区分确认问题和假设。对于改变已有设计的建议，给出影响与替代方案，请负责人确认。

## 13. 文档与实施状态

- 本稿为设计/需求评审材料，已提交至 `agent-rebuild` 供评审，未执行实现或测试。最新分支 HEAD 已核实；V2 主要源码已核读，但未完整运行 V2 测试或核查全部历史测试用例，不能宣称已达到 V2 功能等价。
- 本阶段刻意移除或延后：独立 Environment、Service/Backend、ToolGroup、版本/历史、Cursor、Regex、完整 gitignore、文档格式解析、权限与审批、远程文件系统、CLI。涉及安全隔离的 V2 能力不在本阶段提供。
- 本稿新增待确认设计决策包括：11 工具及命名、Read column、支持 BOM UTF-16、字面 Grep、默认资源预算、链接细节、目录 Copy/Move/Delete、有限覆盖、根目录保护及并发保证边界。以上不是已验收契约。
- 评审与负责人确认后，按仓库文档规则更新 `packages/autoagent-agent/docs/DESIGN.md`（调整 Environment/Built-in Tools 边界）、`DECISIONS.md`、`ROADMAP.md`，并将本稿修订为正式 `docs/requirements/PHASE4.1.md`，再交 Coding Agent 实施。不得由 Coding Agent 自行改写需求或宣布验收。
- Phase 3.3 现有状态及其正式验收不因本稿自动变更；未来 Rule Policy 单独设计与验收。
