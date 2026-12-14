# Phase 4.2 — CommandTools 实现审查

- 日期：2026-12-14
- 分支：agent-rebuild；代码基线：`4e4ff004148cbdee90e7097dd9b185536349b262`
- 对照 [PHASE4.2.md](../requirements/PHASE4.2.md)、DESIGN §8.5、AD-013/014、根及包 AGENTS.md。
- 状态：**架构审查通过；三个局部问题修复后复验，暂未验收。**

## 1. 总体结论

实际新增 commands.py 802 行、_process.py 484 行、导出净增 7 行，共 1293 行，相对 V2 execution 1209 行增加约 6.9%。没有明显过度架构：直接复用 FunctionTool/ToolSet，两个平坦参数工具，普通实例持有进程集合。无 Core/Host/Session、Backend/Service、ToolContext、Rule/Resolver、PTY、日志/Preview 引擎或新增依赖；FileTools 和通用 Tool 契约未修改。包内测试及独立示例符合 AD-013。

实际代码保留 V2 增量 UTF-8、绝对偏移、有界尾部缓存、shield 启动/等待/清理、POSIX 进程组及 Windows taskkill。单流 bytearray 代替双流 deque；通过 loop.subprocess_exec + SubprocessStreamProtocol.process_exited 事件区分主进程退出与管道 EOF，避免 V2 10ms 轮询；公开 transport.close 处理继承管道。非消费式 Cursor、首次 cursor=0、None 最新预览、过期与非字符边界诊断、has_more 与终态分离均符合需求。进程记录容量预留/终态淘汰、初始 stdin 顺序、read/wait 取消、启动取消、独立 deadline、实例 close 设计总体合理。不要全面重构或机械追求比 V2 更少行数。

## 2. 必须处理的局部问题

### F1（中高）：程序路径词法归一化改变符号链接/.. 的真实含义，可能执行错误程序

位置：commands.py:100–109（_search_path_for_cwd）、281–307（_resolve_program）。显式路径在调用 OS 之前执行 os.path.normpath，PATH 相对项与 which 返回值也经过相同词法折叠。这不等价于 OS 对链接和父目录逐段解析。

本地 Linux CPython 3.13.5 使用临时目录和两个实际可执行脚本独立复现：

- workspace/link 指向 outside/sub，workspace/run 与 outside/run 输出不同。
- 原始 workspace/link/../run 由 OS 执行 outside/run，输出 EXPECTED。
- normpath 折叠为 workspace/run，执行另一个脚本，输出 WRONG。

因此 command=["./link/../run"] 会选错目标；PATH 中存在同类链接/.. 的目录也受影响。这违反 §3.1/4 直接 argv 与实际 cwd 路径语义，并非单纯风格问题。

最小修复：构造实际 cwd 下的绝对候选但保留 OS 需要处理的路径成分，避免在程序查找与返回时无条件 normpath 折叠链接/..。不要简单 resolve 全部程序最终链接，避免破坏 .venv/bin/python 等链接路径自身的解释器识别语义。保留合法相对/绝对路径，不新增任意限制或路径框架。补充实际链接/.. 执行回归（显式路径及 PATH 项），保留 venv/最终链接语义。

### F2（中高，Windows 平台源码确认）：程序查找使用父进程 PATHEXT/cwd 而非本次有效环境/cwd

位置：commands.py:281–307。当前调用 shutil.which(program, path=search_path) 并直接接受返回结果，显式路径也调用 shutil.which。核对 [CPython 3.12 Lib/shutil.py 的 which](https://github.com/python/cpython/blob/3.12/Lib/shutil.py) 实现：Windows 分支从父进程 os.getenv("PATHEXT") 读取后缀，并可插入 os.curdir（父进程 cwd）到搜索列表首位。传入 path 参数只覆盖 PATH，不覆盖这两项。Linux 本地 CPython 3.13.5 源码同样如此。

这会使 env={"PATHEXT": ...} 覆盖不生效，并在调用 cwd 与宿主 cwd 不同、存在同名程序时选中错误文件或返回相对路径，违反 §4 有效环境与 cwd 契约。此为标准库源码级结论，不声称已在 Windows 实机复现。

最小修复：只针对 Windows 查找边界，使用本次实际 cwd、有效 PATH/PATHEXT 及正常平台后缀语义，返回实际绝对候选；不要通过临时 os.chdir 或修改 os.environ 来适配 which，也不要引入通用 Shell/程序解析引擎。POSIX 继续复用成熟标准库。测试不同父/子 cwd 的同名程序、环境 PATHEXT 覆盖；有 Windows 实机则执行，否则明确未实机验证，允许针对候选生成做少量平台可控测试，不伪造 Windows 验收。不禁止已有合法批处理/直接 argv 或扩展路径。

### F3（中）：初始 stdin 在发送结束后仍被完成记录持有

位置：_process.py:81、101–106、173–180。LocalProcess 将完整初始输入 bytes 保存为 self._stdin_data，_initial_input 写入完成后没有释放，终态记录同样保留原 bytes，直至容量淘汰或 aclose。输出缓存有界不代表这部分有界；默认 32 记录可额外积累多份无业务用途的巨大输入。没有任何重读/重放 stdin 契约，也不需要为了历史保留输入。

最小修复：初始 feed 只在尚未完成输入时拥有该数据，完成/异常/取消后释放引用（例如局部参数或 finally 清理）。不为此设置新的 stdin 长度上限、缓存层、配置或数据 DTO。补充大初始输入消费完成/终态后不再持有原输入的针对性验证；可使用小型内存测试或直接验证私有引用生命周期，避免脆弱的 RSS 断言。保留初始输入与后续 write 顺序、EOF、反压及取消语义。

## 3. 非阻塞事项与验收证据

原实现报告记录 Linux CPython 3.12.16：CommandTools 11 项、Agent/隔离包各 81 项、全仓 907 项通过；ruff lint、Python 格式检查、构建及五个独立示例通过。既有只读 Markdown 格式差异 14 个。报告基准 16 MiB 输出保留 1 MiB：41.357 ms / 2641274 B Python 峰值；8 并发各 1 MiB：37.644 ms / 4271053 B；1 MiB 分 21 页读取：17.620 ms / 1495126 B。代表负载未见明显资源问题；只测一档总输出量不证明所有规模内存恒定，但有界实现方向正确。不要求新建性能框架或优化已可接受的热点。

Review Agent 实际核对固定源码、测试、正式需求、实现报告和上述 CPython 3.12 shutil.which 源码；在本地运行 F1 最小真实脚本复现（Python 3.13.5）。本地 git ls-remote 因 GitHub DNS 无法解析，未独立 checkout 或执行完整 pytest/benchmark；Windows/macOS 未实机验证。F2 源码确认与实机测试应区分。POSIX 脱离进程组、Windows 已失去父进程关系的后代清理仍为需求已确认边界，不以此要求重写整个生命周期。

## 4. 修复交付

只修改 F1–F3 的必要实现、相应包内测试、报告；保留其余契约。不要新增架构、依赖、规则、PTY、全局环境修改、临时 Core Workflow 或 arbitrary 输入限制。运行针对性测试、Agent/隔离包、workspace pytest、lint/format、受影响示例，针对 F3 记录必要的输入保留验证；若涉及性能路径则复跑相关已有 benchmark。明确 Windows 未实机事项，不将平台模拟描述成实机通过。更新 REPORT-PHASE4.2-COMMAND-TOOLS.md 并提交 agent-rebuild，等待 Review/负责人验收，不自行修改正式需求、DESIGN、DECISIONS、ROADMAP 或接受状态。
