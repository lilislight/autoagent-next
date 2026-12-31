# Phase 4.1.1 R1 修复报告 — 合并列表重叠存储页分页性能

- **日期**：2026-12-31
- **分支**：`host`
- **审查依据**：`docs/reviews/PHASE4.1.1-REVIEW.md`（审查提交 `496e958`，基线 `54e672c`）

## 1. 问题根因

在提交 `496e958` 的 `Host.list_workflows` 默认合并路径（`runnable=None`）中：

1. `peek_storage` 在与本地注册流当前头项比较前，对所有存在于 `local_keys` 中的存储摘要项无条件跳过，导致本地与历史大量重叠（如全部本地注册项均已写入 `Storage`）时，第一页取第一个本地项前就会扫描完整段重叠存储页，且后续翻页从上次末项继续重复扫描剩余重叠历史（`w000..w099`、`limit=5` 下首屏触发 20 次 `storage.list_workflows`，20 页累计 210 次）。
2. 默认合并路径提前调用 `keys_snapshot()` 复制全部本地键、调用 `list_infos()` 复制全部剩余本地摘要，并用 `sc_checkpoints` 列表累计已读页尾游标。

## 2. 修复方案

1. **两路当前头项同步推进（[registry.py](../../src/autoagent/host/registry.py)、[host.py](../../src/autoagent/host/host.py)）**：
   - `_WorkflowRegistry` 提供零拷贝惰性生成器 `iter_infos(workflow_id=..., after_key=...)` 与 O(1) `has_key(key)`，不再在 `list_workflows` 中提前复制本地键集合或剩余摘要切片。
   - `runnable=None` 时，`peek_storage` 不再预先跳过本地已注册键，而是只比较本地流当前头项 `l_head` 与存储流当前头项 `s_head`：
     - `l_head < s_head`：输出本地项并仅推进 `l_head`；
     - `l_head == s_head`：输出本地项（`runnable=True`）并**同时推进两路头项**；
     - `s_head < l_head`：输出仅历史项（`runnable=False`）并推进存储流。
   - `runnable=True` 继续完全不访问 `Storage`；`runnable=False` 继续通过 `has_key` 排除全部本地注册键并按需补页。
2. **O(1) 安全后端续页游标**：
   - 移除 `sc_checkpoints` 列表。当合并输出达到 `limit` 时，若当前存储缓冲页尚未消费完（`s_idx < len(s_buf)`），保存请求该页时使用的 `s_page_req_cursor`；若刚好消费完（`s_idx == len(s_buf)`），保存 `next_sc`。随后仅在 `l_head is None` 时才向存储流试探是否存在后续项以确定 `has_more`，确保保存的后端游标永不越过本页最后返回键，同时保持前插与区间新增不漏不重。

## 3. 回归测试与实测对比

在 [test_host_workflows_phase4_1_1.py](../../../tests/test_host_workflows_phase4_1_1.py) 新增 `test_r1_overlapping_local_and_storage_pagination_is_linear`：

- **全重叠 100 项（`w000..w099`，`limit=5`，20 页）**：
  - 修复前：首屏 `20` 次 `storage.list_workflows`，20 页累计 `210` 次；
  - 修复后：首屏 `1` 次 `storage.list_workflows`，20 页累计 `20` 次（严格 $O(\text{pages})$ 线性读取），且通过 monkeypatch 断言全程零次调用 `keys_snapshot`。
- **长重叠前缀 + 仅历史区间 + 重叠/仅本地尾部（70 项，`limit=5`，14 页）**：首屏 `<= 2` 次读取，全程 `<= 15` 次读取，顺序、`runnable`、无重复与无遗漏全部符合契约。

## 4. 验证结果

- `uv run --locked pytest -W error packages/autoagent-host/tests`：**89 passed**
- `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests`：**89 passed**
- `uv run ruff check packages/autoagent-host` & `uv run ruff format --check packages/autoagent-host`：**通过**
