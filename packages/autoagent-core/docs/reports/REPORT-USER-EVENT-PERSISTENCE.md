# User Event 逐事件持久化声明实现报告

2026-12-30，`core-dev`，实施基线 `70ee160`。依据[专项需求](../requirements/USER-EVENT-PERSISTENCE.md)与 DEC-043。待 Review 和负责人验收。

## 行为与范围

- 在冻结的 UserEventSpec 与 UserEvent 末尾追加 `persist: bool = True`，原有位置和关键字调用保持有效，data 仍按原生引用传递，允许 None。
- 六个阶段共用原 Spec 校验与交付路径。读取标记后严格检查 bool 类型，再分配序号。非法值按现有 Spec 错误记录并隔离，不做真值转换，不交付、不占号。Mapper 返回 None、未启用 Handler 和 Handler 异常的处理规则不变。
- False 仍同步交付并计入恢复序号。仅修改 `user_events.py` 和 `_user_event_recording.py` 两个生产文件。未修改 RuntimeEvent、UserEventContext、Checkpoint 或存储逻辑。Host 后续负责按声明过滤历史，True 不保证已写入。
- 文档差异：DESIGN §12.3 首段仍有“Spec 不包含 persist 或存储策略”的旧表述。本次按同节后文、DEC-043 和专项需求实现，未改动设计文档，建议由 Plan Agent 清理旧句。

## 验证

真实 Stream 产生两个增量和完整结果。Handler 在下一次读取前同步收到增量，三条记录依次为 `(1, False)`、`(2, False)`、`(3, True)`。测试消费者按标记筛选后仅剩序号 3。另覆盖同名事件逐条切换、可保存的 chunk、临时非 chunk、非法标记、交付异常、关闭 Handler，及 Checkpoint 恢复后接续临时事件序号。

Linux x86_64、Python 3.12.16，仓库根目录使用 uv 执行。

| 项目 | 本地结果 |
| --- | --- |
| User Events、Logging Events、Stream、Checkpoint 定向测试 | 150 通过 |
| Core 全量，RuntimeWarning 视为错误 | 926 通过 |
| Workspace 全量 | 926 通过 |
| 隔离 Core，仅附加 pytest 和 pytest-asyncio | 921 通过，5 项因缺少可选 pydantic 跳过 |
| 隔离 Core，另附加 pydantic | 926 通过 |
| uv sync、全仓 Ruff lint 与 format、git diff --check、Core sdist 和 wheel 构建 | 通过 |

本次仅验证 Core 声明和交付契约，未运行 Host、数据库集成或独立性能基准。
