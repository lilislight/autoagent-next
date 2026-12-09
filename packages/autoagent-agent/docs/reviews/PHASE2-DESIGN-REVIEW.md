# Phase 2 — Provider 设计评审与确认记录

审查对象：[PHASE2-PROVIDER-DRAFT.md](../requirements/PHASE2-PROVIDER-DRAFT.md)，草案提交 `035d56d`。2026-12-09 经其他 Agent 评审、Plan/Review Agent 复核及负责人确认，以下结论进入正式设计。本文保留评审结论，不是实施结果。

| 评审主题 | 评审及复核结论 | 确认结果 |
| --- | --- | --- |
| HTTPX + HTTP Provider + Adapter | 保留职责分离，无独立 Transport 层，无厂商 SDK | 采纳 |
| Phase 1 Models | 首批预计可用；实际协议 fixture 验证，不提前修改，也不宣称完全兼容 | 采纳 |
| Streaming 模式 | 由 ainvoke/astream 决定，request.streaming 仅为上层提示 | 采纳 |
| 流式拒答 | 累积后落终态 response.refusal，不新增 Delta kind | 采纳 |
| Provider Options | body-only 原生覆盖，通用配置先于连接专属，同级后者优先，浅层合并；允许覆盖 model/input/tools 等；最后由方法设置 stream | 采纳复核补充 |
| 认证及传输边界 | 与 body 独立，不通过参数黑名单实现隔离 | 采纳 |
| AssetSource | 移除草案中的解析注入钩子，调用前由外部准备 | 采纳 |
| 流式状态 | 单次调用独立；不强制 feed/finish Decoder 接口，可用 Async Generator | 采纳复核补充 |
| 异构扩展 | 请求描述支持 path、headers、query；SSE 提供 event 与 data | 采纳 |
| 首批协议 | Chat Completions、Responses、Embeddings；不宣称所有兼容厂商变体已支持 | 采纳 |

## 保留的风险与后续验证

- Native Data 的同协议回放、Chat 工具调用分组、Responses encrypted reasoning、拒答历史表示、Hosted Items、多模态工具结果及 Embedding 返回表示仍需协议 fixture 验证。
- 原生 Options 覆盖 model/input 等是有意的逃生口；实际请求可能不同于统一 Request，调用者承担其语义。连接配置及调用模式保持独立。
- 终态拒答方案暂时不提供拒答文本实时观测；后续确有需求再讨论扩展。
- 不预设完整厂商协议映射，不要求为潜在需求实现额外抽象或禁止合法行为。

正式要求见 [PHASE2.md](../requirements/PHASE2.md) 与 [DESIGN.md](../DESIGN.md) §5。草案保留为历史记录。本次确认的是设计与实施范围，不是 Phase 2 代码验收。
