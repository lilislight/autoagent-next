# AutoAgent Agent — Phase 6 Skills

> 状态：已独立验收（2026-12-14），最终代码基线 `a388abbb9a4aada8f3013c9bb827e25fa5786734`；见 [最终验收](../reviews/PHASE6-ACCEPTANCE.md)。
> 分支：agent-rebuild；设计基线 `7e7accc4043fc930fbf3a4215514f1b83516e6e9`（已同步 Core timing correctness）；实现前同步最新远程代码。
> 依据 DESIGN §10、AD-013/015/017、根及包 AGENTS.md。Phase 1–5 已验收。

## 1. 定位与范围

Skill 是知识、操作指令和相关资源的组织及访问对象，不是 Tool、Workflow、Runtime 或 Agent。SDK 提供统一 Skill Protocol、一个本地目录实现 DirectorySkill、元数据解析、显式目录发现及 Catalog 文本渲染。开发者可在任意自定义 Workflow/Operator 或普通 Python 中直接使用 Skill，不要求 LLM、ReAct、Provider、ToolSet、Core Runtime 或 Host。

- Skill Protocol 描述实际使用对象，而非 V2 SkillSource + Skill 双层抽象。当前只实现 DirectorySkill；未来 HTTP、包资源、数据库等实现可遵循同一契约，由外部自己实现或按真实需求另行开发。本阶段不预建任何其他实现、Transport、Source/Backend/Factory/Registry。
- Skills 的 read/list 等是普通 Python 资源访问方法，不是面向 LLM 的 FunctionTool。ReAct/Coding Agent 可以仅使用 metadata/location 生成 Catalog，直接通过已验收 FileTools/CommandTools 读文件、读资源和执行脚本；无需调用 Skill.read_text/read_bytes。自定义 Workflow 则可直接读取 Skill，无需绑定文件工具或经过 ToolCall/Policy 执行链。
- Skill 的路径是资源标识，不是 FileTools workspace，不绑定工具、进程或外部权限；不改变现有 FileTools/CommandTools 的路径语义。Skill 访问方法只服务自身资源，不是安全沙箱。所有安装、下载、更新、启停、Skill 选择、配置、鉴权、上下文注入、权限和执行编排归调用方。
- 不移植 SkillSet、Snapshot/Freeze/Revision、SkillLimits、专用资源 DTO、资源分页/游标、自动刷新、SkillScriptRunner、SkillTools、SkillOperations/Core Operator 包装或自定义脚本执行。无固定 LOC 门槛，优先简单标准库与成熟 YAML 库。

## 2. 公开契约

推荐模块 autoagent.agent.skills：models.py、skill.py、_parser.py（必要时）、__init__.py；内部文件组织按最简实现调整。公开仅 SkillMetadata、Skill、DirectorySkill、discover_skills、render_skill_catalog。

### 2.1 SkillMetadata

```python
class SkillMetadata(Model):
    name: str
    description: str
    license: str | None = None
    compatibility: str | None = None
    allowed_tools: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    extensions: dict[str, JsonValue] = Field(default_factory=dict)
```

使用现有 Pydantic Model，独立可序列化，不包含文件句柄、路径、运行对象或指令正文。标准 name/description 必需且非空白；license、compatibility、metadata、allowed-tools 可选。保留未知 YAML Frontmatter 字段于 extensions，allowed-tools 映射 allowed_tools。仅解析数据，不实施 allowed-tools、disable-model-invocation、user-invocable、context、model 或任何其他扩展语义，不自动授予权限、不自动过滤目录或 Catalog。外部可以自行过滤与解释。

Agent Skills 官方规范的名称格式、目录名匹配、长度等属于标准编写建议/兼容性约定，本 SDK 采用宽松加载：非空 name/description、有效 YAML mapping、已知字段类型与可序列化扩展必须有效；不以名称格式、目录名不一致或推荐长度拒绝实际可用 Skill，不改写 name。明确与严格规范验证器的区别，不另外实现 linter 或诊断体系。未知字段保留 JSON-compatible 值；不可表达的数据报明确错误，不静默丢弃或转成不明字符串。

### 2.2 Skill Protocol

```python
class Skill(Protocol):
    @property
    def metadata(self) -> SkillMetadata: ...
    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def location(self) -> str: ...
    def read(self) -> str: ...
    def list_resources(self) -> list[str]: ...
    def read_text(self, path: str) -> str: ...
    def read_bytes(self, path: str) -> bytes: ...
```

采用结构化 Protocol，不要求继承基类，不建立额外抽象工厂或强制 runtime isinstance 检查。metadata/name/description 语义一致；location 是供调用方/模型引用 Skill 主文档的位置（本地绝对路径字符串、未来可为 URI），不规定其必须是 pathlib.Path 或当前文件系统中的路径。read 返回主文档的 Markdown 指令正文（不含 YAML Frontmatter）；list_resources 返回相对于 Skill 根的普通资源路径列表，不包含主 SKILL.md、不返回目录项、不要求 MIME/文件大小/目录树 DTO。read_text/read_bytes 按同一资源路径读取，read_text 为 UTF-8（支持 BOM），read_bytes 返回原始 bytes；允许显式读取主文档 SKILL.md。统一使用字符串相对资源标识（例如 references/api.md），不把它解释为 FileTools Workspace、URL 请求或命令。

同步 Python API；本地直接 I/O，不默认创建线程池或 async wrapper。未来远程实现可以按同一同步契约接入，网络客户端、线程/异步调度由其实现者或调用方选择；不为尚不存在的 HTTP 实现增加 async 双轨契约。普通异常向调用者传播，禁止隐式吞错或执行脚本。

### 2.3 DirectorySkill

```python
class DirectorySkill:
    def __init__(self, directory: str | Path): ...
    # 实现 Skill 的全部属性和方法
    @property
    def directory(self) -> Path: ...
    @property
    def path(self) -> Path: ...  # SKILL.md
```

构造时解析现有目录及 SKILL.md，读取/解析 Frontmatter 获取 metadata；不扫描资源、不长期缓存完整正文、不初始化任何 Tool。directory 为解析后的绝对目录 Path；path 为主文档绝对 Path；location = str(path)。directory/path 是本地实现便利属性，不强制未来所有 Skill 提供本地 Path。

- 标准 SKILL.md UTF-8（含 BOM）、LF/CRLF，首部 YAML frontmatter 以独立 --- 分隔；采用 PyYAML SafeLoader/safe_load 及必要的重复键检查，禁止任意 Python 对象构造，不手写 YAML 解析器。正文完整保留（不做语义处理或截断，分隔符不包含在正文）。文件缺失、非目录、非 UTF-8、错误 YAML/元数据应给出明确异常及位置。
- metadata 在构造时解析一次；read 每次从主文档读取当前正文，list_resources 每次遍历，read_text/read_bytes 每次读取实际文件。无需 snapshot/hash、版本检查、修改检测或自动重解析 metadata；外部需要最新 metadata 时重新构造/发现。不因文件内容更新拒绝后续读取。不要把资源全部读进内存。
- list_resources 返回确定性排序的文件相对路径（统一 /），支持嵌套、自定义目录和隐藏资源，不强制只允许 scripts/references/assets。只列资源文件、不包含根 SKILL.md；不执行脚本，不为了遍历而读取文件内容。不递归跟随目录链接以避免循环；显式访问目录内的合法链接资源仍可按下述路径语义读取。列表不伪称跨所有链接的完整文件树。
- read_text/read_bytes 的 path 是相对当前 Skill 的资源路径，不支持绝对或驱动器相对路径；使用 pathlib 和 OS 原生路径解析，允许指向 Skill 内部的合法路径/链接，最终解析出界时明确失败；允许正常相对路径中的 . 或 .. 只要结果仍属于 Skill。跨平台识别明显的绝对、UNC、驱动器相对形式；不要对合法文件名任意加字符白名单，也不要简单用字符串前缀判断归属。不将合法内部链接一律禁止。对指向目录外的文件链接不列为本 Skill 资源（或明确报错，不跟随读取）；目录链接不递归。只读正常文件，不读取特殊设备/管道；文件不存在、目录而非文件等使用自然异常。此为资源归属语义，不承诺对恶意并发替换的 TOCTOU 安全或 OS 访问隔离。
- 不引入固定读文件大小、资源数、遍历深度、Cursor 或分页等业务限制；直接 API 的调用方选择实际读取内容并承担内存/I/O 成本。对于大量资源/远程场景的限制按实际需求另议。

### 2.4 Discovery

```python
def discover_skills(
    roots: Iterable[str | Path],
    *,
    on_error: Callable[[Path, Exception], None] | None = None,
) -> list[DirectorySkill]: ...
```

roots 是外部明确传入的多个本地集合目录，每个 root 扫描直接子目录中存在 SKILL.md 的候选，不默认扫描用户/home/project/系统目录，不递归扫描 Skill 内部目录；独立的 Skill 目录由 DirectorySkill(directory) 直接使用。按 roots 顺序、每个 root 内按名称稳定排序。普通非 Skill 目录/文件忽略，重复同一实际目录不重复加载；同名但不同实际目录明确报告冲突，不静默覆盖。默认发现错误抛出；提供 on_error 时对该 root/候选的发现异常调用 callback(path, exc) 并继续，重复名保留先前有效项，回调异常正常传播。缺少依赖等环境/编程错误不当作普通单个 Skill 格式错误跳过。无诊断 DTO、持久状态、SkillSet 或自动刷新；外部按需再次发现，自由组合普通 list/dict。当前发现函数特指本地目录，不预设其他来源的发现协议。

### 2.5 Catalog

```python
def render_skill_catalog(skills: Iterable[Skill]) -> str: ...
```

只读取输入 Skill 的 name/description/location，保持传入顺序，生成标准可阅读 XML catalog（使用标准库转义 XML 文本，避免内容破坏结构）：

```xml
<available_skills>
  <skill>
    <name>pdf-processing</name>
    <description>Extract text from PDF files.</description>
    <location>/skills/pdf-processing/SKILL.md</location>
  </skill>
</available_skills>
```

空集合返回空字符串。无 Skill 选择/过滤/自动去重、Prompt 角色、Context 修改、LLMMessage、读取正文或资源、网络访问；location 不做文件系统解析，支持外部自定义 Skill 的任意实际引用位置。调用者决定是否暴露路径以及路径对模型文件工具是否可达。Catalog/Skill 内容不自动成为高优先级指令，不授予工具权限。

## 3. 使用示例（独立于编排）

### 3.1 自定义 Workflow/Operator 或普通程序

```python
from autoagent.agent.skills import DirectorySkill, Skill

def build_instructions(skill: Skill) -> str:
    return skill.read() + "\n\n" + skill.read_text("references/rules.md")

skill = DirectorySkill("/skills/finance-analysis")
resources = skill.list_resources()
template = skill.read_text("assets/template.json")
instructions = build_instructions(skill)
# 在自定义 Input Mapping/Operator 构建 LLMRequest；不需要绑定任何 FileTools。
```

### 3.2 ReAct/Coding Agent

```python
from autoagent.agent.skills import discover_skills, render_skill_catalog

skills = discover_skills(["/project/skills", "/user/skills"])
catalog = render_skill_catalog(skills)
# 由调用者将 catalog 组合到自己的 Prompt；
# 模型通过 FileTools 读取 location 指向的 SKILL.md/其他资源，
# 通过 CommandTools 执行明确选中的脚本。Skills SDK 不调用这些工具。
```

### 3.3 扩展来源

外部自定义类只需实现 Skill Protocol，render_skill_catalog 和 build_instructions 等通用 Python 函数不依赖 DirectorySkill。当前不实现 HTTP Skill，不强制未来 HTTP 资源具有本地路径；若使用模型工具读取远程资源，由外部提供适当能力，不能假定 FileTools 可读取 URL。

## 4. 依赖、测试及交付

新增可选 skills extra，PyYAML>=6,<7，按实际安装锁定 uv.lock；保持根 agent 与 skills 模块懒加载，基础包无 extra 可导入使用其他能力，实际 YAML 解析缺依赖提示安装 autoagent-agent[skills]。不新增无关依赖、不把 PyYAML 变为必装。仅新增 skills 模块及包内测试/独立示例，允许增量修改 Agent pyproject.toml、uv.lock、现有 CI；不修改已验收公共契约、Core 或 Host。按 AD-013 独立验证，无临时 Core Workflow。

测试至少覆盖：
- 标准 YAML、BOM/CRLF/正文保留、可选与扩展字段、宽松名称/目录规则、错误 YAML/重复键/缺失字段、禁止任意对象构造、依赖缺失提示与基础包导入。
- 单个 DirectorySkill、多个 root 发现、稳定排序、重复目录/同名冲突、无效候选/不存在 root、默认抛错及回调继续、空集合、无默认路径扫描。
- read/read_text/read_bytes、嵌套及隐藏资源、二进制原样、主文档显式读取、目录/不存在路径错误、live 正文/资源变化、内部链接/外部链接、相对路径归属及 Windows 盘符/UNC 等实际适用边界。不用虚构安全沙箱；平台不支持创建符号链接时窄范围说明。
- Catalog XML 转义、顺序、空集合、只读取元数据/location，使用一个极小非目录 Skill 测试替身验证 Protocol 的通用组合，不开发 HTTP 实现。不要求运行时强制类型校验。
- 独立 examples/skills.py（如命名遮蔽依赖则改名）使用临时真实目录演示 discovery、catalog、Python 直接读取，不要求 LLM/网络/工作流。

既有 .github/workflows/sdk-cross-platform.yml 增量验证 Linux/macOS/Windows Python 3.12 的 skills extra 测试及示例，保留基础无 extra、MCP 专项及已有例子/Core 测试；隔离 Agent 带/不带 extra、全仓带 MCP 和 Skills extra（确保不是因缺可选依赖跳过测试）、ruff check/format、build、wheel/sdist extra 元数据。记录实际 Run/Job/通过数及未验证项；不以跳过测试解决独立问题。无必要为普通目录访问建立性能基准系统。

提交中文 docs/reports/REPORT-PHASE6-SKILLS.md，记录实际公开 API、V2 复用/删除部分、代码与依赖、测试、三平台证据和限制。提交 agent-rebuild；不修改正式设计、需求、决策、路线图、审查、AGENTS.md，不自行验收或合 main。

## 5. V2 源码及标准参考

先阅读固定版本 [63a22a0 Skills](https://github.com/lilislight/AutoAgent/tree/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills)，复用成熟实现的适用部分，不复制旧 Source/Runner/Snapshot 架构：

| V2 源码 | 处理 |
| --- | --- |
| [models.py:17–34](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/models.py#L17-L34) | SkillMetadata 标准字段及 extensions，移除自动 invocation flag、非必要严格限制 |
| [parser.py:11–81](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/parser.py#L11-L81) | parse_skill UTF-8/YAML frontmatter/SafeLoader、映射与异常；保留正文、宽松加载，删除独立限制体系/目录名强制匹配 |
| [skill.py:24–93](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/skill.py#L24-L93) | 元数据初始化和主文档读取思路；仅 DirectorySkill，无 Source、revision 或 snapshot |
| [skill.py:93–145](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/skill.py#L93-L145)、[sources.py:65–137](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/sources.py#L65-L137)、[files.py:13–45](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/files.py#L13-L45) | 目录遍历、相对路径/归属检查及读文件；优先 pathlib/标准 I/O，不复制分页、哈希、复杂句柄防护或额外限制 |
| [skillset.py:65–117](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/skillset.py#L65-L117) | 显式 roots、直接子目录、稳定排序、重复名称及错误处理，改普通函数和列表 |
| [rendering.py:21–26](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/skills/rendering.py#L21-L26) | Catalog 最小信息，改为含 location 的纯文本 XML，无 Message Role |
| runner.py、snapshot.py、operations.py、tools.py、其他 Source 类型 | 不移植 |

标准参考 [Agent Skills specification](https://agentskills.io/specification) 与 [client implementation guide](https://agentskills.io/client-implementation/adding-skills-support)，参考渐进式披露、name/description/location；[Pi skills.ts](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/skills.ts) 仅参考发现与 Catalog、普通文件工具组合。以本阶段契约为准，不照搬产品级默认目录、安装管理、扩展行为。参考无法访问时如实记录。
