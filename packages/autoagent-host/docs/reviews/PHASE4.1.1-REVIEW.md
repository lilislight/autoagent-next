# Phase 4.1.1 实现审查

2026-12-31 · 审查提交 [496e958](https://github.com/lilislight/autoagent-next/commit/496e9585ae1b228b78eea90cfeebc1a021ae9d49)。对照 [需求](../requirements/PHASE4.1.1.md) 与 [实施报告](../reports/REPORT-PHASE4.1.1.md)。建议修正以下问题后复验，尚未正式验收。

## R1 · P2 合并列表重复扫描重叠的存储页

位置为 [host.py 第 523–607 行](https://github.com/lilislight/autoagent-next/blob/496e9585ae1b228b78eea90cfeebc1a021ae9d49/packages/autoagent-host/src/autoagent/host/host.py#L523-L607)。启用存储时，注册项通常也有历史。peek_storage 在和本地头项比较前跳过了所有已注册键。两边完全重叠时，取第一个本地项之前就会读到历史末尾。下一页只能从上次已返回键继续，再次扫描剩余历史。sc_checkpoints 还会临时保存所有读过的页尾。

复现使用现有测试辅助类 _ControllableStorage 包装 MemoryStorage。初始注册 w000 至 w099，启动后清空 calls，默认合并查询 limit=5，逐页传 next_cursor 到末页。实测首屏 20 次 list_workflows，20 页共 210 次。返回数据正确，但违反按需分页要求。现有 30 条纯历史的惰性测试未覆盖该分布。调用数来自内存后端计数，未测数据库耗时。

修复要求如下。

- 合并时只比较两路当前头项，键相等则一起消费并返回本地项，按需推进。仅历史筛选仍需排除全部当前键。仅当前筛选不读 Storage。避免为默认合并提前复制全部本地键和剩余摘要。
- 后端续页位置不能越过最后返回键。保留页间插入、过滤补页和稳定游标测试。无需修改 Storage 契约。
- 增加上述全重叠回归，第一页最多读取两页摘要，完整翻页读取次数随页数线性增长。另测长重叠前缀后夹有仅历史项，核对顺序、runnable、无重复及无遗漏。

## 核验范围

审阅 Host 与内部 Registry、导出和受影响测试。复用已有 uv 工作区，按审查提交同步变更的 Python 文件。在 Python 3.12.16 下复跑 Host 严格警告测试 88 通过，Agent 数据验证 2 通过，Core 测试 926 通过，Host Ruff 检查通过。标准 uv 隔离命令缺少离线 pydantic-core 包，另建 uv 虚拟环境，仅复制现有 Core、Host 的可编辑入口与测试所需依赖，使用 python -I 复跑 Host，88 通过。未复跑整个工作区或构建。本次仅审查，未修改实现。
