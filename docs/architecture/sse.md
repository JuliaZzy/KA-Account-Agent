# SSE：进度和正文怎么推到页面

聊天页不把模型流直接接到浏览器。Worker 把事实写进 Postgres，API 只读 `run_events`，用 SSE 按 `sequence` 推给页面。断线、漏通知、worker 重试都不改这条顺序。租约和状态机见 [runtime.md](runtime.md)，一轮聊天的时间顺序见 [../performance/chat-flow.md](../performance/chat-flow.md)，事件语义和 `run.created` 不保证已执行见 [../performance/run.md](../performance/run.md)，报错与重试见 [errors.md](errors.md)。

> **文档状态**：第 1–7 节描述现状，已按 2026-11-26 一条月报 run 的真实事件核对。第 8 节是现状问题，第 9–12 节是改造计划。改造完成后，把第 9 节的协议并入第 2、6 节，再删掉本提示和第 8 节。

```text
worker 同一事务
  agent_runs / run_events（sequence + 1）
  pg_notify('run_events', run_id)     ← 失败只丢掉这一次通知

GET /api/runs/{id}/events/stream?after={sequence}
  先读 sequence > after 的公开事件
  LISTEN run_events
  通知命中，或 15 秒到点，再按 sequence 读一次
  编成 SSE 帧推出去

聊天页 followRun
  活动条 ← 公开事件的 display
  正在生成的正文 ← run.reply_updated，并用 GET /runs 的 output_json 补一刀
```

这条流不调模型、不调工具、不改 `run.status`。关掉页面或断开 SSE 不会取消 run；停止按钮才走 `POST /runs/{id}/cancel`。

## 1. 事件先落库

写入在 `backend/db/database/run.py` 的 `_write_event` / `_append_event`。一次追加做四件事，和状态变更在同一个事务里：

1. `SELECT … FOR UPDATE` 锁住这条 `agent_runs` 行。同一事务里 `_transition` 已经拿过这把锁时，第二次是同一把。
2. `max(sequence) + 1`。`run_events` 有 `UNIQUE (run_id, sequence)`，序号只对这一条 run 递增。
3. 没有可用的 `display` 时，用 `event_display` 补一句页面文案再写入。调用方已经写了 `display` 的，以调用方为准。
4. 同一事务里 `pg_notify('run_events', run_id)`。通道名是 `RUN_EVENT_CHANNEL`。载荷只有 `run_id`，没有事件正文。

`pg_notify` 包在 savepoint 里。通知失败时子事务回滚，外面的提交照常：状态和 `run_events` 都在。漏掉的通知靠第 3 节的 15 秒回表补上。

库里的 payload 是完整的。`purpose`、`prompt`、token、`reasoning` 都留在行上，给 `/trace` 用。公开接口读的时候再丢掉，见第 4 节。

## 2. 谁看得到

聊天页只订**父 chat run**。子 run 的 step / model 事件在 `_append_event` 里沿 `owner_run_id` 抄到每一层 owner，payload 带 `projected_from` 和 `child_run_id`。抄过一次的行（已有 `projected_from`）不再向上抄。`run_type = open` 的标题精修不抄，OPEN 事件不进聊天 SSE。

注意：循环里 `source_id` 不随层级更新，所以 `projected_from` / `child_run_id` 始终是**最初发出事件的那条 run**（孙 run 的事件抄到父 run 时，指向的是孙 run，不是中间的子 run）。只靠这两个字段还原不出层级。

会抄上去的只有 `PROJECTED_CHILD_EVENTS`：`step.*`（含 failed）、`model.*`（含 failed、route、quality gate）。工具事件不抄。父 run 上的 `tool.started` 是 `commit_task_wave`（`backend/orchestrator/gather.py`）在派波时直接写在父 run 上的，每个子任务一条。

公开集合是 `PUBLIC_RUN_EVENTS`（`backend/services/run_names.py`）。`/events` 和 `/events/stream` 都先按这个集合过滤：

| 进聊天时间线 | 只留在库里，`/trace` 能看见 |
|---|---|
| `run.created` `run.started` | `run.enqueued` `run.retry_scheduled` |
| `step.started` `step.completed` | `run.resumed` `run.cancel_requested` |
| `model.started` `model.completed` | `run.queue_stale` `run.waiting_reminder` |
| `tool.started` `tool.completed` `tool.failed` `tool.manual_review` | `run.budget_warning` |
| `run.reply_updated` | `step.failed` `model.failed` 以及 route / quality 事件 |
| `run.waiting_for_user` `run.waiting_for_tasks` `run.requeued_by_sweeper` | |
| `run.completed` `run.failed` `run.cancelled` | |

`step.failed`、`model.failed` 会抄到父 run 的 `run_events`，但公开列表不包含它们，所以聊天时间线看不到。页面文案只看 payload 里的 `display`。`run.created` 没有 `display`，步骤条不画「已入队」。`step.started` / `step.completed` / `model.completed` 同样没有 `display`，页面不画。

## 3. 流本身

入口是 `GET /api/runs/{id}/events/stream`（`backend/routes/runs.py` → `backend/services/run_stream.py`）。

鉴权只认 `X-User-Id`。`org_id` 取这个用户的 `distributor_id`，不认请求头或 query 里的 org。这条 run 不属于该经销商时，在写出第一个字节之前返回 404：路由先调一次 `list_events`，生成器里再读同一条查询。

游标：query `after` 优先，否则用请求头 `Last-Event-ID`，都没有则从 0 开始。非法或负数是 422。读的是 `sequence > after` 的公开行。桌面不用浏览器 `EventSource`（它不能带 `X-User-Id`），用 `fetch` 自己读 body，所以续传走 `?after=`，不靠 `Last-Event-ID`。

一帧：

```text
id: {sequence}
event: {event_type}
data: {公开 payload 的 JSON}

```

`data` 是去掉私有字段之后的 `payload_json`，不是整行（所以帧里没有 `created_at`）。心跳是 SSE 注释，不占序号，解析时丢掉：

```text
: heartbeat
```

生成器的顺序：

1. 把当前游标之后已经落库的公开事件全部推出。其中若有 `run.completed`、`run.failed`、`run.cancelled`，推完就关流。
2. 另开一条 autocommit 的 psycopg 连接（不走 SQLAlchemy 会话），`LISTEN run_events`。
3. 阻塞等通知，最长 `HEARTBEAT_SECONDS`（15 秒）。通知的 payload 必须等于这条 `run_id`；别的 run 的通知被丢掉，继续等到超时。
4. 不论是被通知叫醒还是超时，都再按游标查一次表。有新行就推；超时且没有新行才发心跳。

`LISTEN` 之前提交的通知会丢。第一次查询已经把当时的行推完；夹在「查完」和「LISTEN」之间的行，以及 `pg_notify` 失败的行，都由下一次叫醒或 15 秒心跳按 `sequence` 补上。权威顺序在表上，不在通知里。

`run.waiting_for_user` 不关流。服务端只在三个终态事件推出后关闭。Run 因重试或租约清扫回到 `queued`（见 retry.md）也不是终态，流不关；每次重新领取都会再写一条 `run.started`（样本里 sequence 3 和 162 就是这样）。连接数记在 Redis（`note_sse`），Redis 不可用时计数跳过，流照常推。响应头是 `Cache-Control: no-cache` 和 `X-Accel-Buffering: no`，避免反向代理把帧攒成一块再吐。

## 4. 公开读的时候丢掉什么

`list_events`（`backend/services/run_service.py`）对每一行去掉 `PRIVATE_PAYLOAD_KEYS`：`purpose`、`prompt`、`token`、`tokens`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`reasoning`。`PRIVATE_PAYLOAD_KEYS` 还包含 `error`、`error_json`、`traceback`、`exc_type`、`body`：失败的原始错误只留在库里和 `/trace`。带 `activity` 的事件改走白名单，见第 9.2 节。

模型的 `reasoning_content` 写在 `model_calls.response_json.reasoning`，也会进 `run.reply_updated` 的库存 payload。公开帧里没有它。`/trace` 返回库存原行，不过这道过滤。

## 5. 正在生成的正文

正文不走模型到浏览器的直连。ANSWER（`backend/orchestrator/parent.py` 的 `on_text`）每收到一段增长中的文本，先问 `ReplyPace` 要不要落库，再调 `note_running_reply`：

- 仅当 run 仍是 `running` 时写入，状态不变。
- 决定写的时候，`agent_runs.output_json` 写成 `{text, generation_id, reasoning?}`。两次写入之间轮询看到的是上一份快照，最多落后 300ms。
- `text` 非空时再追加一条 `run.reply_updated`，于是触发 `NOTIFY`。空字符串只改 `output_json`，不追加事件，并且下一片段必须马上写，用来清掉页面上的旧字。
- 同一 `generation_id` 下，距上次不足 300ms 且新增不足 200 字，就不写。换了 `generation_id` 立刻写。流结束、开口改写之后，再强制写最后一次全文；和上一行相同则不重复。失败时补上被挡住的半截。

`generation_id` 标记这一次生成。worker 放弃一段失败的流时（`_abandon_running_reply`）换成新的 id、把 `text` 写成空。页面见到新 id 就丢掉上一段 token。

所以一次可见的增量是：worker 提交 `output_json` + `run.reply_updated` → `NOTIFY` → SSE 推出 `event: run.reply_updated`，`data` 里是当前累计全文，不是一个 delta。

## 6. 页面怎么消费

`frontend/src/api.ts` 的 `followRun`：

1. `GET /runs/{id}` 拿状态和 `output_json`，再 `GET /runs/{id}/events` 拿已有公开事件。
2. 状态已是 `succeeded`、`failed`、`cancelled`、`waiting_for_user` 就不再订流。`waiting_for_tasks` 不算结束，父 run 还要被唤醒。
3. 否则 `fetch` 流，按空行切帧，`parseSse` 读 `id` / `event` / `data`。以 `:` 开头的心跳行丢掉。序号去重后按 `sequence` 排序。
4. 流结束或临时网络/服务错误时指数退避重连，基准从 1 秒逐次加倍到 30 秒，加 0.8～1 倍抖动；有效 Retry-After 是下限。只有收到事件或心跳才重置退避，反复空连接不能重置。每次用当前最大 sequence 作为 after 续传，不重复绘制。401/403/404/422 等永久 4xx 立即停止；408/429 可退避。
5. 与流并行 GET /runs/{id}。流还活着且不在排队时每 5 秒一次，否则约每 800ms；临时失败也退避。SSE 收到终态事件会立刻叫醒这次轮询，但只在 GET 确认终态后返回，并补齐尾部事件。任何一路永久错误、用户取消或正常结束，都取消另一条请求，清理 reader、重连计时器和 abort 监听。

`Chat.tsx` 每次更新都做两件事：

- `buildTimeline`（`frontend/src/activity.ts`）把公开事件收成一棵树，`ActivityTimeline` 默认收起。规则见第 9.5 节。排队名次来自 `GET /runs` 的 `queue_ahead`，只出现在顶部状态里。
- 正文用 `liveReply`（`frontend/src/chat-live.ts`）合成一条：`output_json` 决定当前 `generation_id`（空字符串只改 output、用来清掉上一段），同一代里取 `output_json` 和最新 `run.reply_updated` 中更长的累计全文。新的 `generation_id` 清掉旧字，旧的回复事件不能把清空盖回去。

run 结束后，助手消息改从 `chat_sessions.history` 读。流式阶段看到的字还在 `output_json` 里，history 要等 `save_reply`。

## 7. 和另外两条通道不要混

| | SSE | `GET /runs/{id}` | `GET /runs/{id}/trace` |
|---|---|---|---|
| 读什么 | 公开 `run_events` | 当前状态、`output_json`、排队名次 | steps、全部事件（含内部、含私有字段） |
| 推还是拉 | 长连接 | 排队或断流时约 800ms，流健康时 5 秒；终态事件会提前叫醒 | 终态或排障时拉一次 |
| 漏了怎么办 | `after` 续传；15 秒回表 | 下一次轮询 | 再请求 |

Redis 不参与这条流。Celery broker、波次回合箱、会话锁都不是 SSE 的通道。

---

## 8. 现状问题（样本：2026-11-26 一条月报）

传输层没有问题。问题在事件语义和页面聚合。

样本：父 chat run `run_1ebd6692f8d34cd9bdc2b951be4eff52`，唯一子 run 是月报 `run_7445711a0c9c4833b04e9c8c9cccea72`。页面显示「步骤 · 52」，其中：

注：`data.sql`、`data.sql.revise`、`data.pick`、`data.score` 在当前代码里已没有出口，全库按 purpose 的计数含历史数据；现在查数只有 `data.react`。

| 来源 | 行 | 页面文案 |
|---|---|---|
| 父 run | `run.started` ×2（sequence 3、162） | 正在运行 |
| 父 run | `model.started`（`orchestrator.plan`） | 正在思考... |
| 父 run | `tool.started`（`report.draft`） | report.draft |
| 父 run | `run.waiting_for_tasks` | 正在执行任务 |
| 父 run | `tool.completed`（`report.draft`） | 已完成 report.draft |
| 父 run | `model.started`（`orchestrator.answer`） | 正在思考... |
| 父 run | `model.started` + `tool.completed`（`memory.fold`） | 正在思考... / 已完成 memory.fold |
| 父 run | `run.completed` | 回复结束 |
| 子 run 抄上来 | `model.started` × 41：`data.react` 17、`report.optional` 8、`report.write` 6、`report.review` 6、`code.fix` 4 | 全是「正在思考...」 |

子 run 实际还做了 6 次 `data.query`、3 次 `web_search`（三次都以 `tool.failed` 结束，`display` 是原始错误文本 `authentication HTTP 403 from bocha web-search`），另有 3 条 `step.failed`、3 条 `model.failed`（`report.optional` ×1、`code.fix` ×2）。这些聊天页全部看不到。

### 8.1 根因

| # | 现象 | 原因 |
|---|---|---|
| 1 | 满屏「正在思考...」 | `backend/llm/calls.py` 每次 `model.started` 都写死 `display: "正在思考..."`；`EVENT_DISPLAY` 里的兜底用不上。`purpose` 是私有字段，页面拿不到，没法区分每次在做什么 |
| 2 | 工具名漏出 | `gather.py` 派波时 `display` 写成 `tool_name`，绕过了 `TOOL_STARTED_DISPLAY`（「正在写报告」）。`tool.completed` / `tool.failed` 没有 `display`，页面拼「已完成 {工具名}」 |
| 3 | 一事件一行，没有层级 | started / completed 不配对；`projected_from` / `child_run_id` 页面不用；且如第 2 节所述，它们指向最初发出事件的 run，单靠它们还原不出树 |
| 4 | 子 run 的工具动作看不到 | `tool.*` 不抄到父 run。查数、检索在聊天页完全不可见 |
| 5 | 失败看不见 | `step.failed`、`model.failed` 不在公开集合；`model.failed` 的 payload 只有 purpose、model、status、token，没有失败原因 |
| 6 | 失败文案会漏原始错误 | `tool.failed` 的 `display` 现在是原始错误文本。这类事件如果发生在父 run 上，会原样进公开帧 |
| 7 | 重试和排队没有体现 | `run.retry_scheduled` 非公开；`run.started` 每次重新领取都写一条「正在运行」，页面上变成重复行 |
| 8 | 事件量大 | 全库 `run.reply_updated` 79,832 行（每行带累计全文）、`model.route_selected` 57,571 行（无 purpose、无 display，还会抄到每一层 owner）、`step.started` / `step.completed` 各约 4.5 万行。这几类占了绝大部分行数 |
| 9 | 失败的原始错误可能进公开帧 | 公开读只剔除顶层的 `PRIVATE_PAYLOAD_KEYS`，而 `tool.failed` 的 `error` 字段、`run.retry_scheduled` 里的整个 `error` 对象都不在其中 |

---

## 9. 改造目标与协议

### 9.1 页面要达到的样子

```text
收起（运行中）   ◐ 正在撰写月报 · 1 分 12 秒
收起（完成）     ✓ 已完成 · 3 项任务 · 2 分 40 秒

展开（示意，具体顺序以 fixture 为准）
✓ 拆解任务
▾ ✓ 生成报告                                    2 分 31 秒
    ✓ 规划月报结构
    ✓ 数据查询 ×6
    ! 联网检索未成功（服务暂不可用）×3
    ✓ 设计图表
    ✓ 提炼洞察
    ! 修复代码未成功 ×2
    ✓ 修复代码 ×2
    ✓ 撰写月报 ×6
    ✓ 审阅月报 ×6
✓ 整理回复
```

规则：

- 一行 = 一个 span（started / completed / failed 配成一对）。标签是「动词 + 对象」，运行中用进行时，完成后用完成时。
- 顶部只高亮一个：当前最深的运行中 span。没有运行中的 span 时显示状态：`queued` 显示「排队中，前面还有 N 个」，`waiting_for_tasks` 显示「正在执行任务」，已有正文在流出时显示「正在撰写回复」，其余显示「正在处理」。
- 没有标签的事件不画。不再用「正在思考...」兜底。
- 任务（`tool` span）是分组，它派出的子 run 的 model / tool span 挂在它下面。
- 合并规则见第 9.5 节。失败行永远不并入成功行。
- 失败行保留，用人话，不暴露原始错误、厂商名、HTTP 状态码。
- 终态时，仍在运行的 span 一律关闭。
- 完成后默认收起成一行摘要。历史 run（没有 `activity` 的事件）不回填，只显示终态摘要。

### 9.2 事件协议：`activity`

`display`（字符串）保留，值等于 `activity.label`，给旧页面和 `/events` 的老读者用。新增 `activity` 对象和两个顶层字段 `activity_key`、`error_kind`：

```json
{
  "display": "正在查询 2026-10 采购订单",
  "activity": {
    "span_id": "tool:t3",
    "parent_span_id": "tool:t1",
    "run_id": "run_7445…",
    "kind": "query",
    "status": "running",
    "label": "正在查询 2026-10 采购订单",
    "noun": "数据查询",
    "ts": 1795695503028
  }
}
```

| 字段 | 含义 |
|---|---|
| `span_id` | started / completed / failed 共用同一个。model：`model:{call_id}`；tool：`tool:{task_id}`；重试：`retry:{run_id}:{n}` |
| `parent_span_id` | 该事件所属 run 被派发时对应的 tool span，即 `tool:{该 run 的 input_json.task_id}`；顶层 run 为 `null`。投影时原样复制，页面靠它建树，不再靠 `child_run_id`（它指向最初发出事件的 run，还原不出层级） |
| `run_id` | 实际发出事件的 run。重试 / 清扫时只关闭这条 run 的未完成 span |
| `kind` | 决定图标：`plan` `think` `query` `search` `write` `check` `fix` `tool` `wait` `retry` |
| `status` | `running` / `done` / `failed` |
| `label` | 整行文案，服务端用模板拼好 |
| `noun` | 不含对象的短名，合并「×N」时用 |
| `ts` | 服务端写入时刻，epoch ms。SSE 帧里没有 `created_at`，耗时靠它算 |
| `activity_key`（顶层） | 仅 model 事件，写入时用来查注册表。取调用方传入的 schema 名，没有就等于 `purpose`。文案已经在 `label` 里，公开帧不带这个字段，只留在库里和 `/trace`。`purpose` 本身不改：路由表按 purpose 查，改了会影响换模型策略 |
| `error_kind`（顶层） | 仅 `model.failed` / `tool.failed` / `run.retry_scheduled`，取自 `classify`（见 retry.md 第 2.2 节）。公开 |

**谁来写：** 只在 `_write_event` 里统一生成（已有 `activity` 的投影副本不重建）。调用方只放原始素材：

- model：`call_model` 开头生成 `call_id`，`model.started`、`model.completed`、`model.failed` 都带它。额度用尽时只有 `model.failed`，也用同一个 id，页面直接按已失败的 span 建节点。另带 `activity_key`、`error_kind`。
- tool：`task_id`、`tool_name`、工具参数里的白名单字段。`tool.failed` 在工具包装处补 `error_kind`：先用 `classify`；MCP 等已有 `error_json.kind` 的直接取；都没有记 `tool_error`。
- 重试：`error_kind`，以及由 `available_at` 在写入时算出的等待秒数（只用于拼 `label`）。
- ledger 携带 `parent_span_id` 和 `run_id`。

调用方不再写 `display` / `activity` 文案：删掉 `calls.py` 的 `"正在思考..."` 和 `gather.py` 的 `display: tool_name`。

**公开帧里放什么：**

- 带 `activity` 的事件走白名单：`display`、`activity`、`error_kind`、`tool_name`、`task_id`、`projected_from`、`child_run_id`。其余字段一律不出公开帧。
- 其他事件（`run.reply_updated`、`run.failed` 等）沿用 `PRIVATE_PAYLOAD_KEYS` 黑名单，已按第 4 节补上 `error`、`error_json`、`traceback`、`exc_type`、`body`。
- 公开帧里不得出现原始错误文本，`available_at` 也不公开。

### 9.3 标签注册表

位置：`backend/services/activity.py`，入口 `build_activity(event_type, payload) -> dict | None`。返回 `None` 表示不进时间线。`activity_key` 在 `call_model` 里取这次传入的 schema 名（`schema["name"]`），没有 schema 就等于 `purpose`。月报调用点已经把 schema 传进 `qwen_json_async` / `deepseek_json_async`，不必再加一个参数。查找顺序：先 `activity_key`，没有命中再查 `purpose`，两边都没有才不画。`report_section`、`report_review`、`report_revise` 不是注册表的键，要落到 `report.write` / `report.review`，不能因为 schema 名不在表里就整行不画。

**模型：**

| activity_key | 运行中 | 完成 | noun | kind |
|---|---|---|---|---|
| `orchestrator.plan` | 正在拆解任务 | 已拆解任务 | 拆解任务 | plan |
| `orchestrator.answer` | 正在整理回复 | 已整理回复 | 整理回复 | write |
| `data.react` | 正在分析数据 | 已分析数据 | 数据分析 | think |
| `report_plan` | 正在规划月报结构 | 已规划月报结构 | 规划月报结构 | plan |
| `report_charts` | 正在设计图表 | 已设计图表 | 设计图表 | write |
| `code_wizards` / `code_wizard` | 正在提炼洞察 | 已提炼洞察 | 提炼洞察 | think |
| `report.write` | 正在撰写月报 | 已撰写月报 | 撰写月报 | write |
| `report.review` | 正在审阅月报 | 已审阅月报 | 审阅月报 | check |
| `code.fix` | 正在修复代码 | 已修复代码 | 修复代码 | fix |
| `po.extract` | 正在提取采购单信息 | 已提取采购单信息 | 提取采购单信息 | query |

**明确不画：** `memory.fold`、`session.title`、`report`（schema 对不上时的兜底）、`report.optional`（没有 schema 名时）、`po.claim`、`po.resolve`、`contract.extract`、`contract.select`、`contract.reflect`、`brand.query`、`brand.answer`、`translate`、`run.answer`、`session.tools`、`run.decide`。前一批靠外面那条工具 span（`po.draft` / `contract.read` / `brand.search` / `translate`）表示进度，调用期间顶部走第 9.1 节的兜底文案。`session.tools` 和 `run.decide` 只出现在路由表里，当前没有调用点，先不画。

测试要求：路由表里出现的每个 purpose 都必须在注册表里显式出现（有标签，或标为不画），新增 purpose 时强制做决定。

**工具（按 `tool_name`）：**

| tool_name | 运行中 | 完成 | noun | kind | 对象（白名单参数字段） |
|---|---|---|---|---|---|
| `report.draft` | 正在生成报告 | 已生成报告 | 生成报告 | tool | 报告期（如月份） |
| `data.query` | 正在查询 {对象} | 已查询 {对象} | 数据查询 | query | 查询主题 / 数据集名 |
| `web_search` | 正在联网检索 {对象} | 已联网检索 | 联网检索 | search | 检索关键词 |
| `brand.search` | 正在查询品牌资料 {对象} | 已查询品牌资料 | 查询品牌资料 | query | 品牌名 |
| `contract.read` | 正在读合同 {对象} | 已读合同 | 读合同 | tool | 合同名 |
| `po.draft` | 正在起草采购单 | 已起草采购单 | 起草采购单 | tool | — |
| `translate` | 正在翻译 | 已翻译 | 翻译 | tool | — |
| `exchange_rate` | 正在查询汇率 {对象} | 已查询汇率 | 查询汇率 | query | 币种对 |
| `send_email` | 正在发送邮件 | 已发送邮件 | 发送邮件 | tool | — |
| `memory.fold` | 不画 | | | | |

任务分组的标题优先用规划器给该 task 的 `title`（运行中和完成时都用这句，失败行仍用 noun）。没有 `title`，或 `title` 只是工具名时，用上表的注册表标签。

`noun` 是合并和失败文案用的短名，不含「正在 / 已」。失败行是 `{noun}未成功（{原因}）`，例如「联网检索未成功（服务暂不可用）」。成功行合并后是 `{noun} ×N`，例如「数据查询 ×6」。

各工具用哪个参数字段当「对象」，登记在注册表的 `target_fields` 里。硬性规则：只取白名单字段，不超过 24 个字符，超出截断加「…」，取不到就省略对象；绝不使用 SQL 原文、prompt、reasoning、token、各种 id、邮件正文。

**失败文案：** `{noun}未成功（{原因}）`，原因按 `error_kind`，表里没列的 kind（`circuit_open`、`bad_response`、`bad_request`、`content_filter`、`tool_error`、`database`、`permanent`、`unknown` 等）一律落到「调用失败」：

| error_kind | 原因 |
|---|---|
| `rate_limited` `server_error` `timeout` | 服务繁忙 |
| `network` | 网络不可用 |
| `dns` | 域名无法解析 |
| `capacity` | 排队等待资源 |
| `invalid_json` | 输出格式有误 |
| `quality_gate` | 质量检查未通过 |
| `budget` | 已达本次运行上限 |
| `authentication` `quota` `config` | 服务暂不可用 |
| 其余 | 调用失败 |

**run 级事件：**

| 事件 | 处理 |
|---|---|
| `run.retry_scheduled` | 新增公开，`kind=retry`。等待秒数 n 由 `available_at - now` 在写入时算出，不公开 `available_at`。文案：`rate_limited` / `server_error` / `timeout`：「模型服务繁忙，约 n 秒后自动重试」（n ≤ 1 时写「稍后自动重试」）；`capacity`：「正在排队等待模型资源」；`invalid_json`：「输出格式有误，正在重新生成」；`network` 和其他仍会重试的种类：「服务暂时不可用，自动重试中」。`dns` 不重试，没有这条事件，失败行用「域名无法解析」 |
| `run.requeued_by_sweeper` | 「任务中断，已自动继续」，`kind=retry` |
| `run.waiting_for_user` | 保留「等待确认」 |
| `tool.manual_review` | 保留「结果不确定，需要人确认」 |
| `run.failed` / `run.cancelled` | 保留「这次没有完成」/「已停止」 |
| `run.created` `run.started` `run.waiting_for_tasks` `run.completed` | 不画，只驱动状态。完成由顶部摘要体现 |

### 9.4 公开集合与投影的改动

- `PUBLIC_RUN_EVENTS` 增加 `model.failed`、`run.retry_scheduled`。
- `PROJECTED_CHILD_EVENTS` 增加 `tool.started` / `tool.completed` / `tool.failed` / `run.retry_scheduled`，**仅当 payload 带 `activity` 时才抄**。`tool.manual_review` 不抄。抄过去的副本原样保留 `span_id` / `parent_span_id` / `run_id`。
- 凡是统计父 run 上的事件数、工具调用数的地方（`/trace`、监控、测试），都要跳过带 `projected_from` 的副本，否则工具次数会算重。
- 公开读按第 9.2 节的黑名单加白名单处理。
- `model.route_*`、quality gate、`step.*` 仍不进聊天。路由和 quality gate 不抄到父 run，原事件留在发出方，监控只数原事件。`step.*` 继续抄。

### 9.5 前端

- 新建 `frontend/src/activity.ts`：`buildTimeline(events)` 纯函数，输入是已按 `sequence` 去重排序的**全量公开事件**，输出节点树和摘要（当前项、任务数、总耗时）。
- 新组件 `ActivityTimeline` 替换 `ActivityList` 和 `activitiesFromEvents`。默认收起成一行；展开后是树；失败行用警示色；运行中的行带流光和计时。
- 建树：按 `span_id` upsert，取同一 span 最新状态；用 `parent_span_id` 挂父节点，找不到父节点就挂根。
- 合并（对同一父节点下的子 span，按起始顺序，分三步）：
  1. 失败 span 按 (noun, 原因) 合并成一行，不要求相邻，位置在第一次出现处，显示「{失败文案} ×N」。
  2. 在剩下的序列里，相邻、同 noun、已完成的 span 合并成「{noun} ×N」。
  3. 运行中的 span 不合并。失败行永远不并入成功行。
  **暂时不做：** 成功行按 noun 跨位置合并。样本的起始顺序是查数和检索交错（查、搜、查、搜、查、搜，然后三连查）。失败行抽到第一次检索的位置之后，六次查数被切开，按本条相邻规则是「数据查询」加「数据查询 ×5」，不是示意图里的一行「数据查询 ×6」。示意图仍画目标样子，验收不以这一行 ×6 为准。
  合并行展开后可看到各个原始 span，子节点仍然可达。耗时取第一个的开始到最后一个的结束。
- 关闭未完成 span：根 run 终态时关闭全部；收到 `run.retry_scheduled` / `run.requeued_by_sweeper` 时，只关闭 `activity.run_id` 相同的未完成 span。
- 兼容：没有 `activity` 的事件忽略，只有 `run.failed` / `run.cancelled` / `run.waiting_for_user` / `tool.manual_review` 仍用旧 `display`。
- 幂等：断线重连后用 `?after=` 补拉得到的树，必须和一次性读完全部事件得到的树相同。
- 排队名次仍来自 `GET /runs` 的 `queue_ahead`，只显示在顶部状态里。

---

## 10. 改造计划

### 阶段 0：准备（已核对，结论已并入第 9 节）

已确认：

- `model.started` / `model.completed` 共用的是 `step_id`，而整段月报只有一个 step，所以必须新增 `call_id`。
- 派发的工具 `tool.started` 和 `tool.completed` / `tool.failed` 都有 `task_id`；子 run 的 `input_json` 里已有 `task_id`，不加列。
- `report.optional` 实际覆盖 `report_plan`、`report_charts`、`code_wizards` / `code_wizard` 三件事；`report` 只是兜底；`data.sql*`、`data.pick`、`data.score` 已无出口。
- `run.retry_scheduled` 的等待是 `available_at`（ISO 时间），payload 里还有整个 `error` 对象；`tool.failed` 的 `error` 字段也不在 `PRIVATE_PAYLOAD_KEYS` 里。

开工前的三项已经做完：

1. 样本的父 run、月报 run、以及月报派出的 6 个查数和 3 个检索，事件已导出到 `tests/fixtures/activity_report_20261126.json`。正文、prompt、reasoning、token、模型响应体都没有放进去；`run.reply_updated` 只留 `text_chars`。
2. `call_model` 拿得到 schema 名。`_call_model_once_open` 的参数里就有 `schema`，月报的 `plan_schema` / `chart_schema` / `code_wizard_schema` / `code_wizards_schema` 名字分别是 `report_plan`、`report_charts`、`code_wizard`、`code_wizards`。`activity_key` 用这个名字，不要另传，也不要回退成 `report.optional`。`section_schema`、`review_schema`、`revise_schema` 的名字是 `report_section`、`report_review`、`report_revise`，注册表没有这三行，查找要继续落到 `purpose`。
3. 六次查数（`q1`–`q6`）和三次检索（`s1`–`s3`）的工具 span，父节点都是 `tool:report_2025`。这是月报 run 的 `input_json.task_id`，也是父 chat run 上 `tool.started`（`report.draft`）的 `task_id`。查数子 run 里面的 `data.react` 挂在 `tool:q1` 这种自己的任务上，不直接挂月报。月报 run 自己收尾的那条 `tool.completed`（sequence 173）没有 `task_id`。

### 阶段 1：后端协议（兼容旧页面，已落地）

- 新增 `backend/services/activity.py`（注册表、`build_activity`、`target_fields`）。工具行带 `noun` 和 `kind`，短名见第 9.3 节，失败文案和「×N」都用这个短名。
- `_write_event` 统一调用 `build_activity`；删除 `calls.py` 的 `"正在思考..."` 和 `gather.py` 的 `display: tool_name`；`tool.failed` 的 `display` 改由注册表生成。
- `call_model` 开头生成 `call_id`；写入 `activity_key`、`error_kind`；额度用尽的 `model.failed` 也带 `call_id`。
- 工具包装处补 `error_kind` 和白名单参数字段；重试事件由 `available_at` 算等待秒数。
- ledger 携带 `parent_span_id`（`tool:{input_json.task_id}`）和 `run_id`。
- 调整 `PUBLIC_RUN_EVENTS`、`PROJECTED_CHILD_EVENTS`（第 9.4 节）；`PRIVATE_PAYLOAD_KEYS` 补键；`list_events` 对带 `activity` 的事件改白名单。
- 去掉 `run.waiting_for_tasks` 和 `run.started` 的 `display`。
- 统计事件数、工具调用数的地方跳过 `projected_from` 副本。
- 测试：
  - 路由表里每个 purpose 在注册表里都有明确结果（有标签或不画）。
  - 公开帧不含 `PRIVATE_PAYLOAD_KEYS`，不含 `error`、`traceback`、原始错误文本；带 `activity` 的事件只含白名单字段。
  - 回放 fixture：每个 span 有唯一的 `span_id`，`parent_span_id` 能连到树根。
  - `model.started` / `model.completed` 配对；额度用尽的 `model.failed` 单独成 span。

阶段 1 单独上线时，旧页面行数基本不变，但文案已是具体内容；建议和阶段 2 连着发。

### 阶段 2：前端时间线（已落地）

- 新增 `activity.ts` 和 `ActivityTimeline`，替换 `ActivityList`（第 9.5 节）。
- 用 fixture 写 reducer 单元测试：树形、两步合并、失败行、终态关闭、重试关闭、重连幂等。

### 阶段 3：事件量（已落地）

- `run.reply_updated` 由 `ReplyPace` 节流：换 `generation_id`、距上次满 300ms、或新增满 200 字才写；完成时一定写最后一次。空字符串只改 `output_json`。`output_json` 和事件一起节流，轮询最多落后 300ms。
- `model.route_selected` / `model.route_fallback` / `model.quality_gate_failed` 已从 `PROJECTED_CHILD_EVENTS` 移除。`/trace` 读的是被请求那次 run 的原行，监控计数本来就跳过 `projected_from`。路由预算（`model.completed` 与 quality gate）按发出方自己的事件算，不靠父 run 上的抄本。`step.*` 仍抄。
- 终态不删除中间的 `run.reply_updated`。reasoning 全文在 `model_calls.response_json.reasoning`，`/trace` 仍能看到节流后留下的几段快照。删行会让 sequence 出现空洞。
- 样本 fixture（`activity_report_20261126.json`）共 514 条事件，作为改前计数。其中 `model.route_selected` 105 条，60 条是抄本（父 run 42、中间层 18），改后不再写。父 run 上 `run.reply_updated` 46 条，字数从 1 增到 209，按字数门槛大约会收成开头、跨过 200 字、收尾这几条；若片段间隔超过 300ms 则会多一些。没有重跑这条月报，所以没有改后的实测行数。

### 阶段 4：可选增强（已落地）

- 规划器每个 task 多一个短 `title`。时间线上该任务这一行用它做分组标题；缺失、或写成工具名时，回退到注册表标签。失败行仍用 noun，不把标题写进错误文案。旧计划没有 `title`，行为与以前相同。
- `followRun` 的正文收成 `liveReply` 一条。SSE 仍是事件通道。轮询只补状态、排队名次和 `output_json`：流健康且不在排队时 5 秒一次，否则约 800ms。终态事件叫醒轮询，返回仍以 GET /runs 的状态为准。

### 暂缓

- 成功行按 noun 跨位置合并。规则和样本顺序见第 9.5 节。这次不改合并算法，验收不要求示意图里的一行「数据查询 ×6」。

---

## 11. 验收

用 fixture 回放样本，并用一次真实月报 run 复核：

- 默认只显示一行摘要；展开后第一层不超过 10 行，不再有 52 行平铺。
- 任何一行都不含：「正在思考...」、`a.b` 形式的原始工具名、`HTTP`、`traceback`、厂商名。
- 样本里的 3 次联网检索失败显示为一行「联网检索未成功（服务暂不可用）×3」（失败行跨位置合并，不依赖相邻）。
- 六次数据查询按第 9.5 节的相邻规则显示，允许被检索失败行切开。一行「数据查询 ×6」暂时不做。
- `code.fix` 的失败和成功各自一行（失败 ×2、成功 ×2），失败行不并入成功行。
- `report_plan`、`report_charts`、`code_wizards` 各自显示自己的标签，不出现统一的「补充分析」。
- 终态后没有仍在「运行中」的行。
- 模拟 429 重试：出现一行重试提示，重新领取后不出现重复的「正在运行」。
- 断线重连后，时间线与一次性读完事件的结果一致。
- 旧 run（没有 `activity` 的事件）打开时不报错，只显示终态摘要；`run.failed` / `run.cancelled` 仍正常显示。
- 公开帧断言：不含 `error`、`error_json`、`traceback`、`exc_type`、`activity_key`，带 `activity` 的事件只含白名单字段。
- 父 run 上的工具调用计数不因投影副本而翻倍。

## 12. 不动的部分

- 先落库再推、`sequence` 单调递增、`pg_notify` 失败靠 15 秒回表补、`after` 续传、终态关流。
- `/trace` 返回库存原行、不过滤。
- `purpose` 字段本身和路由表。
- `generation_id` 与正文覆盖规则。
- 鉴权、404 在首字节之前返回、Redis 不参与这条流。

## 13. 代码位置（本次会改到的）

| 文件 | 改什么 |
|---|---|
| `backend/services/activity.py`（新） | 注册表、`build_activity` |
| `backend/services/run_names.py` | `PUBLIC_RUN_EVENTS`、`PROJECTED_CHILD_EVENTS`、`PRIVATE_PAYLOAD_KEYS`、`TOOL_STARTED_DISPLAY` 迁移 |
| `backend/db/database/run.py` | `_write_event` 调用 `build_activity`；`_append_event` 投影规则；事件计数跳过副本 |
| `backend/llm/calls.py` | 去掉写死的 display；`call_id`、`activity_key`、`error_kind` |
| `backend/orchestrator/gather.py` | 去掉 `display: tool_name`；ledger 带 `parent_span_id`；工具白名单参数 |
| 工具包装（`tool.failed` 的写入处） | 补 `error_kind` |
| `backend/orchestrator/parent.py` | 阶段 3：`on_text` 节流 |
| `backend/services/run_service.py` | `list_events`：黑名单补键，带 `activity` 的事件走白名单 |
| `backend/resilience/` | 只读：`error_kind` 取自 `classify` |
| `frontend/src/activity.ts`（新） | `buildTimeline` |
| `frontend/src/format.ts` | 移除 `activitiesFromEvents` |
| `frontend/src/pages/Chat.tsx` | `ActivityList` → `ActivityTimeline` |
| `frontend/src/api.ts` | 阶段 4：`followRun` 收敛 |
