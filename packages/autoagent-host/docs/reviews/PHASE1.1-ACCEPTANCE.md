# Host Phase 1.1 — Workflow Registry 正式验收

- 验收日期：2026-12-18。
- 状态：负责人已确认，正式验收通过。
- 分支：`host`。
- 重写实现：`8403f407f46dd21ad6076efae5bd6bd31e0c4a8b`。
- 修复实现：`7ae4e13dd15cefa9adec3281c470cd78e128cc2c`。
- 复验基线：`65cb6c3890b856954a1814f4724c3aeb738577cb`；复验记录提交 `9a4fc6de55fcc88dc52b38f988fde7307b45d189`。

## 验收依据与结论

依据 [PHASE1.1 重写要求](../requirements/PHASE1.1.md)、DESIGN §7及 HD-006/007/008/009，采用 [重写实施报告](../reports/REPORT-PHASE1.1-REWRITE.md) 和 [独立审查与复验](PHASE1.1-REWRITE-REVIEW.md) 的实际验证结果。

| 验收项 | 结论 |
| --- | --- |
| Workflow / WorkflowIR 注册、版本共存、重复报错、编译失败原子性、共享 IR 原生执行 | 通过 |
| 单份 Metadata、真实节点及 Loop/Group、轻量 Graph、Definition 与入口查询 | 通过 |
| 合同与入口 Schema、零参/null/普通/Map/Mapping 语义、完整递归引用 | 通过 |
| 未知注解和 Group 可选描述局部降级，严格 JSON 序列化 | 通过，P1/P2 已关闭 |
| 实现简洁性 | 通过，Host 生产代码共 651 行 |

## 独立测试结果

复验环境 CPython 3.12.16、Pydantic 2.14.4。使用 GitHub 固定提交快照，79 份已取得的跟踪文件均匹配 Git blob SHA。实际执行结果详见复验记录。

| 验证项 | 结果 |
| --- | --- |
| Host 测试（严格警告） | 22 passed |
| Host 隔离测试 | 22 passed |
| Workspace 全量测试 | 886 passed（864 Core + 22 Host） |
| 上轮 P1/P2 独立复现 | 通过 |
| Core / Host Lint | 通过 |
| Python 源码 Format | 70 份文件通过 |
| Host sdist 与 wheel Build | 通过 |
| 四份改动文件空白检查 | 通过 |

## 后续安排

Phase 1.1 已完成，可以结束开发并进入 Phase 1.2 的 Invocation、Task、Result 与执行控制功能设计。Codec、Storage、历史数据、完整 Registry 与 Host 生命周期的集成仍按 ROADMAP 后续阶段推进。验收记录提交至 `host` 分支。
