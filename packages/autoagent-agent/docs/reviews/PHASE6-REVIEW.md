# Phase 6 — Skills 实现审查

- 日期：2026-12-14；分支 agent-rebuild。
- 审查提交 `2661cf1681ad01280b0fb86afde3abbd9f7bc560`；实际生产实现 `372738467bd745a4a5b0e54bd515a18a628ef4cc`；CI 基线 `a08920232fbab807f983f9cd197d7428477ab635`。CI 基线至审查提交仅新增报告。
- 依据 [PHASE6.md](../requirements/PHASE6.md)、DESIGN §10、AD-013/015/017、[实现报告](../reports/REPORT-PHASE6-SKILLS.md)。
- **结论：负责人确认独立验收（2026-12-14）；见 [最终验收](PHASE6-ACCEPTANCE.md)。**

## 1. 架构与实现

实际公开五个对象符合契约。Skill Protocol 结构化且 location 不限本地 Path，DirectorySkill 独立同步资源访问，非目录测试替身验证通用组合。metadata 构造期解析，正文/资源实时读取，宽松名称规则及扩展字段保留；无默认目录扫描、隐式权限、LLM Tool、Source/Runner/Snapshot/Registry、Core/Provider/Host 耦合。仅新增 PyYAML optional skills extra，基础包可导入，不修改已验收生产模块。生产四文件 428 物理行（225+114+73+16），不设 LOC 门槛，不要求重新设计；V2 核对规模 1808 行。

## 2. 局部问题

### F1（中）：PyYAML 构造异常未归一化，导致 discovery on_error 无法跳过错误 Skill

_parser.py:90–97 捕获 YAMLError、ValueError、OverflowError、RecursionError，但 PyYAML 对错误显式标签的标量还可能抛出 KeyError 或 IndexError。skill.py:187–190 discovery 仅处理 OSError/ValueError；因此此类错误输入直接终止整个扫描，即使调用者提供 on_error。与 PHASE6 §2.3/2.4 错误 YAML 应明确报告位置、回调继续不符。

独立最小复现（Review 环境 Python 3.13.5、PyYAML 6.0.3；项目锁定 6.0.4，需在实际版本复现）：yaml.safe_load('x: !!bool maybe') -> KeyError('maybe')；yaml.safe_load('x: !!int ""') 与 'x: !!float ""' -> IndexError。现有 _Loader 仅额外处理 timestamp/flatten_mapping，不覆盖这些构造器。测试已有非法 timestamp，但缺少这些输入。

最小修复：在 YAML 解析边界对实际可由输入触发的构造异常做明确归一化，附 SKILL.md 位置并保留 cause。不要在 discovery 层吞掉一切 Exception、缺依赖或回调异常，不新增自定义 YAML 解析器，不禁止合法标签/alias/merge。补 DirectorySkill 及 discover_skills(on_error=...) 回归，坏 Skill 后有效 Skill 仍能发现；以锁定版本实际结果为准。

### F2（低）：Skill 根目录变成外部链接后，list 与 read 语义不一致

skill.py:96–131。构造时保存 resolve 后的根目录；list_resources 直接 scandir(self._directory)，只检查遍历中遇到的链接，未检查起始目录本身。若调用者在两次调用之间将原目录移动，并在原位置创建指向其他目录的链接，则 list_resources 会枚举其他目录的普通文件名，而 read_bytes（30–43、133–135）根据解析后归属拒绝相同路径。此不是并发 TOCTOU 讨论，而是明确的先后操作下资源清单与读取不一致。Review 用临时目录、rename、symlink、scandir 与相同 is_relative_to 判定独立验证了基本路径行为；未执行完整项目测试。

最小修复：让 list_resources 的根路径处理与 read 的归属语义一致，例如开始遍历前确认当前解析根仍与既有根路径一致，若根变为外部链接则明确错误。保持普通目录替换/正常正文和资源更新的 live 语义；不引入 inode/identity 跟踪、snapshot、版本锁、额外逐文件复制或安全沙箱。补非并发根链接替换回归，合法原始目录链接构造及内部资源链接仍支持。若实际平台有等价简化处理，按既有契约实现即可。

## 3. 三平台验证与 Core 独立事项

Review 直接读取 [Run 49313620386](https://github.com/lilislight/autoagent-next/actions/runs/49313620386) 的最终 Job 状态及各次原始日志。最终矩阵成功：
- [Linux](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151740226562)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151740228376)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151740224105)：Agent base 89 passed/39 skipped，MCP 7 passed、Skills 36 passed（含真实链接）、Core 845 passed；七个独立示例成功。
- Linux 隔离 base 89/39、MCP 95/33、Skills 121/7；全仓 base 934/39，两个 extra 972 passed/1 skipped；lint/format/build、wheel/sdist PyYAML extra 元数据均有实际日志证据。
- Windows 同一运行的 [首次 Job 151737535524](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151737535524) 和 [第二次 Job 151738852932](https://github.com/lilislight/autoagent-next/actions/runs/49313620386/job/151738852932) 都是 Agent/MCP/Skills 全通过，Core 844 passed/1 failed。失败 test_sync_and_async_stream_parity_with_a_chunk_mapper[timeout-timeout-async]，预期 failed 实际 completed。最终重跑 845 passed 不表示根因已解决；合入的 Core timing correctness 不应据此宣称完全解决所有 Windows 超时问题。由 Core 负责人独立分析，不预判测试还是 Runtime 问题，不阻塞 Skills 独立验收，不用重跑/skip 代替根因处理。Skills 修改不得涉及 Core。
- Review 未安装项目锁定 PyYAML 6.0.4 或本地重跑全仓，独立最小复现的环境与项目版本不同，完整结果由实际 CI 日志支持。

## 4. 交付

仅针对 F1/F2 修复与回归，保留接口、live 语义、原有合法路径/YAML 用法、可选依赖与架构。不做性能框架、全量重构、额外限制。更新实现报告、运行带/不带 extra、隔离、全仓、lint/format/build、七示例及三平台 CI；记录真实失败与重跑历史。提交 agent-rebuild 等待复审，不改正式设计/需求/路线图/决策，不自行验收、不合 main。

## 5. 修复后复审（2026-12-14）

复审提交 `8743d53b7021f942fdf422bb7a2bb488be314fc8`；实际生产与测试基线 `a388abbb9a4aada8f3013c9bb827e25fa5786734`，两者仅报告差异。相对上次审查只修改 _parser.py、skill.py、test_skills.py 和实现报告。生产代码净增 5 行，共 433 行（115+229+73+16），公开接口、依赖和既有模块不变。

- F1 通过：_parser.py:90–98 在 yaml.load 边界增加 KeyError/IndexError 捕获并转 ValueError，保留文件位置与 cause；无全局捕获或额外 YAML 限制。test_skills.py:393–427 参数化三种非法显式标签，直接构造、默认 discovery、on_error 继续发现及合法显式标签均验证。既有 alias/merge 回归继续通过；锁定 PyYAML 6.0.4 的实际异常由测试及 CI 验证。
- F2 通过：skill.py:96–101 仅在遍历前重解析根路径并比较；不新增目录身份、快照、版本锁。test_skills.py:378–391 验证根目录被外部链接替换后 read/list 均拒绝，保留正常目录替换与实时读取、内部链接、原始目录链接构造。仍不承诺并发 TOCTOU 隔离。

## 6. 修复后验证及结论

Review 直接核对 [Run 49319764080](https://github.com/lilislight/autoagent-next/actions/runs/49319764080) 三平台实际 Job 状态与原始日志，全部成功：

| 平台 | Agent base | MCP | Skills | Core | 独立示例 |
| --- | --- | --- | --- | --- | --- |
| [Linux](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759453292) | 89 passed, 43 skipped | 7 passed | 40 passed | 845 passed | 7 通过 |
| [macOS](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759452588) | 89 passed, 43 skipped | 7 passed | 40 passed | 845 passed | 7 通过 |
| [Windows](https://github.com/lilislight/autoagent-next/actions/runs/49319764080/job/151759453267) | 89 passed, 43 skipped | 7 passed | 40 passed | 845 passed | 7 通过 |

Linux 隔离 base 89/43、MCP 95/37、Skills 125/7；全仓 base 934/43、双 extra 976 passed, 1 skipped；lint、118 个 Python 文件 format、wheel/sdist 构建、PyYAML optional extra 元数据检查均通过。Skills 专项无 skip，四项新增回归均实际执行。初次 push Run 49319043687 的 macOS 排队后取消，另行同提交触发的完整矩阵通过（见实现报告及 Job 状态）。历史 Windows Core 间歇性超时仍由 Core 负责人独立处理，此轮全绿并非根因修复证据。Review 本轮核对实际源码、回归及 CI 日志，未独立安装锁定依赖或重跑全仓；保留原有资源访问边界、无专门性能压测。

**复审结论：此前 F1、F2 均已解决，保持最小 Skill Protocol/DirectorySkill 架构，无新增验收阻塞项；建议负责人确认 Phase 6 独立验收后进入 Phase 7 Context Engineering。** 本次仅更新审查记录，不修改正式需求/状态、不合 main。
