# Phase 4.2 — CommandTools 实现审查

- 日期：2026-12-14
- 分支：agent-rebuild；代码基线：`4e4ff004148cbdee90e7097dd9b185536349b262`
- 对照 [PHASE4.2.md](../requirements/PHASE4.2.md)、DESIGN §8.5、AD-013/014、根及包 AGENTS.md。
- 状态：**Phase 4.2 已独立验收（2026-12-14）；见 [最终验收](PHASE4.2-ACCEPTANCE.md)。Windows Core 仍阻塞整个 SDK 三平台验收。§4.3/6.3 关于组件验收阻塞的旧结论由 AD-015 与最终验收覆盖，历史复审证据保留。**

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

最小修复：只针对 Windows 查找边界，使用本次实际 cwd、有效 PATH/PATHEXT 及正常平台后缀语义，返回实际绝对候选；不要通过临时 os.chdir 或修改 os.environ 来适配 which，也不要引入通用 Shell/程序解析引擎。POSIX 继续复用成熟标准库。测试不同父/子 cwd 的同名程序、环境 PATHEXT 覆盖；须纳入下文三平台 CI 的 Windows 实际执行验证；允许少量平台可控单元测试补充候选生成覆盖，但不得代替实机验证。不禁止已有合法批处理/直接 argv 或扩展路径。

### F3（中）：初始 stdin 在发送结束后仍被完成记录持有

位置：_process.py:81、101–106、173–180。LocalProcess 将完整初始输入 bytes 保存为 self._stdin_data，_initial_input 写入完成后没有释放，终态记录同样保留原 bytes，直至容量淘汰或 aclose。输出缓存有界不代表这部分有界；默认 32 记录可额外积累多份无业务用途的巨大输入。没有任何重读/重放 stdin 契约，也不需要为了历史保留输入。

最小修复：初始 feed 只在尚未完成输入时拥有该数据，完成/异常/取消后释放引用（例如局部参数或 finally 清理）。不为此设置新的 stdin 长度上限、缓存层、配置或数据 DTO。补充大初始输入消费完成/终态后不再持有原输入的针对性验证；可使用小型内存测试或直接验证私有引用生命周期，避免脆弱的 RSS 断言。保留初始输入与后续 write 顺序、EOF、反压及取消语义。

## 3. 非阻塞事项与验收证据

原实现报告记录 Linux CPython 3.12.16：CommandTools 11 项、Agent/隔离包各 81 项、全仓 907 项通过；ruff lint、Python 格式检查、构建及五个独立示例通过。既有只读 Markdown 格式差异 14 个。报告基准 16 MiB 输出保留 1 MiB：41.357 ms / 2641274 B Python 峰值；8 并发各 1 MiB：37.644 ms / 4271053 B；1 MiB 分 21 页读取：17.620 ms / 1495126 B。代表负载未见明显资源问题；只测一档总输出量不证明所有规模内存恒定，但有界实现方向正确。不要求新建性能框架或优化已可接受的热点。

Review Agent 实际核对固定源码、测试、正式需求、实现报告和上述 CPython 3.12 shutil.which 源码；在本地运行 F1 最小真实脚本复现（Python 3.13.5）。本地 git ls-remote 因 GitHub DNS 无法解析，未独立 checkout 或执行完整 pytest/benchmark；Windows/macOS 未实机验证。F2 源码确认与实机测试应区分。POSIX 脱离进程组、Windows 已失去父进程关系的后代清理仍为需求已确认边界，不以此要求重写整个生命周期。

## 4. 跨平台支持与 CI 验收（负责人补充确认，2026-12-14）

AutoAgent SDK 的目标平台为 Linux、macOS、Windows，而非仅 Coding Agent 当前使用的 Linux 开发环境。本轮负责人确认，在 F1–F3 修复之外建立长期跨平台 CI。当前 Linux 测试报告不是三平台兼容性证明。保持平台差异在实际需要的少量内部实现中，不为此引入 Environment、Backend Protocol、平台专用 Python 依赖或强制 WSL/Docker。

### 4.1 兼容性边界及检查

- 通用：Python 3.12+ 标准库、asyncio subprocess、合并输出管道、stdin、Cursor、超时、取消和实例资源清理均应可在三平台正常工作。Windows 使用支持 subprocess 的事件循环（默认 Proactor）；不强制支持 SelectorEventLoop，不修改宿主全局事件循环策略。
- Linux/macOS：默认 Bash（若可用），POSIX 进程组清理；检查显式程序路径、符号链接与 ..、继承管道、正常退出和取消。不得依赖 /proc、Linux 专属可执行文件、GNU 命令扩展或固定 /bin 路径实现 SDK 通用逻辑。测试优先 sys.executable、pathlib、临时目录与标准库；平台专属测试按真实能力限定。
- Windows：默认优先 PowerShell 7，再尝试 Windows PowerShell 5.1；检查有效 cwd、PATH、PATHEXT、大小写不敏感的环境覆盖、含空格/Unicode 的路径与 argv、初始和后续 stdin、合并输出、UTF-8 Shell 初始化、超时/终止/关闭及系统自带 taskkill 的实际行为。可用的两种 PowerShell 分别测试，缺失时如实说明；缺少 Shell 不影响直接 argv。允许非 UTF-8 原生程序输出使用 replacement，不承诺任意程序编码无损。
- POSIX 普通受管进程组清理和 Windows best-effort 树清理按 PHASE4.2 既有边界验收；不要求对主动逃逸或已丢失父进程关系的后代提供新保证。Windows symlink/junction 能力受实际权限及系统配置影响，不以模拟测试替代可用能力下的实际测试。
- 同时检查已验收 FileTools 的路径、链接、编码、原子替换、复制/移动/删除等平台敏感行为；保持现有合法用法及契约。不得为了 CI 通过而禁用正常功能、泛化 skip/xfail、吞掉异常或放宽断言。

### 4.2 长期 GitHub Actions 工作流

在仓库现有 CI 中补充三平台测试，若没有合适工作流则新增 .github/workflows/sdk-cross-platform.yml。先检查已有工作流，避免重复建设。本次明确授权修改必要 GitHub Actions 配置及相关测试；不涉及部署、发布、凭证、外部服务或重新规划其他模块。

- matrix.os: ubuntu-latest、macos-latest、windows-latest；fail-fast: false；先使用 Python 3.12（SDK 最低支持版本），暂不扩大为所有 Python 版本组合。记录实际 runner OS、Python/uv 版本。
- 使用 GitHub 托管 runner、checkout 与 uv 官方 setup-uv action；使用现有 uv.lock，uv sync --locked --all-packages，不安装额外 OS 专属 Python 依赖。工作流使用跨平台命令，不假定默认 shell 是 Bash。
- 触发至少覆盖 push 到 agent-rebuild/main 及面向 main 的 pull_request，支持 workflow_dispatch 手动验证；最小必要 permissions: contents: read，合理 job timeout。与已有 CI 约定协调，不改变分支保护或其他工作流。
- 每个平台运行 uv run pytest packages/autoagent-core/tests packages/autoagent-agent/tests；至少运行独立 commands.py、file_tools.py 示例（其他独立示例可一并运行）。保留 Linux 完整 workspace、Agent 隔离包、lint/format、构建等现有验收要求。三平台矩阵不新增根 tests/ 临时 Core Workflow。
- 尽可能让 F1–F3 的真实回归进入正常包测试，尤其 F2 必须在 Windows runner 上验证不同宿主/子进程 cwd、有效 PATH/PATHEXT 及实际选中的程序，而非仅模拟 os.name。合法平台差异使用窄条件与明确理由，报告各平台 passed/skipped/failed 及原因。优先复用现有测试，不建立新测试框架。

### 4.3 通过标准与范围控制

F1–F3 修复、三平台实际 CI 运行及结果为本轮验收依据。记录对应代码提交、每个平台 job/run URL、测试通过数与跳过理由。不能把 CI 文件已写、任务 queued/in_progress、Linux 本地测试通过或平台模拟测试写成三平台已通过。

如果 CI 暴露 CommandTools 或 FileTools 的真实跨平台问题，允许最小范围修复并补充包内回归，保留现有行为，不进行架构重构。若发现 Core 或其他已验收模块的独立缺陷，先定位、报告具体问题及复现证据，不擅自改动 Core 公共契约或开展无关重构；需要独立修复的事项由负责人决定。任何平台失败或无法运行 CI（例如 workflow 权限、额度、runner 不可用）应明确列为尚未验证/待处理，不得自行宣布验收。

## 5. 修复交付

完成 F1–F3、上述三平台 CI 工作流及必要的跨平台回归/局部修复。保留原有公共契约，不新增架构、依赖、Rules、PTY、全局环境修改、临时 Core Workflow 或任意输入限制。运行针对性测试、Agent/隔离包、workspace pytest、lint/format、受影响示例、构建；针对 F3 记录必要的输入保留验证，若涉及性能路径则复跑相关已有 benchmark。

提交代码与工作流至 agent-rebuild，实际触发并检查三平台 CI；若发现范围内失败，修复后重新验证。更新 REPORT-PHASE4.2-COMMAND-TOOLS.md，记录修复内容、所有实际执行证据、三平台结果及未解决问题。不要修改正式需求、DESIGN、DECISIONS、ROADMAP、AGENTS.md 或其他阶段验收状态；不要合并 main 或自行宣布验收。交付后等待 Review/负责人确认。

## 6. 修复后复审（2026-12-14）

复审基线 `7c551a206280e09f584031c291e15676b053f6c4`，实际代码/测试基线 `999e00c3564a7ebe9d0cd79c0f409d5bb4604d42`；两者仅有报告及 benchmark JSON 差异。F1–F3 复审通过。POSIX 保留符号链接与 .. 的原生路径语义及最终解释器链接；Windows 独立查找使用有效 cwd/PATH/PATHEXT，实际回归覆盖父子 cwd、后缀顺序及收窄、Unicode 路径和环境覆盖；初始 stdin 局部持有、完成后释放，4 MiB 输入的完成/运行中两种回归通过。生产源码净增 55 行至 1348 行，无额外依赖、新架构、FileTools/Core 生产源码或通用契约修改。新增工作流符合 §4.2，保留两包及五个示例的三平台运行、Linux 隔离/全仓/lint/format/build；Linux format 步骤指定现有包 Python 目录，未声称全仓 Markdown 格式通过。

### 6.1 独立核查 CI 证据

Review Agent 直接读取 [第二轮 Run 49245841179](https://github.com/lilislight/autoagent-next/actions/runs/49245841179) 的三平台 Job 状态和原始日志，而非仅采信报告。

| 平台 | Agent | Core | 五个独立示例 | Job |
| --- | --- | --- | --- | --- |
| Linux | 84 passed, 1 skipped | 826 passed | 通过 | [151503414746](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414746) 成功 |
| macOS | 84 passed, 1 skipped | 826 passed | 通过 | [151503414630](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414630) 成功 |
| Windows | 84 passed, 1 skipped | 824 passed, 2 failed | 通过 | [151503414047](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414047) 失败（仅 Core 步骤） |

Linux 全仓 910 passed, 1 skipped，隔离 Agent 包 84 passed, 1 skipped，lint/format/build 步骤成功。每平台一个 skip 为 Windows 或 POSIX 专属测试；未见大范围跳过。Windows PowerShell 实测测试对每个可用解释器运行，至少一个可用；日志未分别打印两种解释器的检测状态，不额外宣称两者均已独立确认。Windows tree 测试验证实际 parent+grandchild 启动、terminate 返回及 PID 文件存在，未直接断言 grandchild 已退出；故仅将其作为 best-effort 清理路径的执行证据，不宣称完整进程树清理已证明，后续可补窄范围后代退出验证。无本轮独立本地全仓 pytest/benchmark 重跑。

[第三轮 Run 49246285931](https://github.com/lilislight/autoagent-next/actions/runs/49246285931) 对报告提交再次触发。复审时 Linux 成功、Windows Agent 84 passed, 1 skipped、五个示例通过、Core 825 passed, 1 failed（仍为 test_subworkflow.py:784）；macOS Job 尚未完成。不得将此轮称为全绿。

### 6.2 Core 独立问题与后续

Windows 重复失败 test_pause_and_checkpoint_recompile_nested_segment_in_place（test_subworkflow.py:784，elapsed_ns > 0 实际为 0）和间歇失败 test_timeout_discards_late_results_and_finishes_operator[False]（test_execution.py:641，5 ms deadline 与 10 ms 同步工作，结果 completed），首轮另有报告记录的 test_empty_stream_does_not_finish_after_attempt_deadline[async-suppresses-cancellation]（test_stream.py:292，取消后仍执行 reducer.finish）。短时钟精度/事件循环调度为合理调查方向，但后两项尚不能直接定性为测试问题；超时后迟到结果及 finish 禁止是实际语义，必须保留断言并定位。elapsed_ns 允许真实零耗时的测试假设和计时精度须分别讨论，不伪造正耗时。建议在 core-dev 另行处理，审查验收后合 main，再同步 agent-rebuild，运行三平台矩阵确认。不要在 agent-rebuild 直接修改 Core 以掩盖失败，不增加 Windows skip/xfail 或提高业务 timeout 下限。本轮不改 Core 代码。

### 6.3 性能与结论

实现报告复测 16 MiB 输出 41.357→47.568 ms（约 +15.0%，单组 3 次样本不能认定稳定退化，也不能表述为耗时完全无退化）；8 并发 37.644→37.209 ms、分页 17.620→17.564 ms；Python 峰值基本不变或略降。无证据要求再做性能重构。CommandTools F1–F3 修复通过且 Agent 三平台功能验证通过；整个 SDK Windows Core 失败仍是 §4.3 的跨平台验收阻塞项。保留当前实现，等待负责人决定 Core 专项修复和 Phase 4.2 最终验收；不合 main，不自行改验收状态。
