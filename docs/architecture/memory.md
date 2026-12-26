# 会话历史、滚动摘要与常驻备忘

工作台展示会话全文。模型每次调用只读取可见的备忘、当前会话的摘要和一段近期原文。记忆提供上下文，不能授权折扣、改变商业规则或决定采购价格。

| 数据 | 存储位置 | 写入时机 | 生命周期 |
|---|---|---|---|
| 对话原文 | `sessions.history` | 保存回复、确认或记录失败轮次 | 当前会话。折叠不删除原文 |
| 滚动摘要 | `sessions.summary`、`folded_through` | 后台折叠成功后一起更新 | 当前会话。新会话从空摘要开始 |
| 常驻备忘 | `memories` | 用户在备忘页维护 | 按合作关系和用户范围跨会话使用，可停用或删除 |

## 一次调用能看到哪些历史

[`prompt_turns`](../../backend/memory.py) 处理当前会话的一份快照。`folded_through` 是已经合并进摘要的消息数，`recent_start` 根据这份快照临时计算。下标按左闭右开解释。

```mermaid
flowchart LR
    A["0 到 folded_through 之前<br/>已折叠"] --> S["滚动摘要"]
    B["folded_through 到 recent_start 之前<br/>待折叠前缀"] -->|预算允许时保留| H["近期原文"]
    C["recent_start 到末尾<br/>受保护的原文"] --> H
    S --> P["模型输入"]
    H --> P
    M["可见常驻备忘"] --> P
```

- 从最后一条消息往前保留约 2000 token，形成受保护的原文尾部。最后一条即使单独超长也保留。
- 摘要之后的原文预算为 8000 token。超出时只从待折叠前缀的最早消息开始丢弃，不裁受保护的尾部。各调用方还可对单条文本另设长度上限。
- 裁剪仅影响本次输入。第一条保留的消息会加上「此前还有 N 条消息未显示」。若有关联 Run，`prompt.raw_clipped` 记录丢掉的消息数和估算 token 数。
- `estimate_tokens` 对汉字等按每字约一个 token、其他字符每四字约一个 token 粗估，每条消息另加 4 个角色 token。这是裁剪依据。实际计费和[Run 预算](runtime.md#模型路由与记账)读取用量账本。

**摘要、游标和原文必须来自同一次读取。** 如果读取旧摘要后，折叠刚好提交，又按新游标截取原文，中间那段就会消失。相反的顺序会造成重复。父任务本次认领使用同一个会话对象，下次认领再取新快照。

## 后台折叠

[`save_reply`](../../backend/orchestrator/speak.py) 在会话锁内重读会话，按 `run_id` 去重，调用 `record_history` 追加本轮消息。写入步骤收尾后，`schedule_fold` 再检查待折叠前缀。记录失败轮次和采购、合同、报表确认只追加历史，不单独调度折叠。

```mermaid
sequenceDiagram
    participant R as 保存回复
    participant DB as sessions
    participant Q as fold_session
    participant M as 摘要模型
    R->>DB: 写入 history
    R->>DB: 前缀达到阈值时尝试认领
    alt 认领成功
        R->>Q: 异步入队，回复无需等待模型
        Q->>DB: 校验认领并重读会话快照
        Q->>M: 旧摘要与本批原文
        M-->>Q: 完整四栏摘要
        Q->>DB: 游标匹配时更新摘要和游标
        Q->>Q: 剩余前缀仍足够时再申请下一批
    end
```

### 触发与分批

1. 待折叠前缀达到 2000 token 时，[`claim_session_fold`](../../backend/db/database/session.py) 用条件更新检查旧游标、已认领次数和 `fold_not_before`。只有成功者向 [Celery](../../backend/celery/tasks.py) 提交 `fold_session`。
2. 任务真正开工时，`hold_fold_window` 校验认领次数，只延长仍属于自己的窗口。任务重读会话并重新计算区间，不沿用排队前的下标。前缀已不足阈值时释放自己的认领。
3. 从旧游标向后取完整消息，一批约 8000 token，不能超过 `recent_start`。首条消息单独超出预算时只处理这一条，防止游标永远不前进。转录只取用户和助手正文，单条上限 8000 字，跳过 `(message)`、`(confirm)` 和 `(image)`。
4. 任务调用模型期间不占会话锁。`note_fold_result` 在数据库条件更新中复查旧游标，成功才一起写摘要、新游标和退避状态，不写 `history`。因此执行期间追加的新消息仍完整保留。
5. 如果同一快照的剩余前缀仍够一批，再次认领并入队。多批可以关联到同一条聊天 Run，共享其调用次数预算。

### 摘要内容与校验

提示词要求按「已定」「偏好与约束」「待办与未决」「对象」四栏重写，目标不超过 1000 字。未采纳的建议不能进入「已定」。价格、折扣、总额、起订量、数量和 SKU 应由业务代码重新获取。旧摘要和原文中的 `<summary>`、`<older>` 开闭标签会换成全角括号，避免与外层标记混淆。

| 返回或异常 | 如何写回 |
|---|---|
| 有效四栏摘要 | 保存新摘要并前移游标。超过 1500 字记日志 |
| 内容与旧摘要相同，或四栏全是「无」 | 保留原摘要，前移游标 |
| 本批只有占位符 | 不调模型，保留摘要，前移游标 |
| 非法 JSON、空摘要、超过 4000 字、栏目缺失或重复 | 剩余时间至少 10 秒时提示原因并纠正一次。仍不合格则退避，摘要和游标保持不变 |
| 超时、模型或数据库失败 | 记录失败并尝试设置退避，不回滚已经保存的回复 |
| 其他任务已推进游标 | 放弃过期写入，不覆盖对方的摘要和退避状态 |

### 时限、退避和用量

- 单次模型调用至多 20 秒，且不能越过从开工算起的 45 秒总时限。首次、路由回退、内容纠错合计最多三次厂商调用。Celery 软限 55 秒，硬限 65 秒。
- `fold_failures` 在认领时加一，成功或有效空操作时清零。`fold_not_before` 同时表示认领和退避窗口。初始窗口取 80 秒与本次退避的较大值，退避从 30 秒起逐次加倍，封顶 600 秒。第四次及以后连续认领会记录错误日志。
- 失败收尾同时验证旧游标和开工时的窗口值，不能缩短其他任务的认领。硬终止来不及收尾时，已写入的窗口继续有效。
- 工具步骤 `memory.fold` 和模型用量挂在触发它的聊天 Run 上，幂等键为 `memory.fold:{run_id}:{cursor}`。聊天已结束也可记录后续折叠。折叠豁免该 Run 累计 token 上限，仍受调用次数、组织日额度和路由输出预算约束。
- `orchestrator.history` 步骤的 `unfolded_tokens` 记录保存回复时未折叠原文的估算长度。排查上下文丢失时，结合这个数字、`prompt.raw_clipped` 和最近一次折叠结果区分裁剪、退避与写入冲突。

## 常驻备忘及可见范围

[备忘接口](../../backend/router/memory_router.py)使用 `X-User-Id` 选择用户，核对该用户与合作关系属于同一经销商。修改和删除还要求该条记录归当前用户所有。身份来源的限制见[运行时](runtime.md#账本与身份)。

| 操作 | 范围 |
|---|---|
| `GET /api/partnerships/{pid}/memories` | 列表只含本人启用和停用的备忘。`block` 预览按实际可见范围生成，不更新召回时间 |
| `POST /api/partnerships/{pid}/memories` | 写到当前用户名下，`source=user`。规范化空白后最多保存 1000 字 |
| `PATCH /api/memories/{id}` | 启用或停用自己的备忘 |
| `DELETE /api/memories/{id}` | 删除自己的备忘 |
| `recall`、`standing_block` | 必须传用户标识，只召回本人的有效记录和 `user_id IS NULL` 的共享记录。实际召回才更新 `last_recalled_at` |

备忘类型为 `preference`、`fact`、`instruction` 或 `event`。[召回查询](../../backend/db/database/memory.py)按 ID 从新到旧取最多 20 条。`memory_block` 按整条计入 1500 字上限，包括标题和换行。列表里看得到的旧记录可能因预算用尽而未进入模型输入。共享记录可来自历史数据，当前页面不能创建或修改这类记录。

## 各领域如何使用上下文

| 路径 | 使用方式 |
|---|---|
| [聊天编排](orchestrator.md) | PLAN 和 ANSWER 都用 `attach` 追加常驻备忘与摘要。PLAN 将近期消息每条截至 1500 字，ANSWER 使用消息列表 |
| [品牌查找](../../backend/brand_knowledge/answer.py) | 改写问题时带近期对话，按调用方规则跳过占位符，单条截至 500 字 |
| [采购](../../backend/po/turn.py) | `with_memory` 将备忘放入 `operating_context`，抽取可读摘要。定价、SKU、MOQ 和规则检查不靠记忆判定 |
| [查数](../../backend/text2sql/)和[报表](../../backend/orchestrator/report.py) | 按会话所属用户取备忘，结合摘要和近期对话理解问题，数据范围仍由业务代码限制 |

`summary_block` 只在拼提示词时压平换行，库内保留四栏原文。`record_history` 写回完整消息列表，调用方必须在会话锁内重读后追加，不能顺便把旧摘要和游标写回。失败轮次也在锁内重读，获取超时后记录日志并放弃。`hold_session` 不可重入，失败收尾应在退出原锁之后调用。

维护入口见[记忆实现](../../backend/memory.py)、[折叠任务入口](../../backend/services/fold_entry.py)、[备忘页面](../../frontend/src/pages/Memory.tsx)和[记忆回归](../../tests/test_memory.py)。
