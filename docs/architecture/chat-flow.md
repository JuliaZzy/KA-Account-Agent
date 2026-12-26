# 一条聊天消息如何变成回复

以「查本月订单总额，再把查询结果翻译成英文」为例。这句话会经过一条聊天父 Run 和两项有依赖的任务。从头到尾，页面跟踪的都是最初返回的 `run_id`。

[生命周期图](diagrams/run-lifecycle.html) · [模型与工具调用图](diagrams/agent-call-paths.html) · [架构总览](overview.md)

```mermaid
sequenceDiagram
    participant UI as 聊天页
    participant API as API
    participant DB as PostgreSQL
    participant W as 父任务 worker
    participant C as 子任务 worker
    UI->>API: 提交消息
    API->>DB: 写入父 Run、创建事件和 outbox
    API-->>UI: 202，返回 run_id
    UI->>API: 订阅父 Run 事件
    W->>DB: 根据投递消息认领父 Run
    W->>W: PLAN，检查公司和任务依赖
    loop 每一波就绪任务
        W->>DB: 创建子 Run，父 Run 进入等待
        C->>DB: 认领并执行，写回任务结果
        C->>DB: 结果到齐后重新入队父 Run
        W->>DB: 重新认领并读 checkpoint
    end
    W->>DB: ANSWER，持续写入正文快照
    API-->>UI: SSE 推送进度和正文
    W->>DB: 保存本轮对话，再提交终态
    API-->>UI: 终态事件，页面核对最终状态
```

图中省略了每次入队后的 dispatcher 和 Celery。每次认领都可能由不同的进程完成。SSE 从订阅时就开始补读，贯穿整个过程。

## 1. 接收消息

[消息接口](../../backend/router/session_router.py)检查会话归属、消息和附件，然后调用 [enqueue_chat_run](../../backend/services/chat_run.py)。空标题的会话先用第一条消息或文件名填上临时标题。

通过创建频率、积压和组织预算检查后，数据库一次提交三项内容。

- `agent_runs` 保存排队状态和这次请求的 `input_json`。
- `run_events` 追加 `run.created`。
- `outbox_jobs` 登记待投递的 `execute_run`。

接口返回 `202` 和 `run_id`，此时原文还没有追加到 `sessions.history`。看到 `run.created` 只能确认创建成功。需要标题精修时，系统另排一条独立任务，不阻塞聊天。

## 2. 开始执行

[dispatcher](../../backend/services/dispatcher.py) 把到期的 outbox 消息发布给 Celery。worker 收到标识后调用 [work_once](../../backend/services/run_worker.py)，先在 PostgreSQL 认领，再申请并发名额。已被认领或已经结束的任务不会重复执行。

同一会话里，前一轮聊天正在执行或还在等子任务时，下一轮留在队列。不同会话可以并行。队列选择、租约和容量限制见[运行时](runtime.md)。

## 3. 制定计划和核对权限

父任务读取会话、最近对话、摘要和可见备忘。PLAN 提取任务、依赖和公司名称。代码核对当前页面的合作关系，再决定哪些任务可以执行。

本例里查询先执行，翻译依赖查询结果。其他常见分支如下。

| 输入或结果 | 接下来发生什么 |
|---|---|
| 只打招呼，鉴权放行 | 跳过子任务，直接 ANSWER |
| 点名另一家有合作的品牌 | 固定回复提示切换页面，跳过派发和 ANSWER |
| 公司查不到或没有合作关系 | 返回相同的固定话术，避免泄露公司是否存在 |
| 多次纠正后计划仍不可用 | 不派任务，将计划失败的事实交给 ANSWER，不能声称已完成查询 |

任务格式、校验、拒绝和降级细节见[聊天编排](orchestrator.md)。

## 4. 执行查询，再翻译

[dispatch_wave](../../backend/orchestrator/gather.py) 先在 Redis 初始化本波计数，再用 `commit_task_wave` 一次写入子任务、outbox、父任务的 checkpoint 与等待状态。提交成功后才投递。父任务进入 `waiting_for_tasks` 并释放租约。

[execute_task](../../backend/services/task_run.py) 执行 `data.query`，把结果交给 `finish_child`。先写入父任务的 checkpoint，再更新 Redis。波次计数归零后，父任务重新入队。

父任务再次认领时读回已完成的查询，用其结果准备翻译参数，派出第二波。若最初还有独立的汇率查询，它可以和第一波查数同时入队。子任务不直接追加聊天记录。

## 5. 写入回复

任务结束后，ANSWER 读取成功、失败和跳过的结果。生成中的累计正文写入 `output_json`，由[事件流与轮询](sse.md)送到页面。前端可以在历史消息落库前展示回复。

父任务在会话锁内重新读取会话，调用 [save_reply](../../backend/orchestrator/speak.py) 一次追加用户原文和助手消息。已经保存过同一 `run_id` 时跳过重复写入。旧消息达到阈值时另排[摘要任务](memory.md)，本轮无需等待摘要完成。

最后由 worker 收到执行结果并提交终态。回复能正常保存时，个别子任务失败仍可能得到一条说明缺失内容的回复。核对业务是否成功还要看对应的子任务结果。

## 6. 从哪里继续查

| 现象 | 入口 |
|---|---|
| 已拿到 `run_id`，尚未开始 | [排队、投递与认领](runtime.md) |
| 父任务一直等待 | [波次结果](orchestrator.md)和[超时对账](errors.md) |
| 刷新后恢复显示，实时进度缺失 | [事件游标、投影与断线重连](sse.md) |
| 看到重试、限流、死信或外部操作结果不明 | [错误处理与恢复](errors.md) |

关闭页面只会中断当前订阅。需要停止任务时，用户应点击停止，页面会调用 `POST /api/runs/{id}/cancel`。
