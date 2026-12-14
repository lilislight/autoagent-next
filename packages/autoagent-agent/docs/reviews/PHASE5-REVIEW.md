# Phase 5 — MCP Integration 实现审查

- 日期：2026-12-14；分支 agent-rebuild。
- 审查提交 `32468036a06351eef7576afe6d2304ab2fb67306`；真实代码及 CI 基线 `6e4227a1fc37dc50dbaa8c6c04823dab8ddaf40f`。两提交之间仅新增实现报告。
- 对照 [PHASE5.md](../requirements/PHASE5.md)、DESIGN §6/9、AD-013/015/016、V2 固定源码及现有 Tool/Models。
- **状态：负责人确认独立验收（2026-12-14）；见 [最终验收](PHASE5-ACCEPTANCE.md)。**

## 1. 架构与验证

新增 tools.py 217 行、_content.py 186 行、导出 5 行，共 408 行。仅 MCPTool、load_mcp_tools 及必要私有转换函数。直接借用官方 Client，离线 JSON Schema、现有 Tool Protocol/Policy、分页、调用与结果转换均保持原设计；没有 Client/Transport/Registry/重连/自动 Retry/Host/Core 包装，没有修改已验收生产模块或基础依赖。pyproject 可选 extra 与设计一致，报告锁定 mcp 2.3.0、jsonschema 4.26.0、referencing 0.37.0。

Review Agent 直接读取 [Run 49269686299](https://github.com/lilislight/autoagent-next/actions/runs/49269686299) 三平台 Job 及原始日志。Linux/macOS/Windows 各基础 Agent 85 passed, 6 skipped（5 项缺 extra、1 项平台专属），安装 extra 后 MCP 6 passed，三个真实传输及独立示例通过。Linux 隔离基础 85/6、带 extra 90/1、全仓 916 passed, 1 skipped；lint/format/build 步骤成功。Linux/macOS Core 826 passed，Windows 825 passed, 1 failed，仍为 test_subworkflow.py:784 elapsed_ns=0。依 AD-015，既有独立 Core 问题不阻塞 MCP 组件验收；不得掩盖 SDK 整体失败。

Job： [Linux](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430267) / [macOS](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584429675) / [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49269686299/job/151584430492)。

## 2. 必须修复的局部问题

### F1（中）：指数溢出产生的非有限浮点数绕过本地参数校验

tools.py:48–49、145–166。parse_constant 只处理字面 NaN/Infinity/-Infinity，合法 JSON 数字词法 1e400 / -1e400 被 Python 默认 parse_float 解析为正负 inf，绕过该回调。若 Schema 允许 number 或额外字段，jsonschema 可接受 inf。于是 parse_arguments 返回非法非有限值，Policy 可能收到 inf，ainvoke 进入远端调用路径（官方 SDK 后续可能拒绝序列化，但不能代替本地校验）。

本地独立最小复现：json.loads('{"x":1e400}', parse_constant=reject) 返回 {'x': inf}；jsonschema 对 {"type":"object","properties":{"x":{"type":"number"}}} 校验无错误。此违反 PHASE5 §3.1 明确的有限数值与未验证不得调用约定。

最小修复：使用有限 float 的 parse_float 回调或对解码后浮点数检查 math.isfinite；不限制正常整数范围、不引入 Decimal 转换/自定义 JSON 引擎。补充正负指数溢出、嵌套数组/对象、正常有限科学计数法及零远端调用回归，覆盖 parse_arguments 和 ainvoke，保持 Policy 行为。

### F2（中）：JSON Schema 验证内部普通异常可逃出 Tool.ainvoke

tools.py:154–175。当前只将 Unresolvable 转 ValueError，ainvoke 参数阶段仅捕获 JSONDecodeError/ValueError。合法 schema 结构检查不保证运行期校验无异常；例如 {"type":"object","properties":{"x":{"$ref":"#/$defs/loop"}},"$defs":{"loop":{"$ref":"#/$defs/loop"}}} 可通过 check_schema，但对 {"x":1} 校验会触发 RecursionError。独立本地 jsonschema 最小实验已确认类似自引用 schema 的 iter_errors 触发 RecursionError。此时 ainvoke 直接抛出而非按 PHASE5 §3.2 返回可读 is_error=True。

最小修复：在参数校验/调用边界一致处理普通 Exception，区分 Schema 无法完成验证与参数不匹配；parse_arguments 保持明确异常供 Policy 调用者处理；ainvoke 返回带原 call_id/name 的错误且不远端调用。不要捕获 BaseException/吞取消，不禁止所有递归 Schema（正常递归结构是合法用法），不自建 Schema 安全引擎。补充通过 check_schema 但验证异常的回归及正常本地递归 $ref 成功用例。

### F3（低到中）：嵌入资源 native 合并覆盖合法元信息

_content.py:60–71、79–89、93–95。embedded resource 的外层 content block 与内层 resource 可各自有 _meta；当前 res_native/media_native.update(block_extra) 将外层同名键覆盖内层（例如两层不同 _meta），丢失来源信息。保留两层原生信息而不重复文本/blob 即可。可保持已有 native["uri"] 等字段，将冲突或外层信息单独嵌套，或选择简单明确的不冲突结构；仅调整 MCP native 的私有映射，不增加公共 DTO/修改 Models。补两层不同元信息回归。无需追求保存一切未知协议字段。

## 3. 报告准确性及非阻塞事项

- 实现报告 §2 写成 Draft202012Validator 固定类型、V2 _build_validator/_resolve_name、TextPart/BlobPart(InlineBytesSource)、空成功返回空字符串以及非法 base64 已验证，与实际源码不符。实际为 validator_for、当前 Text/Image/Audio/VideoContent、空成功 content=[]；测试最后只覆盖未知块，未见非法 base64 回归。请纠正报告，按实际源码列出 V2 函数（V2 tools.py _no_remote_schema/MCPTool，content.py mcp_content/_resource），不要将不存在的函数或旧 DTO 记为实际复用。核对锁定官方 mcp 2.3.0 类型是否已经验证 base64；若已经验证，引用实际证据/测试即可，不重复解码大块数据；若未验证且非法数据被当作有效成功内容，则补最小转换校验或明确按已有 Models/SDK 的原始字节契约报告限制并供 Review 判断。不要添加图片/音频格式探测或 MIME 内容识别框架。
- _raw_dict(result) 已产生一次 SDK JSON dump，再逐块对 dict deepcopy；可直接借用该私有临时字典并以新 dict 组装 native，避免不必要的重复深拷贝。无性能退化实测证据，不要求单独优化或改写内容转换。
- 无公网/TLS/OAuth 实测符合薄适配层范围；不要求额外管理功能。报告中的 uv.lock/本地构建元数据验证为实现方证据。Review 独立核查实际源码、CI 与本地标准 JSON/jsonschema 最小复现；未独立安装完整 MCP 2.3.0 或重跑整个仓库/三平台测试，不宣称已复现完整 MCP 调用。官方 2.3.0 类型定义的精确 tag 路径本轮未能读取，不能直接断言官方未验证 base64。

## 4. 交付

只修复 F1–F3 及报告准确性，保留原架构、公开契约、可选依赖、连接所有权与原有功能。不新建 SDK 层、不新增无关规则/参数限制，不修改 Core 或已验收 Models/Tools/Providers。补包内针对性回归，运行无 extra/带 extra Agent 测试与隔离验证、Linux 全仓、lint/format、build、独立示例及现有三平台 CI；记录实际提交/Run/Job、通过数与独立 Core 问题。更新 REPORT-PHASE5-MCP.md，提交 agent-rebuild，等待复审，不自行验收、不合 main、不改正式需求/设计/路线图/决策。

## 5. 修复后复审（2026-12-14）

复审基线 `a6f6abb7369f74e89330d87a0a061c1c73530928`，实际生产/测试基线 `81bea5cf7825f501d2b5725234019dff7f1091a8`。两者仅实现报告差异。相对前次审查只修改 tools.py、_content.py、test_mcp_tools.py 和实现报告；生产源码 454 行（235+214+5），净增 46 行，无新增依赖、公共契约、连接管理架构或 Core 改动。

| 问题 | 复审结论 |
| --- | --- |
| F1 指数溢出 | 通过。tools.py:49–53、153–158，parse_float 使用 math.isfinite；回归覆盖正负指数溢出、嵌套结构、Policy 未收到非法数据、零远端调用、有限科学计数法和大整数。 |
| F2 校验异常 | 通过。tools.py:163–193 将验证运行期普通异常与参数不匹配区分，ainvoke 返回 is_error 并保留 call_id/name；不捕获 BaseException。回归验证死循环引用产生 RecursionError 的原因链及合法树形递归 Schema 正常通过/非法树失败。 |
| F3 资源元信息 | 通过。_content.py:52–66、89–121，内层放 native["resource"]，外层保留独立 meta/annotations，文本及媒体数据不重复，其他二进制保留原 blob。测试覆盖文本、图片、PDF 内外层同名 _meta。 |
| Base64/重复拷贝 | 通过。官方 2.3.0 模型允许非法 base64 字符串的事实由构造实际 SDK 对象的回归及三平台测试间接验证；新增 ASCII 字符、长度和填充检查，不解码分配大字节缓冲，不验证具体媒体文件格式；去除逐块重复 deepcopy。 |
| 报告 | 已核正 V2 函数引用、validator_for、实际 Content 类型、空成功 content=[] 及 Base64 证据。 |

## 6. 修复后 CI 与结论

Review Agent 直接读取 [Run 49275269400](https://github.com/lilislight/autoagent-next/actions/runs/49275269400) Job 状态与原始日志：

| 平台 | Agent 基础 | MCP extra 专项 | 六个独立示例 | Core |
| --- | --- | --- | --- | --- |
| [Linux](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603662244) | 85 passed, 7 skipped | 7 passed | 通过 | 826 passed |
| [macOS](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603661700) | 85 passed, 7 skipped | 7 passed | 通过 | 826 passed |
| [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49275269400/job/151603662344) | 85 passed, 7 skipped | 7 passed | 通过 | 824 passed, 2 failed |

基础测试跳过六项可选 MCP 测试和一项平台专属测试；带 extra 时专项测试全部执行，无 MCP skip。Linux 无 extra 隔离 85/7、带 extra 隔离 91/1、全仓 917 passed, 1 skipped，lint、Python format、sdist/wheel 构建步骤通过。Windows Core 仍为既有 test_stream.py:292（超时后 finish）及 test_subworkflow.py:784（elapsed_ns=0），非本轮 MCP 变更引入；按 AD-015 组件独立验收，不宣称 SDK 全平台通过。公网 MCP/TLS/交互式 OAuth 与大规模性能未单独测试，符合当前范围；本轮未独立安装 SDK 或本地重跑全仓，证据来自实际源码、回归与 CI 日志，wheel 元数据核对来自实现报告。

结论：前次审查阻塞项全部解决，保持薄适配层，无需继续改生产代码。建议负责人确认 Phase 5 独立验收后推进 Phase 6 Skills。此次仅更新审查记录，不修改正式需求/验收状态、不合 main。
