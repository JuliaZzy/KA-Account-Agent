# 聊天进度与 SSE

页面只需订阅聊天父 Run。worker 将事件写进 PostgreSQL，API 通过 SSE 顺序推送已提交的公开事件。浏览器断开连接时，[后台任务](runtime.md)继续执行。

## 三种读取方式

下列接口按[当前用户的经销商范围](runtime.md#账本与身份)读取同一条 Run。

| 请求 | 返回内容 | 用途 |
|---|---|---|
| `GET /api/runs/{id}/events`、`GET /api/runs/{id}/events/stream` | 已过滤的历史事件、后续 SSE 帧 | 补读和实时更新 |
| `GET /api/runs/{id}` | 当前状态、`output_json`，排队时还有 `queue_ahead` | 核对终态、排队名次和正文代次 |
| `GET /api/runs/{id}/trace` | 步骤、调用与诊断事件，可含内部字段 | 排障时按发起调用的 Run 查详情，不直接作为聊天页事件源 |

## 写入、投影和公开范围

[`_write_event`](../../backend/db/database/run.py) 锁住当前 Run，在同一事务内按 `max(sequence) + 1` 追加事件。唯一约束是 `(run_id, sequence)`。`pg_notify('run_events', run_id)` 只传任务标识。通知放在保存点内，通知失败仍可以提交事件。

事件是否写到父 Run、是否通过公开接口返回、页面是否画一行，是三个分别判断的问题。对照 [`run_names.py`](../../backend/services/run_names.py) 的 `PROJECTED_CHILD_EVENTS`、`ACTIVITY_GATED_EVENTS`、`PUBLIC_RUN_EVENTS`。

| 事件 | 沿 `owner_run_id` 向上投影 | 公开返回 |
|---|---|---|
| `step.started`、`step.completed` | 是 | 是 |
| `step.failed` | 是 | 否 |
| `model.started`、`model.completed`、`model.failed` | 是 | 是 |
| `tool.started`、`tool.completed`、`tool.failed` | 有 `activity` 才投影 | 是 |
| `run.retry_scheduled` | 有 `activity` 才投影 | 是 |
| `tool.manual_review` | 否 | 是 |
| `run.created`、`run.started`、`run.waiting_for_user`、`run.waiting_for_tasks` | 否 | 是 |
| `run.requeued_by_sweeper`、`run.reply_updated`、`run.completed`、`run.failed`、`run.cancelled` | 否 | 是 |
| 模型路由、质量检查、`run.enqueued`、`run.resumed`、`run.cancel_requested` 等内部事件 | 否 | 否 |

[`_append_event`](../../backend/db/database/run.py) 给每层 owner 写一份副本，用各自的序号，保留原始 `activity`。`projected_from` 和 `child_run_id` 始终指最初发出事件的 Run，无法单靠这两个字段还原中间层。已经投影的副本不再重复投影。标题任务独立于聊天调度树。

派波和收结果时，父任务也会直接产生 `tool.started`、`tool.completed` 或 `tool.failed`。统计真实调用数应查调用账本，按事件统计时须排除投影副本，不能把每层看到的事件相加。

### 公开数据

[`list_events`](../../backend/services/run_service.py) 先筛公开事件，再由 `_public_event` 处理载荷。

- 有 `activity` 时只保留顶层的 `display`、`activity`、`error_kind`、`tool_name`、`task_id`、`projected_from`、`child_run_id`。
- 其余事件按 `PRIVATE_PAYLOAD_KEYS` 移除顶层的提示词、推理、用量、原始异常、堆栈、响应正文、内部调度时间等字段。

新增事件要同时检查事件集合与字段过滤。顶层过滤不会自动清理任意嵌套对象。`activity` 应由后端只用允许公开的内容组装。

## 进度条用的 activity

[`build_activity`](../../backend/services/activity.py) 在写事件时生成活动对象。以下是 PLAN 开始时的载荷示例。

```json
{
  "display": "正在拆解任务",
  "activity": {
    "span_id": "model:example",
    "parent_span_id": null,
    "run_id": "run_example",
    "kind": "plan",
    "status": "running",
    "label": "正在拆解任务",
    "noun": "拆解任务",
    "ts": 1795651200000
  }
}
```

`span_id` 将开始、成功或失败事件配成一项。`parent_span_id` 表示活动层级，`run_id` 标记发起者。`kind` 决定图标，`status` 为 `running`、`done` 或 `failed`。`label` 是当前文案，`noun` 是合并同类项时使用的短名。`ts` 为毫秒时间戳。

| 活动 | 标识和显示规则 |
|---|---|
| 模型 | `model:{call_id}`。一个步骤可含多次模型调用，不能用 `step_id` 配对。按 schema 名或用途查 `MODEL_LABELS`。未匹配标签或属于 `HIDDEN_PURPOSES` 时不画。失败后仍会修复的 `will_retry` 事件不画成最终失败 |
| 工具 | 优先 `tool:{task_id}`，缺少任务标识时用 `tool:{tool_call_id}`。优先显示可用的任务标题，失败时按短名和错误类别显示。采购草稿标题不得暗示已经提交 |
| 重试 | `retry:{run_id}:{index}`，清扫恢复使用 `sweeper` 后缀。失败类型和预计等待转成说明，原始异常不作为活动文案 |

[`buildTimeline`](../../frontend/src/activity.ts) 对事件去重排序，用 `span_id` 更新节点，按 `parent_span_id` 挂接。父节点缺失或指向自己时挂到根。同一父节点下，失败项按短名和原因合并，已完成的成功项仅合并相邻同类项。运行中项各自展示。展开合并行仍能查看原始子项。

重排或清扫恢复时只关闭对应 Run 尚未结束的活动，根任务到终态时关闭全部。没有 `activity` 的旧事件只为失败、取消、等待用户和人工复核保留 `display` 兼容展示。`run.created` 不会独自画出一行进度，排队名次来自状态接口。

## 游标与断线重连

[路由](../../backend/routes/runs.py)先校验身份和访问范围，在发送首字节前即可返回 404。查询参数 `after` 优先于 `Last-Event-ID` 请求头，缺省从 0 开始，非法或负数游标返回 422。只返回 `sequence > after` 的公开事件。因为内部事件也占序号，公开序号可能有间隔。

[`iter_event_stream`](../../backend/services/run_stream.py) 先补读已有事件，再开独立 psycopg 连接执行 `LISTEN run_events`。收到本任务通知或等待满 15 秒时再按游标查表。因此首批查询到开始监听之间漏掉的通知，也能在下一次查表时补上。

```text
id: 42
event: run.reply_updated
data: {"generation_id":"example","text":"本月订单"}

```

帧中的 `data` 是公开载荷。超时且无新行时服务器发送 `: heartbeat` 注释，不占序号。推出成功、失败或取消事件后服务器关闭流。`waiting_for_user` 不属于服务器终态。

[`followRun`](../../frontend/src/api.ts) 使用带用户请求头的 `fetch`。先获取状态和已发生的事件，再并行订阅与轮询。

1. 按 `sequence` 去重排序，用最大已收序号重连。连接健康且不在排队时约每 5 秒轮询一次，排队或断流时约每 800 毫秒一次。
2. 流结束或跟踪期间遇到临时错误时按 1 秒起、30 秒封顶的指数退避重连，加入 0.8 至 1 倍随机抖动。有效 `Retry-After` 是下限。收到事件或心跳才重置流的退避。
3. 除 408 和 429 外的 4xx 会结束跟踪。终态或等待用户的事件会唤醒轮询，按状态接口确认后补齐尾部事件，取消另一路请求。`waiting_for_tasks` 仍继续跟踪。
4. 切走聊天或中止请求只停止本地监听。真正停止任务要调用 `POST /api/runs/{id}/cancel`。

## 正文为什么不会串到上一次重试

[`ReplyPace`](../../backend/orchestrator/reply_pace.py) 控制累计正文的写入频率。首次文本、切换 `generation_id`、距离上次满 300 毫秒或新增至少 200 字时写入。完成时再核对一次最终全文。清空正文立即更新 `output_json`，不追加空文本事件，下一次非空文本立即写。

`run.reply_updated` 携带截至此刻的累计全文。[`liveReply`](../../frontend/src/chat-live.ts) 先用 `output_json` 判断代次。同一代取状态快照与最新事件中较长的文本。新代次替换旧正文，旧事件不能把已清空的文字补回来。完成后的消息从 `sessions.history` 读取。

## 维护与回归

新增模型用途时，在标签表中明确显示方式或登记隐藏。新增工具时核对标题和可公开的参数。修改投影或重连时，用同一批事件分别做完整加载和分段补读，两次得到的活动树与正文应一致。

后端检查见[事件接口](../../tests/test_run_api.py)、[活动标签](../../tests/test_activity.py)和[历史样本回放](../../tests/test_activity_fixture.py)。前端检查见[订阅](../../frontend/src/api.test.ts)、[节点合并](../../frontend/src/activity.test.ts)和[正文代次](../../frontend/src/chat-live.test.ts)。
