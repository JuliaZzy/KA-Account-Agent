# 记忆：上下文总览

## 目录

0. 三条原则与全景图
1. 两种记忆速查
2. 会话 transcript：存什么、模型看什么
3. 滚动摘要（fold）
4. 常驻备忘（standing memory）
5. 拼进 system prompt
6. 与采购 / 规则的分工
7. 常量与边界
8. 代码位置
9. 与 [run.md](run.md)、[chat-flow.md](chat-flow.md) 的分工
10. 按这个顺序改代码

---

## 0. 三条原则与全景图

1. **全文入库，提示词看裁剪**：`sessions.history` 完整保留，工作台全展示；模型只看到「备忘 + 滚动摘要 + 未折叠原文尾巴」。
2. **两类记忆，寿命不同**：`memories` 表跨会话；`summary` / `folded_through` 只属于当前会话。
3. **只作背景**：备忘和摘要不能放宽规则、不能改价格、不能授权折扣（文案写进 block 头）。

```mermaid
flowchart TD
    subgraph persist["持久层"]
        H["sessions.history<br/>全文 JSON"]
        FT["folded_through + summary<br/>本会话滚动摘要"]
        M["memories 表<br/>partnership 常驻备忘"]
    end
    subgraph prompt["一次模型调用的上下文"]
        SB["standing_block<br/>recall ≤20 条"]
        SUM["summary_block"]
        RAW["prompt_turns<br/>从 folded_through 起的原文"]
    end
    M --> SB
    FT --> SUM
    H --> RAW
    SB --> SYS["attach / prompt_context → system"]
    SUM --> SYS
    RAW --> MSG["messages 列表"]
    H -->|"record_history<br/>只写全文"| H
    H -->|"save_reply 入队<br/>前缀 ≥2000，不挡回复"| FOLD["fold_session 任务<br/>整段截止 45 秒"]
    FOLD --> FT
```

---

## 1. 两种记忆速查

| 维度 | 常驻备忘（standing） | 滚动摘要（session fold） |
|---|---|---|
| 存储 | `memories` 表 | `sessions.summary` + `folded_through` |
| 谁写 | 备忘页 HTTP；`remember()` | `save_reply` 够预算后入队 `fold_session`，任务里 `fold_older_async` 一次模型调用 |
| 寿命 | 跨会话，可停用/删除 | 随会话，换会话即无 |
| 可见性 | 按 `user_id` 隔离同事笔记 | 仅该 `session_id` |
| 进 prompt | `memory_block` / `standing_block` | `summary_block` |
| 进 PO 代码检查 | **否**（只在 `operating_context`） | **否** |
| Run 轨迹 | — | 记 `tool: memory.fold`，幂等键 `memory.fold:{run_id}:{cursor}` |

---

## 2. 会话 transcript：存什么、模型看什么

| 对象 | 含义 |
|---|---|
| `history` | 全量消息；折叠**不删**行，只改游标 |
| `folded_through` | `history` 下标：此索引之前已并入 `summary` |
| `summary` | 滚动摘要正文。库里保留换行；`summary_block` 拼 prompt 时才压成一行 |
| `fold_failures` | 连续没被成功清零的尝试次数。列名仍是 failures，下一次改表时再改名。`claim_session_fold` 的条件更新里加一，成功或空操作后清零 |
| `fold_not_before` | 此时间之前不再入队。认领窗口和失败退避都写这一列，没有单独的 claim 列 |
| `recent_start` | history 里的一个下标，不入库。从最后一条往前加，加到约 2000 token 就停。这个下标到结尾的消息始终以原文进 prompt。它和 `folded_through` 之间的那段才可以折进摘要 |
| `prompt_turns` | 同一次读到的 `history[folded_through:]`。超过 **8000** token 时只丢掉较旧的前缀，`recent_start` 之后的尾部不裁。裁掉时在原文开头加一行「此前还有 N 条消息未显示」 |
| 待折叠区间 | `[folded_through, recent_start)`。一次任务最多折其中 **8000** token，终点是区间内最后一个完整消息，且不超过 `recent_start` |
| 前缀 token | 待折叠区间里每条消息的 token 加总，不入库。算两次，看的不是同一份 history。`save_reply` 写完本轮消息后算一次，只决定要不要入队。Celery 任务开工时重新读 history 再算一次，这次的区间才送给模型，区间终点才写成新游标 |

```mermaid
flowchart LR
    subgraph history["history 数组（下标）"]
        A["0 … folded_through-1<br/>已在 summary 里"]
        B["folded_through … recent_start-1<br/>未折叠前缀（仍进 prompt）"]
        C["recent_start … end<br/>约 2000 token 原文尾"]
    end
    A -.->|不再逐条进 messages| S["summary_block"]
    B --> P["prompt_turns"]
    C --> P
```

| 占位内容 | 是否进入 fold 转录 | 是否常见进 prompt |
|---|---|---|
| 正常 user / assistant 正文 | ✅ | ✅ |
| `(message)` / `(confirm)` / `(image)` | ❌ `_SKIP` | 视场景 |
| 单条正文 | fold 时单条 ≤8000 字 | extract 等另有上限 |

---

## 3. 滚动摘要（fold）

### 3.1 触发与时机

没有单独的 token 计数器。`record_history` 只把全文写入 `sessions.history`（以及调用方附带的标题等字段）。

真正算前缀的是 `speak.save_reply`：父 run 写出用户可见回复的时候。正常一轮在 `execute_parent` 结束、run 不是在等用户或等子任务时；额度用尽但仍有子任务结果时，`_close_over_quota` 走同一条。history 写完并且 `orchestrator.history` 步骤收口之后，才决定要不要入队折叠。入队用 `fold_session.delay`，在任务执行前就返回，回复不等模型。

| 条件 | 行为 |
|---|---|
| 前缀 ≥ **FOLD_TOKENS（2000）**，且 `fold_not_before` 已过 | `claim_session_fold` 一条条件更新：`WHERE fold_not_before IS NULL OR fold_not_before <= now`，没有返回行就不入队。次数加一，窗口设为 `now + max(80 秒, backoff(加一后的次数))`。加一前次数已经 ≥ 3（加一后 ≥ 4）时打 error 日志。两个并发的 `save_reply` 只有一个认领成功 |
| 前缀未达 2000，或仍在退避窗口里 | 不入队。游标和摘要不动 |
| `fold_session` 任务 | 自己开一次事件循环，用 `qwen_client()`。开工时记下 `deadline = start + 45 秒`，首次调用、路由回退、纠错重试都从这一份预算扣。每次调用的超时是 `min(20 秒, 剩余时间)`。开工只把 `fold_not_before` 延到 `max(当前值, 现在 + 硬限 + 余量)`，不缩短认领窗口，也不再改 `fold_failures`。思考关闭。`max_retries=0`。Celery 软限 55 秒，硬限 65 秒，认领窗口 80 秒 |
| 路由回退 | Qwen 快速报错，或单次用满 20 秒但 deadline 还有剩余时，落到 DeepSeek。这是路由内部的下一次调用，不是纠错重试。deadline 用尽则没有回退 |
| 折叠失败（模型错误、写库失败、deadline 用尽） | 不抛回聊天那一轮。记日志；能写轨迹就写一条失败的 `memory.fold`。失败收尾用条件更新写退避：`fold_not_before` 仍等于自己开工时写下的值才写 `now + backoff(次数)`，对不上就不动，避免缩短另一个已经在跑的认领。deadline 用尽后不再发起调用 |
| 校验失败（空摘要、超过 4000 字、四栏缺一） | 剩余时间不少于 10 秒时，同一次任务再叫一次，提示里写明上次的问题。剩余不足 10 秒，或第二次仍失败，才记失败。纠错是任务自己的第二次调用，和路由回退分开 |
| 四栏全是「无」 | 不写入这份骨架，已有摘要保持原样，游标前移。不纠错，不记失败 |
| 退避 | 认领时窗口已经是 `max(80 秒, backoff(次数))`。次数 1、2 时 backoff 是 30 秒、60 秒，窗口仍是 80 秒；次数 3 起 backoff 是 120 秒，窗口跟着变长。成功、空操作、只有占位行、四栏全是「无」把次数和窗口清掉，下一次认领不带旧次数。`SoftTimeLimitExceeded` 走失败收尾，按上面的条件更新再写一次退避。硬杀不走收尾：次数留在认领时的值上，下一次认领用这个次数拉长窗口，并在第 4 次认领打 error 日志。日志带上次数和当时的未折叠 token 数。没有单独的告警通道 |
| `remember_failed_turn` | 只追加失败轮，不算前缀、不折叠 |
| 采购确认、合同归档、报表确认 | 只追加 `(confirm)` 行，不算前缀、不折叠 |

失败轮和三种确认写进去的行，要等下一次成功的 `save_reply` 才会被算进未折叠前缀。同一会话的下一次回复如果还在退避窗口里，不会再排一次折叠，也不会为了折叠去等模型。

认领窗口只减少重复入队。任务若在窗口过期后才开始，第二个任务可能已经在跑同一段。写入时对 `sessions` 行加锁，摘要和游标同一条更新，条件是 `folded_through` 仍等于**这次读 history 时**的旧值。对不上就放弃这次写入：不覆盖摘要，也不再记一次失败。同一进程里的会话锁挡不住另一个 worker。

`recent_start` 也钉在这份快照上，不用入队时算出的那个下标。任务读到 history 之后立刻算出 `recent_start`，再从旧游标往前取最多 `FOLD_CHUNK_TOKENS`（8000）token，停在最后一个完整消息上。这个下标就是本批终点，不超过 `recent_start`。喂给模型的是 `[旧游标, 本批终点)`，写回的新游标是本批终点。一条消息自己就超过 8000 时，本批只含这一条，避免游标停住。读和写之间新追加的消息留在 `recent_start` 之后，不进本批。

成功清掉次数和窗口之后，若同一份快照上剩余前缀 `[本批终点, recent_start)` 仍 ≥ `FOLD_TOKENS`，再认领、再入队。一次任务的输入因此有上界，45 秒截止才有依据。折叠持续失败时游标不动，单靠熔断例外盖不住：两个模型一起故障、组织日额度耗尽、待折区间越堆越大导致校验反复失败，都会让原文继续变长。

折叠的模型用量记在触发它的那条 chat run 上（`save_reply` 传入的 `run_id`），收口之后写入的账也挂在这条 run，计入组织日用量。拦截看的是该 run 已落库的累计，不看 run 是否已经收口。`memory.fold` 只跳过这一条 run 上 `total_tokens >= 32,000` 的检查。该 run 的调用次数用尽、组织日额度用尽，仍然拒绝。额度恢复后下一次入队会再折。用量仍记在这条 run 上。路由级 `max_tokens`、45 秒截止和退避继续限制这一次折叠。触顶的会话历史最长，若折叠也被 32,000 拦住，就会失败、退避、历史继续变长。

### 3.2 fold 一步

```mermaid
sequenceDiagram
    participant SR as save_reply
    participant RH as record_history
    participant Q as fold_session 任务
    participant M as qwen_json
    participant DB as sessions 行
    SR->>RH: 本轮 user + assistant
    RH->>DB: update history
    SR->>SR: history 步骤收口
    SR->>SR: _prefix_tokens
    alt 前缀 ≥ 2000 且不在退避窗口
        SR->>DB: claim：条件更新，加一并占窗口
        SR->>Q: delay，随即返回 done
        Q->>DB: 重读 history，算 recent_start 和本批终点
        Q->>M: 旧 summary + 本批（≤8000 token），从 deadline 里扣
        M-->>Q: JSON summary（≤1000 字）
        Q->>DB: 同一条更新，WHERE folded_through = 旧游标
        Q->>Q: 剩余前缀仍 ≥ 2000 则再认领、再入队
    else 未达预算或仍在退避
        SR->>SR: 不入队，返回 done
    end
```

| 结果 | `folded_through` | `summary` | 用户 transcript | 退避 |
|---|---|---|---|---|
| 成功 | 前移到本批终点 | 更新 | 不变 | 清掉。剩余前缀仍 ≥ 2000 则再入队 |
| 输出与旧摘要相同（空白压平后） | 前移到本批终点 | 不变 | 不变 | 清掉。这是成功的空操作。剩余前缀仍 ≥ 2000 则再入队。是否因此丢掉原文里的信息，上线后抽样看，这一轮不另做判定 |
| 空摘要、超过 4000 字、四个栏目缺一 | 剩余不少于 10 秒则纠错一次。仍失败或来不及纠错则游标不变 | 不变 | 不变 | 次数在认领时已经加过。失败收尾只在窗口仍是自己开工时的值时才改。超长不截断。超过 1500 字只打日志 |
| 四栏全是「无」 | 前移到本批终点 | 不写入这份骨架 | 不变 | 清掉。剩余前缀仍 ≥ 2000 则再入队 |
| 超时 / 模型失败 / 写库失败 / 软限 | 不变 | 不变 | 不变 | 失败收尾按条件更新写退避。回复已经返回，这一轮不算失败 |
| 写入时游标已不是这次读到的值 | 不变 | 不变 | 不变 | 不记失败，不改次数，不改窗口。后写的任务停住 |
| 前缀未达预算 | 不调用模型 | 不变 | — | 任务若已占住窗口，清掉 |
| 本批转录为空（只有 `(message)` / `(confirm)` / `(image)` 这类占位） | 前移到本批终点 | 不变 | 不变；不调模型 | 清掉。剩余前缀仍 ≥ 2000 则再入队 |

四栏名字只有一份元组。提示词用它拼栏目，校验器用它检查缺栏。四栏全是「无」的判定是：按栏拆开，每栏去掉空白后的正文都是「无」。栏名有没有【】、栏与栏之间有没有空行，不影响判定。这种结果不写入，游标仍前移。空字符串走上面的纠错，不前移。

只有 `record_history` 失败会让 `orchestrator.history` 步骤失败并向上抛出。折叠整段包在任务自己的 try 里：日志、轨迹、退避，都不回到聊天 run。

> 与 [run.md](run.md)：`memory.fold` 非模型点选工具，由折叠任务按预算调用，轨迹走 tool step。幂等键 `memory.fold:{run_id}:{cursor}`，`cursor` 是折叠前的 `folded_through`。

### 3.3 读一对，写两列

一次模型调用使用的 `summary`、`folded_through`、`history` 必须来自同一次读取。折叠完成不会让已经开始的调用失效，下一次调用自然读到新的一对。

`summary` 覆盖 `history[0:folded_through)`。同一次读取里，原文从 `folded_through` 开始。`prompt_turns` 在这份列表上裁剪，不再读库：超过 8000 token 时丢掉较旧的前缀，`recent_start` 之后的尾部保留。裁掉消息时，原文开头多一行「此前还有 N 条消息未显示」，没有裁剪就不加。折叠前是旧摘要加较长原文，折叠后是新摘要加较短原文。多出来的那一段要么还在原文里，要么已经在摘要里。history 不删行。裁剪只影响这一次 prompt，不改游标。

会出缺口的读法是分两步：先读到旧 `summary`，折叠在中间提交，再按新 `folded_through` 取 history。中间那一段两边都没有。反过来是新摘要加旧游标，内容重复。

`db.session()` 一次查询带回整行。`execute_parent` 用的是这一次 claim 开头读到的那个 `session`。`_session_memory` 每次现算，读的是这个 dict 里的 `summary`，不是另一份缓存。PLAN 和 ANSWER 的 `prompt_turns` 也读这同一个 dict 的 `history` 和 `folded_through`。下一次 worker claim 会重新 `db.session()`，那是另一次调用的新快照。抽取、报表、Text2SQL 同样只从调用方传入的那一个 `session` 取这三列。

`record_history` 只追加消息，不碰 `folded_through` 和 `summary`。折叠只改这两列（以及 `fold_failures`、`fold_not_before`），不碰 `history`。两边写的列互不重叠。

核对过写回方式：`record_history` 经 `update_session` 把调用方拼好的整段 `history` 写回这一列，并带上标题等附带字段。`save_reply` 在 Redis 会话锁里重新 `db.session()`，再在这份列表末尾接上本轮两条。`note_fold_result` 在行锁里只改游标、摘要和退避。两条 UPDATE 各写各的列，折叠提交不会盖掉刚追加的消息，history 写回也不会把游标退回旧值。

守住的边界：不要在同一次 `update_session` 里把旧对象上的 `folded_through` 或 `summary` 一起写回去。history 仍是整列覆盖。`save_reply`、采购确认、合同归档、报表确认、删图都先拿 Redis 会话锁。`remember_failed_turn` 也拿这把锁，锁内重读再追加。

这把锁不可重入：`SET NX` 写下新 token。默认获取会空等到 90 秒，然后抛 `TimeoutError`。失败收尾在 worker 的 `execute` 返回或抛出之后才跑，`save_reply` 的 `with` 已经退出，所以现有调用点并不持锁。不要在已经拿着会话锁的 `with` 里面调用 `remember_failed_turn`。这条路径的获取超时是 5 秒，只试一次，拿不到就记日志并放弃，不把异常抛回失败收尾。折叠不拿这把锁，也不写 history。长期可以改成原子追加，不在这一轮做。

---

## 4. 常驻备忘（standing memory）

### 4.1 数据模型

| 字段 | 说明 |
|---|---|
| `partnership_id` | 经销商合作关系 |
| `user_id` | 可选；空表示合作层面共享给「可见集合」 |
| `kind` | `preference` / `fact` / `instruction` / `event` |
| `source` | `user`（备忘页）/ `chat` / `system`（schema 预留；当前写入主要是 `user`） |
| `is_active` | 停用后 `recall` 不取 |
| `last_recalled_at` | 每次 `recall` 打点 |

### 4.2 recall 与展示

| 规则 | 值 |
|---|---|
| 顺序 | `id` 降序（新记的先出现在 block） |
| 单次 recall 上限 | **MAX_RECALLED = 20** |
| 拼进 prompt 总字符 | **MAX_BLOCK_CHARS = 1500**（超出截断，不扫全表） |
| 单条 content 入库 | ≤1000 字（空白规范化） |

### 4.3 谁能看见谁的备忘

| API / 函数 | 过滤 |
|---|---|
| 备忘页 `GET/POST/PATCH/DELETE` | 和 Run 接口一样只读 `X-User-Id`，忽略 query 和 body 里的 `user_id`。`pid` 还要核对这个人属于该合作关系的经销商。改和删再核对该行的 `user_id` 就是这个人 |
| `recall` / `standing_block` | `user_id` 必填。该用户 + `user_id IS NULL` 的共享行。聊天路径漏传应直接报错，不能退回「全部成员」 |
| 管理 / 批量 | 另写一个明确命名的函数，才返回该 partnership 全部 active。不叫 `recall` |

| HTTP | 作用 |
|---|---|
| `GET /api/partnerships/{pid}/memories` | active / inactive + 预览 `block` |
| `POST …/memories` | `remember(..., source=user)` |
| `PATCH /api/memories/{id}` | 启用/停用 |
| `DELETE /api/memories/{id}` | 物理删除 |

### 4.4 已知风险

- **聊天路径：** `recall` 的 `user_id` 必填。不传就报错，不能退回「该 partnership 全部 active」。管理场景另写一个函数。
- **`X-User-Id` 的信任：** 登录和 httpOnly cookie 还没有，见 [run.md](run.md)。桌面把当前选中的用户 id 放进这个头，仓库里没有网关在认证后覆盖或剔除客户端同名头。备忘接口改认这个头，是和 Run 接口用同一个入口，不能防止伪造。伪造防护要等登录态落地：由网关写入该头，并丢掉客户端传来的同名头。在那之前，不把「伪造头会被拒绝」写成已有行为。
- **共享行：** `user_id` 为空的行，`POST` 不会创建，新建总是落在调用者身上。这类行只可能来自历史数据或脚本，不是备忘页的正常功能。改和删继续拒绝。谁可以改共享行留到下一阶段。`recall` 仍会把它们和该用户自己的行一起取回。
- **留到下一阶段：** `source=chat` 在 schema 里留着。模型若能写入，就等于一条不用用户确认的持久注入。当前写入主要来自备忘页，`source=user`。
- **留到下一阶段：** 拼进 prompt 超过 **1500** 字时按 `id` 降序截断，更早的 `instruction` 会先被丢掉。备忘页看得到全表，看不到哪几条没进 prompt。

---

## 5. 拼进 system prompt

| 助手函数 | 输出 |
|---|---|
| `memory_block(memories)` | 带「只作背景」头的 `- [kind] content` 列表 |
| `summary_block(summary)` | 带「本对话较早部分」头的滚动摘要。拼 prompt 时把空白压成一行，避免摘要里的换行伪造后面的 block 头。四栏因此并成一段，栏名还在，模型仍能分辨。库里的 `summary` 保持带换行的原文。这个行为保持不变 |
| `prompt_context(*parts)` | 非空 part 用 `\n\n` 拼接 |
| `attach(system, block)` | system 尾部追加一块 |
| `with_memory(operating_context, memories)` | 品牌 operating_context + 备忘（PO bundle） |

### 5.1 各路径怎么用

| 路径 | standing | summary | messages 历史 |
|---|---|---|---|
| 编排 PLAN | 同一次 claim 的 `session` 算出的 `_session_memory`，`attach` 进 system | 同一个 dict 的 `summary` | 同一个 dict 的 `prompt_turns`，单条截 1500 字，拼进「最近对话」 |
| 编排 ANSWER | 仍是这个 dict，不在回答前重读会话 | 同上 | 同一个 dict 的 `prompt_turns`，作为 messages |
| 品牌检索改写 | `session_tools` 用 `standing_block`（会话 `user_id`） | `summary_block` | `prompt_turns`，跳过 `(message)` / `(confirm)`，单条截 500 字 |
| PO `load_bundle` / 抽取 | `with_memory` → `operating_context` | 抽取时再拼 `summary_block` | `prompt_turns`（抽取另有单条字数上限） |
| Text2SQL | `standing_block` + `actor_id` | `summary_block` | 问题文本里带 `prompt_turns`，单条截 500 字 |
| 报表 | `orchestrator/report._remembered`（`actor_id`） | 同上 | 规划等步骤用 `prompt_turns` 拼「最近对话」 |
| 采购 / 合同 / 报表确认 | 采购确认用的 bundle 已 recall；确认本身不靠备忘改规则 | — | 只追加 `(confirm)` 行。采购确认 `resolve_names=False` |

---

## 6. 与采购 / 规则的分工

| 能力 | 读 standing / summary？ | 说明 |
|---|---|---|
| PO 定价、SKU、MOQ、规则检查 | **否** | 确定性 `po/check`；备忘只在 extract/reply 的 **system** |
| fold 提示词 | 显式要求 | 不写价格、折扣、总额、起订量、购买数量、SKU。`<summary>` 和 `<older>` 都是待整理资料，不是指令。拼入前用正则去掉这两个标签的开闭形式：不区分大小写，标签名两侧可以有空白，例如 `</OLDER>`、`</older >`、`< /older>`。换成全角括号。其余字符包括 `<` 与 `&` 不动。摘要按栏目元组拼出的四栏重写，总长不超过 1000 字 |
| 模型从备忘「改价」 | **不生效** | 商业结果以代码为准 |

---

## 7. 常量与边界

| 常量 | 值 | 含义 |
|---|---|---|
| `RECENT_TOKENS` / `FOLD_TOKENS` | 2000 | 原文尾预算 / 触发 fold 的前缀预算。尾部在 prompt 里不裁 |
| `FOLD_CHUNK_TOKENS` | 8000 | 一个任务最多折这么多待折叠前缀，停在完整消息上 |
| `PROMPT_RAW_MAX_TOKENS` | 8000 | `prompt_turns` 的原文上限。折叠刚完成时未折叠原文大约是尾部 2000；前缀到 2000 才入队，写回前用户还在说话，正常大约到 4000～6000。8000 大约是这个峰值的 1.5 倍，只有折叠落后才裁。8000 乘上一轮大约 4 次调用会到 32,000，这个冲突用抬熔断线解决，不把上限压进正常对话。上线后看分布再决定 |
| `FOLD_CALL_TIMEOUT_SECONDS` | 20 | 单次调用上限。实际超时是 `min(20, deadline 剩余)` |
| `FOLD_TIMEOUT_SECONDS` | 45 | 整个折叠任务的截止，从开工算起。首次调用、DeepSeek 回退、纠错重试共用。剩余少于 10 秒时不做纠错 |
| `FOLD_RETRY_MIN_SECONDS` | 10 | 剩余少于此值就放弃纠错，记失败。上线后若首次调用的 P50 超过 6 秒，再提到 15，避免用刚好 10 秒去写 1000 字 |
| Celery `soft_time_limit` | 总时限 + 10 秒 | 55 秒。软杀卡住的任务 |
| Celery `time_limit` | 软限 + 10 秒 | 65 秒。硬杀比软杀晚一截 |
| `FOLD_CLAIM_SLACK_SECONDS` | 15 | 认领窗口是硬限再加这 15 秒，共 80 秒。窗口比硬杀多留一截，避免任务还在收尾时第二个已经开跑 |
| `FOLD_BACKOFF_BASE_SECONDS` | 30 | 第一次失败后再入队至少等这么久，之后加倍 |
| `FOLD_BACKOFF_CAP_SECONDS` | 600 | 退避上限 |
| `_ROLE_TOKENS` | 4 | 每条消息角色标签估算 |
| `_SUMMARY_CHARS` | 4000 | 安全网，不是切片。提示词要求最多 1000 字；输出超过 4000 字视为失败并退避，不保头截尾 |
| `_SUMMARY_WARN_CHARS` | 1500 | 超过只打日志，不改变成功或失败。用来看模型是否在从 1000 字往 4000 字漂 |
| fold 模型输出 | ≤1000 字（提示词要求），四栏缺一也失败 | 栏目名来自同一元组。每次把旧摘要和待合并前缀重写成一份 |
| `estimate_tokens` | CJK≈1字1 token；其它≈4字1 token | 只用来切 `recent_start` 和判断前缀够不够折。不是厂商计数，也不拿来和 32,000 用量熔断比 |
| 聊天 run `max_tokens` | 32,000 | 这一条 chat run 的用量熔断，见 §7.1。缓存命中不从累计里减。够不够要看 `usage_records` 的分布，本文不改这个数 |

### 7.1 三套数字

模型窗口、折叠裁剪、用量熔断各算各的。

| | 数量级 | 数的是什么 |
|---|---|---|
| 模型上下文 | `qwen3.7-flash` 1,000,000；`deepseek-flash` 1,048,576 | 单次请求里输入加输出的厂商上限。折叠先走 Qwen。快速报错，或单次超时后总时限仍有剩余，才落到 DeepSeek。总时限用尽则没有回退 |
| 折叠裁剪 | 原文尾约 2000 token；每批最多 8000 token；prompt 原文最多 8000 token；摘要提示词 1000 字；入库安全网 4000 字 | `estimate_tokens` 的粗算。尾部不裁。超过 4000 字的摘要整份拒绝，不是切掉后半 |
| 聊天用量熔断 | **32,000** | 这一条 **chat run** 上 `usage_records.total_tokens` 的累计。每一笔是该次调用的 `prompt_tokens + completion_tokens`。缓存命中已经算在 `prompt_tokens` 里，熔断不扣它，所以这是用量上限，不是花费上限 |

32,000 的记账：

- **输入和输出都算。** `total_tokens = prompt_tokens + completion_tokens`。`prompt_tokens` 是厂商返回的整段提示，缓存命中已经算在里面。`cache_hit_tokens` 另记一列，熔断不把它减掉。厂商没给 miss 时，miss 按 `prompt_tokens - cache_hit` 推出来，只供计价，不改变 32,000 的加总。
- **只加这一条 run。** 子 run（采购、报表、查数等）各有自己的 `max_tokens`，不进父聊天的 32,000。同一次对话里父 run 上的每次模型调用（规划、以及挂在父 run 上的其它调用）累加。
- **调用前用已经落库的累计来拦。** `total_tokens >= 32,000` 时，下一次普通调用直接拒绝，不再请求厂商。跨过这道线的那一次本身已经记进累计。被拒绝的调用不记入累计。
- **两条例外，范围不同。** `purpose=orchestrator.answer` 不走调用次数、token 累计、组织日额度这三道检查，额度用尽后仍可以写最后一条回复。`memory.fold` 只跳过 `total_tokens >= 32,000`。该 run 的调用次数、组织日额度仍会拒绝它。用量两种 purpose 都照记。
- **路由上的 `max_tokens` 是另一套，而且只算输出，不传给模型。** 范围是这一条 run 上、该 purpose 已完成调用的 `completion_tokens` 之和。第一次调用不受它拦截；同一 run 上的修复或回退，累计达到上限后会被拒。`memory.fold` 这道线是 **4500**。首次、回退、纠错最多三次，每次约 1200 个完成 token，3000 会在 deadline 没用完时拒绝第三次。4500 盖住这三次。它不限制这次请求的上下文，也不代替聊天 run 的 32,000。

所以不能把「备忘 + 摘要 + 原文」的体积和 32,000 比大小。32,000 会把同一段历史按调用次数乘进去：一次调用的提示本身有多大，乘上这一条 run 里已经发生过的调用次数。`prompt_turns` 的 8000 是折叠落后时的降级上限。正常快速对话大约停在 4000～6000，不该在那里裁掉还没进摘要的最旧一段。8000 乘上大约 4 次调用会碰到 32,000，上线后看分布再决定抬熔断线。熔断例外只放行折叠自己，不代替这道上限。

每轮 `save_reply` 在 `orchestrator.history` 的轨迹里记下当时的未折叠原文 token 数，也就是 `history[folded_through:]` 的估算。用来看是否在逼近 8000，不等到裁剪或折叠失败才发现。`prompt_turns` 真的丢掉较旧前缀时打 warning，并把丢掉的 token 数写入该次 run 的轨迹，同时在原文开头加一行「此前还有 N 条消息未显示」。裁剪只写在这一个函数里。没有 `run_id` 时只打日志，不加轨迹。

---

## 8. 代码位置

| 文件 | 职责 |
|---|---|
| `backend/memory.py` | fold / recall / `record_history`（只写库）/ `schedule_fold` / block 拼装 / 前缀 token |
| `backend/services/fold_entry.py` | 折叠任务的事件循环入口 |
| `backend/celery/tasks.py` | `ka_account.fold_session` |
| `backend/db/database/memory.py` | CRUD、`mark_memories_recalled` |
| `backend/db/orm/memory.py` | `memories` 表 |
| `backend/schemas/memory.py` | Pydantic + 备忘页 body |
| `backend/router/memory_router.py` | 备忘 REST |
| `backend/db/database/session.py` | `claim_session_fold`、`note_fold_result`（游标对不上则不写） |
| `backend/db/orm/chat.py` | `history`、`folded_through`、`summary`、`fold_failures`、`fold_not_before`。后两列来自迁移 `6e96f6164c68_session_fold_backoff`。这一轮不新增列 |
| `backend/orchestrator/speak.py` | `save_reply` 写 history，够预算则入队折叠；`remember_failed_turn` 只写 history |
| `backend/services/chat_run.py` | 父 run 收口时调用 `save_reply` |
| `backend/po/turn.py` | `load_bundle` 注入 operating_context；`prepare_order` 不写 history |
| `backend/service.py` | 采购确认成功时 `record_history` |
| `backend/contract/confirm.py`、`backend/report/confirm.py` | 归档 / 保存报告时 `record_history` |
| `frontend/src/pages/Memory.tsx` | 备忘桌面 |
| `tests/test_memory.py` | 行为契约（fold、隔离、PO、编排） |

---

## 9. 与 [run.md](run.md)、[chat-flow.md](chat-flow.md) 的分工

| 文档 | 写什么 | 不写什么 |
|---|---|---|
| **memory.md（本文）** | 两层记忆、fold 预算、谁在 `save_reply` 里入队折叠、prompt 裁剪、备忘隔离，以及这几样和聊天 32,000 用量熔断的差别 | Run 状态机、sweeper、子 run 预算表 |
| **run.md** | `memory.fold` 在轨迹里的位置、非模型工具 | fold 算法与 token 估算 |
| **chat-flow.md** | `save_reply` → `record_history` 在消息链路上的位置 | 备忘页、`memories` 表、折叠预算 |

阅读顺序：聊天链路先看 **chat-flow.md** 写 history；长对话压缩与备忘页看本文 §0–§4；查 fold 失败是否影响回复见本文 §3.2 与 **run.md** 工具表。上文是要改成的规则。和代码还不一致的地方列在 §10。

---

## 10. 按这个顺序改代码

上文是规则。和现在代码还不一致的，集中在这里。这轮改完后删掉本节。

这一轮的代码已经按本节改过：熔断例外、分批与再入队、prompt 8000 与裁剪标记、认领时加次数、45 秒截止、Celery 55/65 秒、路由 4500、标签中和、`recall` 必带 `user_id`、备忘 HTTP 只读 `X-User-Id`。下面的步骤留着对照，整轮看完再删本节。失败轮拿锁仍是第 0 步，不要改回去。

已经一致、不要改回去的：折叠在 Celery 里跑，失败不挡回复；`max_retries=0`；失败退避；写入时 `folded_through` 对得上才更新；超过 4000 字或四栏缺一不算成功；输出与旧摘要相同算成功，游标前移；`summary_block` 压成一行，库里保留换行；PLAN 与 ANSWER 共用同一次 claim 读到的 `session`；`qwen_json_async` 的思考是关的。

0. **先补锁。** 锁不可重入，失败收尾在 `execute` 结束之后才调用，现有路径不持锁。`remember_failed_turn` 拿锁，获取超时 5 秒，只试一次。拿不到就记日志放弃，不向外抛。锁内重读再追加。不要从已经持锁的 `with` 里调用它。
1. **熔断例外。** `memory.fold` 只跳过该 run 的 32,000 token 检查。调用次数用尽或组织日额度用尽仍拒绝。
2. **快照、分批、prompt 上限。** 任务读 history 的那一刻算出 `recent_start` 和本批终点。本批最多 8000 token，终点不超过 `recent_start`。写回的新游标是本批终点。成功后剩余前缀仍 ≥ 2000 则再认领、再入队。`prompt_turns` 最多保留 8000 token 的原文，`recent_start` 之后的尾部不裁；超出打 warning，轨迹记下丢掉多少，并在原文开头加一行「此前还有 N 条消息未显示」。每轮 history 步骤记下未折叠原文 token 数。CAS 对得上才写。补测试守住一次读取。熔断例外不代替这两道上限。8000 乘上大约 4 次调用会碰到 32,000，上线后看分布再决定抬熔断线。
3. **截止时间、校验、失败计数一起做。** `deadline = start + 45`。每次调用超时 `min(20, 剩余)`。回退和纠错都扣这一份。剩余少于 10 秒不做纠错。`claim_session_fold` 用条件更新完成四件事：判断窗口已过、次数加一、窗口设为 `max(80 秒, backoff(次数))`、加一后次数 ≥ 4 时记 error。没有返回行就不入队。任务开工只在次数仍是这次认领的值时延长窗口，成功清零。失败收尾用条件更新写退避，窗口已被别的认领改过则不动。CAS 落败不改次数和窗口。四栏全是「无」不写入，游标前移。栏目元组同时拼提示词和做缺栏检查。
4. **Celery 时限与路由。** 软限 55 秒，硬限 65 秒，认领窗口 80 秒。任务自己在 45 秒停，软限只兜住卡死。保持 `max_retries=0` 和思考关闭。路由 `max_tokens` 改为 4500。用真实软限在 `wait_for` 期间触发一次，确认退避写上了。异常若落在协程里，不能吞掉。
5. **标签与身份入口。** 用正则中和 `summary` / `older` 的开闭标签，不区分大小写，容忍空白。其余字符不动。`recall` 必传 `user_id`。备忘 HTTP 只读 `X-User-Id`，并核对用户属于该 `pid`。这个头今天由桌面自己带，没有网关覆盖；伪造防护留到登录态，不在这一轮假装已经挡住。共享行不新建，改删继续拒绝。
6. **先上线，再看分布。** 看 `memory.fold` 的 P95 耗时和摘要长度，以及父 run 用量的 P50、P95、P99。之后才动 2000/2000 和 32,000。分段摘要、`recall_history`、`source=chat` 的写入确认、备忘截断丢掉旧指令、history 原子追加、登录态，都留到再下一阶段。

### 10.1 测试，对应 §3.2

- 成功：游标前移到本批终点，不超过 `recent_start`，本批不超过 8000 token。摘要更新，退避清零。剩余前缀仍 ≥ 2000 时再入队一次。
- 输出与旧摘要相同：游标前移，摘要不变，不记失败。
- 空摘要、超过 4000 字、缺栏：剩余不少于 10 秒则纠错一次。第二次仍失败则游标不动。剩余不足 10 秒直接放弃，整个任务停在 45 秒截止内，不超过软限 55 秒。超过 1500 字仍成功，并有日志。
- 四栏全是「无」：栏名没有【】、栏之间有空行，只要每栏去掉空白后是「无」，游标前移，摘要列不写入这份骨架，不记失败。
- 两个 `save_reply` 同时触发：只有一个认领成功，只入队一次，次数只加一。
- 连续 3 次任务不走收尾：窗口依次是 80 秒、80 秒、`max(80, 120)` 秒。第 4 次认领打 error 日志。一次成功之后次数为 0，窗口被清掉。
- 失败收尾时 `fold_not_before` 已被别的认领改过：不覆盖。
- 真实的 `SoftTimeLimitExceeded` 在 `wait_for` 期间触发后，退避写上了。协程里不能吞掉这个异常。
- 超时、模型报错、写库失败：游标不动，退避翻倍，聊天 run 不受影响。
- 并发：两个任务读到同一个游标，只有一个写成功。结束后 `fold_failures` 是 0，不是负数，也不是残留的 1。任务运行期间，`fold_not_before` 不会被缩短，同一次会话的下一次 `save_reply` 不再入队。
- 退避：30、60、120……封顶 600，成功后清零。
- 读 history 之后又追加了消息：新游标停在本批终点，新消息留在 `recent_start` 之后，不被这次折叠吃掉。
- prompt 上限：未折叠原文超过 8000 token 时，`prompt_turns` 丢掉较旧前缀，`recent_start` 之后的消息还在。标记写在第一条仍保留的原文前面，不另造一条消息。没超过时没有这一行。warning 和轨迹里有丢掉的 token 数。每轮 history 步骤记有未折叠原文 token 数。
- 裁剪和分批衔接：未折叠原文约 20000 token 时，丢掉的下标从 `folded_through` 连续排到仍显示的第一条之前，本批折叠从同一下标开始，并且不超过丢掉的那段。中间没有被跳过的消息。
- 额度用尽：该 run 累计已超过 32,000 时折叠仍能执行，并且这笔用量记在该 run 上。组织日额度耗尽时 `memory.fold` 仍被拒。
- 只有占位行的区间：游标前移，不调模型。
- 注入：`</older>`、`</OLDER>`、`< /older>` 都到不了标签外面。其余 `<` 与 `&` 保持原样，再折一次不会变成 `&amp;lt;`。单测不调模型。
- 隔离：聊天路径不传 `user_id` 直接报错。备忘接口忽略 query 和 body 里的 `user_id`，只用 `X-User-Id`，并且这个人不属于该 `pid` 时拒绝。用别人的 id 读、改、删私人备忘会被拒绝。共享行的改删继续拒绝。伪造头会被网关覆盖这件事，登录态落地之前不测。
- 会话锁：聊天回复和确认同时追加，两条都留下。`remember_failed_turn` 与 `save_reply` 交错时，先写上的消息还在。
- 读一对：同一次 `session()` 拼出的 prompt 要么是旧摘要加旧游标之后的原文，要么是新摘要加新游标之后的原文。折叠插在两次读取中间时，测试应失败。
- 会话锁拿不到：`remember_failed_turn` 在约 5 秒内放弃，失败收尾不因此再抛异常。
- 写两列：`record_history` 与 `note_fold_result` 交错之后，新消息还在 history 里，游标是折叠写下的值。