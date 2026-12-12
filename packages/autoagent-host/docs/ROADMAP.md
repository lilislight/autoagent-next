# AutoAgent Host — 开发路线图

## 1. 当前状态

Host 独立开发分支 `host`，基于 main 提交 `227171c41b5fe71ef22320b78a3e7cc876987bb6`，Core 已验收。整体功能范围见 [DESIGN](DESIGN.md)，决策见 [DECISIONS](DECISIONS.md)。当前仅工程初始化；具体功能需求尚未确认，不授权实现。

| 里程碑 | 状态 |
| --- | --- |
| 工程初始化 | Package 骨架与总体设计已建立；uv.lock 生成、完整构建及本地 worktree 验证待完成 |
| Storage & Events | 优先详细设计；Memory、数据库、写入、驻存、查询及失败语义 |
| Registry | 待详细设计 |
| Invocation Management | 待详细设计 |
| Query & Lifecycle | 待详细设计 |
| 集成与性能验证 | 待规划 |

顺序为初步规划，正式阶段、需求与验收标准在具体设计确认后制定。不得据此直接启动功能实现。仅负责人确认后标记验收，遵守根 AGENTS.md。
