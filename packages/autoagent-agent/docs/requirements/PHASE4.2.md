# AutoAgent Agent — Phase 4.2 CommandTools

> 状态：已独立验收（2026-12-14），最终代码基线 `999e00c3564a7ebe9d0cd79c0f409d5bb4604d42`；见 [最终验收](../reviews/PHASE4.2-ACCEPTANCE.md)。Windows Core 独立问题不阻塞本组件验收，整个 SDK 三平台验收仍待修复（AD-015）。
> 开发分支：agent-rebuild；设计起点 `f2edd00e8e6b433756ad6fed01c5bf5d1a7de1fe`（Phase 1–3、4.1 已验收）。实现前同步最新远程分支。
> V2 固定参考：[lilislight/AutoAgent@63a22a0](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution)。§9 指明具体复用代码。遵守 DESIGN §7–8、AD-014、AD-013 及根/包 AGENTS.md。

## 1. 目标与边界

提供可独立使用的本地命令执行和进程管理工具。短命令直接得到结果，长命令 yield 后继续运行，可读取增量输出、等待、写 stdin、停止及列举；硬超时与调用等待分离。以 V2 已成熟的异步 subprocess 逻辑为起点，直接移植适用实现并删去旧架构，不从零设计另一个进程系统。

- 复用已验收的 FunctionTool、ToolSet、LLMToolCall/Result。普通 CommandTools class 持有资源、稳定的两个 FunctionTool 属性及 Iterable，不新增 ToolGroup、Service/Backend/ProcessHandle Protocol、ExecutionCapabilities、ToolContext、通用 ToolOutput 或配置框架。
- 优先 Python 3.12+ 标准库 asyncio、subprocess、pathlib、shutil、codecs、collections、os、signal 等。异步子进程直接 await，不在线程中阻塞执行整条命令，不新建执行线程池；无需新增依赖。若确需额外依赖，先说明具体问题及获得负责人确认。
- 不依赖 Core/Host/Session/Invocation；不预建 Environment、远程 Backend、PTY/ConPTY、持久 Shell、进程持久化/重连、日志管理器、Cache/Temp 专用管理、Preview Engine、Rule Policy 或 OperationResolver。保留现有通用 Policy 绑定能力但不默认安装策略。FileTools 不改动。
- V2 execution 十个文件约 1209 行（含 logs/preview）；简化后以其规模为参照，不设 LOC 硬限制，不为缩短代码删掉真实能力或压缩格式。优先可读的成熟实现，仅为实际边界增加必要代码。

## 2. 公共接口

从 `autoagent.agent.builtins.commands` 及 `autoagent.agent.builtins` 导出 CommandTools，根 agent/__init__ 保持轻量。推荐 commands.py + 少量私有进程实现（如 _process.py），文件拆分不作硬约束。

```python
class CommandTools:
    def __init__(
        self,
        workspace: str | Path,
        *,
        shell: str | None = None,
        env: Mapping[str, str] | None = None,
        default_timeout: float | None = 120,
        max_output_bytes: int = 50 * 1024,
        max_retained_bytes: int = 1024 * 1024,
        max_running_processes: int = 8,
        max_records: int = 32,
    ): ...

    # stable FunctionTool attributes:
    execute_command: FunctionTool
    manage_process: FunctionTool

    async def aclose(self) -> None: ...
    # 支持 async with（进入返回 self，退出关闭）
```

workspace 为已存在的规范化绝对目录，公开只读 Path 属性。构造不启动进程或后台任务；同实例两个工具可独立选择及组合：

```python
async with CommandTools("/project") as commands:
    tools = ToolSet(commands)
    selected = ToolSet([commands.execute_command])
```

实例属于一个事件循环，开发者负责持有和关闭，不能把未关闭实例跨事件循环共享。不同实例记录独立；同实例可跨多个 Tool Call 或上层 Invocation 继续使用，不要求任何 Session 身份。关闭实例后不得再启动或管理进程；aclose 幂等。不要提供 attach 到任意 PID 的能力。

初始化 env/shell/预算属于开发者配置，不是模型参数。数值校验限于必要有效性：有限非负等待/超时、正的容量、输出预算至少能容纳一个 UTF-8 字符；配置不能制造不可用的记录容量（max_records 可独立限制，实际有效并发受两者约束）。不设置 V2 的固定 600 秒上限或固定全局并发上限。

## 3. 模型可见工具

下列为绑定方法的目标签名；注解可用 Annotated/Field 写清语义。工具名称、参数名、默认值保持一致；使用平坦参数，不建立多个联合请求 DTO。

```python
async def execute_command(
    command: str | list[str],
    cwd: str = ".",
    timeout: float | None = None,
    yield_seconds: float = 10,
    stdin: str | None = None,
    keep_stdin_open: bool = False,
) -> dict: ...

async def manage_process(
    operation: Literal["read", "wait", "write", "terminate", "list"],
    process_id: str | None = None,
    cursor: int | None = None,
    wait_seconds: float = 0,
    text: str | None = None,
    close_stdin: bool = False,
) -> dict: ...
```

返回普通 JSON-compatible dict，现有 FunctionTool 自动转 TextContent JSON；不修改公共结果契约，不新增结果包装或 metadata。也不需要定制 Tool 子类。§7 定义模型可见结果字段。参数错误、启动失败、无效 handle、输入不可用等普通异常经现有 FunctionTool 生成 is_error=True；正常得到命令非零退出、超时、主动停止仍返回带明确状态的结果（普通 dict 对应 is_error=False），由调用者根据 state/exit_code 判断命令成功。取消传播，不返回假成功。

### 3.1 execute_command

- str 由实例绑定的 Shell 解释（管道、重定向、变量和命令组合）；list[str] 的首项为程序、其余为独立参数，直接执行，不 split/join、不经过 Shell、不重复展开变量/通配符。空命令/空程序、NUL、无法启动的程序应给出明确错误。正常参数空字符串、空格、Unicode 保留。
- cwd 相对 workspace 解析，绝对路径、..、~ 及显式外部目录合法；实际 cwd 必须存在且为目录，不改变全局 cwd。每次独立启动，不隐式保留上一命令的 cd、export 或 Shell 状态。
- 初始 stdin 为 UTF-8 文本；未提供且不保留 stdin 时用 DEVNULL 或关闭管道；提供初始输入后默认关闭。keep_stdin_open=True 才保留后续可写的 stdin。输入为空合法；写入异步 drain，不能阻塞其他进程的输出或事件循环。
- 启动后最多等待 yield_seconds，先完成则尽早返回；0 表示启动后立即返回状态。yield 到期不取消进程；返回同一 process_id，不重新启动。初次返回从 cursor=0 读取仍保留的前缀（若旧输出已被淘汰须明确标记），后续使用 next_cursor。
- timeout=None 使用实例 default_timeout；default_timeout=None 表示无硬期限；单次 timeout=0 显式无硬期限；正值为进程运行硬期限（自成功启动算起），与 yield/read/wait 无关，不能通过轮询延长。负值/NaN/Infinity 非法。期限到达清理进程并报告 timed_out；不要求所有调用具有期限。正常退出与超时竞争时按实际已观察到的生命周期状态处理，不将单纯 yield 到期报告为超时。

### 3.2 manage_process

list 不需要 process_id，列出本实例保留记录（含运行中及已结束），返回紧凑摘要；其他操作必须提供实际返回的 process_id。cursor 是输出位置，不用于 list 分页；不提供外部 PID、跨实例访问或自动重连。

| operation | 语义 |
| --- | --- |
| read | 从 cursor 读取；如无未读输出且仍 running，最多等待 wait_seconds，输出到达或结束即返回；0 立即返回 |
| wait | 等待进程终态或 wait_seconds 到期；期间产生输出不提前结束等待，之后按 cursor 返回输出；0 仅查询，不终止 |
| write | 向已打开的 stdin 发送 text（None 当空字符串）；close_stdin 可独立关闭输入；等待 drain，必要时有界失败，之后按 cursor 返回当前输出，不把 write 当作重新启动 |
| terminate | 停止所拥有的进程，完成必要清理再返回状态及输出；已结束时允许查询其既有终态，不重写为 terminated |
| list | 列出本实例保留进程，包含 ID、命令简要预览、cwd、state、exit_code；必要时标注截断 |

read/wait/write/terminate 都使用相同的非消费式输出读取；仅 read/wait 使用 wait_seconds，不为无关参数增加复杂互斥校验。write 的输入反压必须有界或可取消，建议参考 V2 5 秒 drain 期限，不设固定业务运行时长上限。并发 write 按实际提交串行化，close 之后再写给出明确错误；write 取消可能已经部分写入，不承诺事务或幂等。read/wait 取消只结束本次等待，不影响已交付给调用者的后台进程。terminate 取消也应确保已发起的清理继续完成。

## 4. Shell、cwd 与执行环境

默认 Linux/macOS 使用 Bash（非交互、无 startup profiles），Windows 优先 PowerShell 7 (pwsh)，缺失时尝试 Windows PowerShell 5.1。shell 参数用于明确选择受支持的解释器（bash/pwsh/powershell，允许对应可执行路径），显式选择不可静默切换。不需要支持任意 Shell 方言及复杂 Shell 配置。Shell 缺失给出可读错误；不影响 list[str] 的直接执行。模型 Schema/description 应说明当前实际 Shell 及必要语法差异（例如 Windows PowerShell 5.1 不支持 &&）。避免为了描述工具而启动进程。

优先沿用 V2 Shell argv 与 Windows UTF-8 初始化逻辑，直接调用 asyncio.create_subprocess_exec；Bash 使用 --noprofile --norc -c，PowerShell 使用 -NoLogo -NoProfile -NonInteractive -Command。程序名按系统可执行文件查找与 cwd 语义处理，显式相对程序路径相对于实际 cwd，Windows 注意 PATH/PATHEXT 与 Python 平台差异。不得通过额外 Shell 包裹 argv；Windows 原生批处理文件由 OS 可能经命令解释器处理，不将 list 模式宣称为安全隔离。

每次启动使用当前 os.environ 的副本，并覆盖构造时提供的 env，不修改全局 os.environ。env=None 表示完整继承，不采用 V2 白名单；不加入 token 过滤、Cache/Temp 专用设置或环境隔离框架。Windows 环境键遵循平台大小写语义，保留正常 PATH/解释器环境。无用户指定编码协议，输出按 UTF-8 增量解码（无效字节 replacement），Windows Shell 尽可能初始化为 UTF-8，不承诺任意原生程序都输出 UTF-8。

命令工具以当前 OS 权限运行，workspace 仅为路径基准，继承环境可能包含敏感变量。没有沙箱、文件权限保护、命令安全分类或后台可靠任务保证。不得隐式重试/重放有副作用的命令。

## 5. 输出：合并管道、有界缓存、显式 Cursor

启动使用 stdout=PIPE、stderr=STDOUT。单个持续运行的异步读取任务从启动开始排空管道，即使无人轮询或缓存已满也继续读；不要用一次性 communicate() 收集无限输出，也不要按行阻塞等待换行。使用增量 UTF-8 解码（errors="replace"）保留分块中跨边界的字符，归一为 UTF-8 字节。Cursor 是此归一化输出流的绝对字节位置（从 0 起），不是 OS 原始字节、字符数或行号。

- 保留最近 max_retained_bytes 字节，淘汰最早输出；记录绝对 retained_start 和 end_offset。用 bytearray 或 deque 等简单有界结构，避免每小块复制完整历史；无需自研环形缓冲框架、双流索引、逐行截断或 Preview 引擎。持续输出时内存不能随总输出增长。
- read 非消费式：同一个 Cursor 可以重复读取、多个消费者互不影响；不同时间的新输出可能追加、旧输出也可能淘汰，不承诺同一 Cursor 永远得到完全相同结果。
- 显式 cursor>=0：从指定位置读取最多 max_output_bytes 的输出正文，按实际返回范围给出 next_cursor。cursor < retained_start 时从仍保留的起点继续并标记丢失；cursor > end_offset 明确错误，不等待未来位置。非字符边界可向前对齐并明确说明跳过字节，不返回半个 UTF-8 字符或无法推进的 Cursor。
- cursor=None：非消费式最新输出预览，返回最近不超过 max_output_bytes 的完整字符文本；读到当前末尾。它不是自动增量位置，下一次增量读取应传 next_cursor。execute_command 首次读取例外，按 §3.1 从 0 开始。read 的等待以请求位置为准；None 预览有缓存时直接返回，无输出时可等待。
- has_more 只表示本次 next_cursor 后当前还有已缓存输出，不代表进程是否完成。truncated 表示请求的旧输出已经丢失、字符对齐跳过或最新预览省略了前缀；正常分页仍有 has_more 时不必标为数据丢失。retained_start 允许重新读缓存，明确告知模型无法找回被淘汰的内容。
- 预算限制 output 正文的 UTF-8 字节，而不是 JSON 转义后的外层文本长度；状态及紧凑元数据另外返回。list、command preview 和错误诊断同样保持合理有界，不需要通用预算框架。
- 完整长期日志由调用者使用 Shell 重定向配合 FileTools 自行读取，本阶段无专用 log_path 或落盘回放。

## 6. 生命周期、并发、取消与清理

CommandTools 持有普通进程记录集合，process_id 为实例生成的 opaque ID（例如 proc_ + UUID），不是系统 PID。运行、启动中、清理中的记录占用容量，启动前预留容量防止并发超限；满时拒绝本次启动并提示查看/停止现有进程，不杀死其他正在运行的进程来腾位置。max_records 满时可淘汰最早已完成记录，不能淘汰运行记录。已完成记录仍可读输出直至淘汰或关闭；不得无限保留任务、句柄、异常、命令和输出。

最小状态 running / exited / timed_out / terminated；正常 exited 的 exit_code 可以非零。管道或启动后内部 I/O 错误应有明确诊断并进行清理，不报告假成功。进程已启动但尚未交付 handle 的 execute_command 取消，必须等待启动结果并停止所拥有的进程；交付前 yield 等待被取消同样清理。已交付的进程在不同工具调用之间继续运行，独立 monitor 驱动硬超时，不依赖轮询。

- 复用 V2 shield/settle 思路：等待 handle 不得因 wait_for 的等待超时取消实际监控任务；启动/停止/close 的取消与竞争必须有清晰所有权和单次清理。不因父任务取消遗留未追踪子进程或吞掉取消。
- POSIX 使用 start_new_session=True 与进程组信号（先 TERM，短暂宽限后 KILL）；Windows 可复用 V2 系统自带 taskkill /T /F，失败时直接 kill，明确 best-effort。这里是命令工具的 OS 进程管理，不新增平台专用 Python 依赖或后端协议。不要承诺主动脱离进程组、Windows 已失去父进程关系或非本实例启动的进程一定能被清理。
- 普通主进程退出后处理仍持有管道的后代；清理、排空输出及关闭 stdin/管道均有界，不允许继承管道导致 wait/close 永久挂起。尽可能用公开 asyncio API；如确有 CPython transport 关闭的必要性，限于私有进程实现，说明理由和回归证据，不新增广泛的私有 API 依赖。
- aclose 停止本实例仍在启动/运行/清理的记录，等待必要清理、释放管道/任务及记录。关闭与启动竞争不得产生无人管理的进程。重复 close、terminate 无额外副作用；不引入全局资源注册或宿主生命周期框架。
- 进程资源在同一实例/事件循环内存活；Core checkpoint 不包含真实进程资源，Host 重启后不能恢复或按旧 ID 重连。显式 Cursor 只保证尚存缓冲数据的可重读，不提供副作用 exactly-once。

## 7. 返回结果及示例

execute_command 和非 list 的 manage_process 返回普通 dict，最小字段：

```json
{
  "process_id": "proc_...",
  "cwd": "/project",
  "state": "running",
  "exit_code": null,
  "output": "Starting tests...\n",
  "next_cursor": 18,
  "retained_start": 0,
  "has_more": false,
  "truncated": false
}
```

state 必须反映实际状态；exit_code 在仍未退出时为 null，终态返回已知原生退出码（确实无法取得才为 null 并说明）。可增加简单 reason/error 或 wall_time_seconds 辅助诊断，不建立通用结果/错误 DTO。list 返回 {"processes": [...], "truncated": false}，每条为紧凑记录摘要。不把 running、等待到期、正常非零退出与启动失败混淆。模型说明明确：发现 running 时继续使用同一 process_id，不重跑命令。

通过 FunctionTool 的实际调用验证（示例使用 Python 可执行文件，不依赖外部项目或网络）：

```python
import json
import sys
from autoagent.agent.builtins import CommandTools
from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import ToolSet

async def invoke(tool, **args):
    result = await tool.ainvoke(LLMToolCall(
        call_id="demo", name=tool.definition.name,
        arguments=json.dumps(args),
    ))
    if result.is_error:
        raise RuntimeError(result.content[0].text)
    return json.loads(result.content[0].text)

async with CommandTools(".") as commands:
    tools = ToolSet(commands)
    result = await invoke(
        commands.execute_command,
        command=[sys.executable, "-u", "-c",
                 "import time; print('start'); time.sleep(.2); print('done')"],
        yield_seconds=0,
    )
    process_id = result["process_id"]
    print(result["output"], end="")
    while result["state"] == "running" or result["has_more"]:
        result = await invoke(
            commands.manage_process, operation="wait",
            process_id=process_id, cursor=result["next_cursor"],
            wait_seconds=1,
        )
        print(result["output"], end="")
```

正式 examples/commands.py 应在 async main 中组织上述用法，展示直接 argv、可用时 Shell 字符串、yield 后增量读取、结束后重复 Cursor 或显式停止以及 async with 清理。不构造 Core Workflow，不假装真实产品会话。

## 8. 验收重点（可观察行为，不指定算法）

| 范围 | 必要证据 |
| --- | --- |
| 绑定/参数 | 稳定两工具、ToolSet 选择/组合、str/list[str] Schema；空参数、带空格/Unicode 字面参数；Shell 管道/重定向；无 Shell 仍可 argv；不改变全局 cwd/env |
| cwd/env | 实际 cwd、相对/绝对/外部路径、显式相对程序；继承当前环境并覆盖，不修改父进程；可用平台 Shell/编码 |
| 短/长命令 | 快速退出、非零退出、yield=0 与正等待、无输出长命令、正常结束；运行中调用 read/wait 不重启 |
| 输出 | 合并 stdout/stderr、持续大量输出（超过 pipe 和保留预算）、无换行、跨 chunk UTF-8/非法字节、缓存淘汰、过期/非法 Cursor、多消费者重读、分页 has_more/终态区分、输出预算 |
| stdin | 初始输入及 EOF、保留 stdin 后多次写/关闭、写入已关闭管道的错误、输入反压及取消 |
| 超时/清理 | 硬期限独立于 yield 和重复 wait，timeout=0/默认 None；显式终止、启动中取消、交付前取消、已交付后 read/wait 取消不杀进程、进程树/继承管道有界清理 |
| 资源所有权 | 独立实例无法管理彼此 ID、并发启动不超容量、只淘汰完成记录、close/terminate 幂等、close 与启动竞争、无遗留监控任务/普通子进程；无需 Host/Session |
| 简化 | 无新增依赖、无 V2 架构层、无权限/PTY/日志等范围外能力；不改已验收公共契约；报告实际源码复用与规模 |

测试以真实本机 Python 子进程为主（sys.executable、临时目录、事件/有界等待，避免固定脆弱 sleep 断言），平台专属用例明确条件。需要验证启动/关闭等窄竞争时允许少量可控测试替身，不构建假进程框架。POSIX 实际进程组及继承管道、Windows 支持情况分别记录；没有 Windows/macOS 环境就明确未实机验证，不要求为通过模拟测试新增专用库。

性能至少给出大量输出及多进程的小型代表性验证，记录峰值 Python 分配、输出总量/保留量、耗时及运行环境；若有性能问题才做额外优化，不要求构建通用 benchmark 平台。正式可复现脚本及原始数据置 benchmarks/phase4.2-command-tools/。

## 9. V2 源码复用清单（必须先阅读）

固定源码版本 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f`，路径均为 autoagent/agent/execution/。下表为实际源码函数及行号，可直接移植适用代码并按新契约删减；不是要求照搬所有旧行为。可在本地现有 V2 checkout 使用 git show <sha>:<path> 阅读，或访问固定链接；无法访问时报告，不伪称已复用。

| V2 固定源码 | 应复用/参考 | 必须删除或调整 |
| --- | --- | --- |
| [local.py:15–84](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/local.py#L15-L84) | settle；LocalProcess 初始化；_collect/_append/_boundary：shield 清理、增量解码、绝对偏移、有界保留、UTF-8 对齐 | 合并为单 stdout 管道，删除 stream name、output_log 与双流处理；不强制保留 deque |
| [local.py:85–107](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/local.py#L85-L107) | _initial_input/write：输入锁、drain、关闭 stdin、BrokenPipe | 保留必要反压/关闭；不增加交互协议 |
| [local.py:108–192](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/local.py#L108-L192) | _stop/_stop_once/_monitor/wait/terminate：进程组、Windows taskkill、硬期限、继承管道、shield | 删除 spec/log 耦合，支持无期限；优先公开 API/有界清理，不机械照搬 10ms 轮询或私有 transport |
| [local.py:193–247](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/local.py#L193-L247) | read：非消费 Cursor、条件等待、过期偏移、has_more、截断诊断 | 单 output 字符串、无逐行 preview、无日志和两流合并 |
| [local.py:248–276](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/local.py#L248-L276) | _windows_process_options、spawn：标准 subprocess 参数及 Windows 隐藏窗口 | 直接创建本地进程，不保留 LocalExecutionBackend/ResolvedExecution Protocol，stderr=STDOUT |
| [manager.py:14–116](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/manager.py#L14-L116) | ManagedProcess.stop、ProcessManager.start/get/records：启动预留、记录淘汰、shield 与启动取消 | 移除 Session/Invocation/scope、Host 全局容量、backend/prepare 注入；普通实例记录集合即可 |
| [manager.py:122–140](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/manager.py#L122-L140) | aclose/_close_all：清理全部拥有记录、关闭竞争 | 不提供 Host 资源或 terminate_invocations |
| [service.py:74–157](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/service.py#L74-L157) | _directory/_binary/_shell_binary/default_shell/shell_description：路径、程序及 Windows Shell 查找 | 不限制 cwd 在 workspace，不保留 root identity / Service 层；env 完整继承覆盖 |
| [service.py:177–239](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/service.py#L177-L239) | _plan 中 Shell argv、PowerShell UTF-8 前导及 stdin 转码 | str/list[str] 代替 mode DTO；删除 cache/temp/log、环境白名单、复杂计划及固定最大时限 |
| [service.py:245–377](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/service.py#L245-L377) | execute 的 yield/取消，_manage 的 read/wait/write/terminate/list，结果状态及提示 | 不使用 ToolContext、OperatorCallContext、ToolOutput、Session 或 list cursor；新签名/结果按本稿 |
| [tools.py:111–137](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/tools.py#L111-L137)、[group.py:10–31](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/execution/group.py#L10-L31) | 两工具语义、所有者关闭 | 用普通绑定方法构造 FunctionTool；不移植 ToolGroup、_ExecutionTool Schema 重写和 lifespan 框架 |

V2 models.py 的模式/管理联合 DTO、backend.py 的协议、logs.py、preview.py 仅作历史参考，不移植。当前包既有 FunctionTool 和 FileTools 是新接口/风格的直接参照。

以下仅为关键复用片段（V2 源码缩短展示及新版适配方向，不是要求逐字实现的伪完整实现）：

```python
# V2 local.py:47–53，增量 UTF-8 解码思想（新版一个合并流）
decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
while raw := await stream.read(8192):
    await append(decoder.decode(raw).encode("utf-8"))
await append(decoder.decode(b"", final=True).encode("utf-8"))

# V2 service.py:209–223，Bash 参数语义；新版统一 str / argv
argv = [shell_executable, "--noprofile", "--norc", "-c", command]
# list[str] 则直接传给 create_subprocess_exec(*command, ...)
# V2 local.py:262–266：新版只需将 stderr 改为 STDOUT。
```

V2 local.py:15–22 的 settle 与 manager.py:94–115 的 shield 启动/取消处理是优先复用项；先理解为什么启动任务与等待任务要分离，再删去 Session/Backend/Service。不要在 wait 超时时取消真实进程 monitor，也不要在无输出时停止排空管道。

## 10. 验证与交付

遵守 AGENTS.md、AD-013，从仓库根使用 uv：

```bash
uv sync --locked --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --no-dev --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
uv run python packages/autoagent-agent/examples/commands.py
```

运行所有受影响的独立示例、验证 sdist/wheel 包含新增模块与 py.typed。既有 Markdown 格式差异披露，不修改只读文档。新增 Agent 包内测试和 examples/commands.py，不新增根 tests/ 临时 Core 集成或 Agent Loop。提交中文 `docs/reports/REPORT-PHASE4.2-COMMAND-TOOLS.md`，记录 V2 函数级复用/删除、实际源码行数、依赖、测试和性能结果、平台限制与未执行项。Coding Agent 不修改 DESIGN/DECISIONS/ROADMAP/requirements/reviews/AGENTS.md，不自行验收或扩展 Rules、MCP 等范围；提交并 push agent-rebuild 后停止。
