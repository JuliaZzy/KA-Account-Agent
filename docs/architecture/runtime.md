# Run 运行时

Run 是一次可独立认领、记录和恢复的工作。一次聊天通常对应一个聊天父 Run、若干子 Run，首轮还可能有一个独立的标题 Run。消息如何拆成任务见[聊天编排](orchestrator.md)，投递或执行失败后如何恢复见[错误处理](errors.md)。

## 账本与身份

用户看到的对话在 `sessions.history`。助手消息带 `run_id`，可回查下列 [PostgreSQL 账本](../../backend/db/orm/run.py)。

| 表 | 记录 | 典型用途 |
|---|---|---|
| `agent_runs` | 当前状态、输入输出、租约、预算、`trace_id` 和任务关系 | 判断谁在执行、是否超时 |
| `agent_steps` | 一次规划、模型步骤、工具步骤或历史写入 | 定位慢或失败的阶段 |
| `run_events` | 单个 Run 内按 `sequence` 递增的事件 | [SSE 续传和轨迹](sse.md) |
| `checkpoints` | 每次可恢复的进度快照 | 找出已完成的计划、任务和最终回复 |
| `model_calls`、`usage_records` | 模型调用、用量来源和费用 | 跟踪候选切换、预算与未知用量 |
| `tool_calls` | 参数、结果、错误和幂等键 | 判断外部操作能否安全继续 |
| `audit_logs` | 状态转换、副作用、人工处置 | 追查操作人和原因 |
| `outbox_jobs` | 需要投递的消息、发布时间和次数 | 区分尚未发布与已发布未认领 |
| `dead_letter_jobs` | 终止原因、处置状态、重放关联 | [死信处置与重放](errors.md#死信处置与重放) |

`org_id` 对应经销商。会话、合同、报表等业务数据另有合作关系范围。[Run 路由](../../backend/routes/runs.py)的 `get_current_user` 按 `X-User-Id` 查用户，从用户记录取经销商。未知用户返回 401，跨经销商读取 Run 返回 404。当前桌面提交这个用户标识，单靠该请求头无法验证登录身份。

- `owner_run_id` 指直接派发任务的 Run。它决定等待、结果回写、截止时间与取消传播。
- `parent_run_id` 追溯重跑、死信重放或独立标题任务的来源。它不建立等待关系。
- `replay_source_run_id` 让重放任务树可追查原操作的幂等记录。

## 状态机

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: 认领
    running --> waiting_for_tasks: 提交一波子任务
    waiting_for_tasks --> queued: 波次完成或对账后唤醒
    running --> waiting_for_user: 暂停等用户
    waiting_for_user --> queued: 恢复
    running --> queued: 重排、容量等待或清扫
    running --> succeeded: 完成
    running --> failed: 失败
    waiting_for_tasks --> failed: 超过期限
    waiting_for_user --> failed: 超过期限
    queued --> cancelled: 取消
    running --> cancelled: 响应取消请求
    waiting_for_user --> cancelled: 取消
    waiting_for_tasks --> cancelled: 取消
```

[允许的转换](../../backend/db/database/support.py)限定了状态边。[`_transition`](../../backend/db/database/run.py)在锁内更改状态并写事件和审计。进入等待或终态会释放运行租约。从等待状态恢复时，同一事务作废此前仍为 `pending` 或 `dispatched` 的执行消息，再写新 outbox。只有实际标记派发成功的消息才留下 `run.enqueued`。[恢复与取消回归](../../tests/test_run_api.py)分别覆盖了初次已投递和未投递的情况。终态不能改回运行中。

`run.created` 表示创建已提交。`run.started` 表示进入 `running`。清扫超期的排队任务时，代码可能先从 `queued` 进入 `running` 再关闭，所以哪怕看到这两条事件，也要看步骤和调用表才能确认是否执行过模型或工具。

`since_yield_seconds` 记录从等待子任务到父任务重新入队的时间。`seat_wait_seconds` 记录这次入队到再次被领走的时间。另见[监控口径](overview.md#监控口径)里的首次排队时间。

## 投递与认领

1. [`enqueue_chat_run`](../../backend/services/chat_run.py) 单独处理临时标题，完成准入检查后，同一事务写聊天 Run、`run.created` 和 outbox。
2. [`dispatch_pending`](../../backend/services/dispatcher.py) 选择到期的 pending 行，根据可用容量决定是否发布。向 broker 发送在数据库事务外进行，发布后再记 `dispatched`。这两个动作之间中断可能产生重复消息。
3. [`execute_run`](../../backend/celery/tasks.py) 给每次认领生成独立的 `lease_owner`。[`work_once`](../../backend/services/run_worker.py) 先通过 `claim_chat_turn` 锁定 `queued` 行，成功切到 `running` 后再取得 Redis 并发名额。名额不足时 `park_for_capacity` 将任务放回数据库。非排队任务收到重复消息时跳过。
4. 执行中定期续租。[`run_with_control`](../../backend/services/run_execution.py) 监测取消和期限。执行完毕、等待或重排后释放本次占用的并发名额。

### 队列分工

| 队列 | 消费者 | 承担的任务 | Compose 默认并发 |
|---|---|---|---|
| `ka_account` | `worker` | 聊天、报表等默认类型 | 5，`KA_WORKER_CONCURRENCY` |
| `ka_account.child` | `child-worker` | `run_type=data` 或 `tool`，包括查数、搜索和翻译 | 4，`KA_CHILD_WORKER_CONCURRENCY` |
| `ka_account.title` | `title-worker` | `run_type=open`，精修标题和标签 | 2 |

[`delivery_for`](../../backend/services/dispatcher.py) 先按类型分流。在默认队列里，等子任务返回的父任务用 `lane=resume`，通常走优先级 0。已有两个高优先级任务排队时，恢复任务改走 9，和新请求一致。等待用户后恢复的任务没有这项优先权。消费者配置见 [compose.yaml](../../compose.yaml)。

[标题任务](../../backend/services/session_title.py)与聊天并行，按 `title:{session_id}` 去重。完成聊天时可补排。标题不占普通 Run 的并发名额，顶层聊天达到全局上限的八成时会暂缓。用户已修改标题时跳过覆盖。标题事件不投影到聊天页。

### 同一会话的互斥

- PostgreSQL 在认领 `chat` 时锁住会话行。已有同会话的 `chat` 处于 `running` 或 `waiting_for_tasks` 时，另一轮无法同时认领。子任务可以并行。
- [`hold_session`](../../backend/turn_lock.py) 保护重读并写回会话的短区间，例如保存回复、采购确认。它不覆盖规划和工具执行。
- PostgreSQL 的 Run 租约只属于这次认领。默认租期 5 分钟，每分钟续一次。续租、重排、暂停、派波和执行收尾要在锁内验证状态、所有者和有效期。过期的 worker 不能借用新所有者的租约写回。

## 容量与执行预算

[`limits`](../../backend/services/entry_guard.py) 提供本地默认值。排查时同时核对环境覆盖、实际进程并发和供应商限额。

| 层次 | 默认范围 | 配置 |
|---|---|---|
| 每分钟的创建请求 | 经销商 1000，用户 200 | `KA_ACCOUNT_RATE_CREATE_ORG`、`KA_ACCOUNT_RATE_CREATE_USER` |
| 每分钟的读取请求 | 经销商 10000，用户 2000 | `KA_ACCOUNT_RATE_READ_ORG`、`KA_ACCOUNT_RATE_READ_USER` |
| 每用户未结束的根任务 | 普通 12，报表类 5 | `KA_ACCOUNT_QUEUE_USER`、`KA_ACCOUNT_QUEUE_REPORT` |
| Run 并发 | 全局 100，经销商 10，用户 5 | `KA_ACCOUNT_GATE_GLOBAL`、`KA_ACCOUNT_GATE_ORG`、`KA_ACCOUNT_GATE_USER` |
| 模型并发 | 每个供应商标识 32 | `KA_ACCOUNT_GATE_MODEL` |
| 容量等待 | 普通 120 秒，报表类 900 秒 | `KA_ACCOUNT_CHAT_WAIT_SECONDS`、`KA_ACCOUNT_REPORT_WAIT_SECONDS` |
| 组织日预算 | token 和费用均默认不限 | `KA_ACCOUNT_ORG_DAILY_TOKENS`、`KA_ACCOUNT_ORG_DAILY_COST_CENTS` |

`report`、`review`、`revise` 属于报表类。容量等待超限、排队补投和任务到期各有独立判断，见[清扫流程](errors.md#租约与清扫)。

### 时长和停止

[`run_policy.py`](../../backend/run_policy.py) 是各类 Run 的默认调用次数、token 和时长预算来源。`deadline_at` 从创建时开始计算，子任务取本身与上游截止时间中较早的一项。排队、等待用户或下游、重排和续租都不会延长它。

`POST /api/runs/{id}/cancel` 对运行中的任务设置取消标记，对排队或等待中的任务直接取消。父任务终止或请求取消时，同一事务关闭未执行后代，并要求运行中的后代停止。协程清理需要时间，同步 SDK 线程还要等待传输超时。取消无法撤回已经发出的外部操作。

[`finalize_run`](../../backend/services/run_finalize.py) 在数据库提交后按实际终态通知父任务、尝试补排标题、记录失败的聊天轮次。通知失败时由后续清扫对账。要求见[不变量 I-2 至 I-6](../INVARIANTS.md#i-2-互斥只靠数据库状态转换)。

### 模型路由与记账

[`routing.py`](../../backend/llm/routing.py) 按用途设置候选、局部预算和质量检查。PLAN、ANSWER 优先使用 Qwen，并可按策略切换到 DeepSeek。未登记的非空用途保留调用方指定的首选模型。质量检查项没有注册时按失败处理。`model.route_selected`、`model.route_fallback` 和 `model.quality_gate_failed` 在调用所属的 Run 上可查。

[`calls.py`](../../backend/llm/calls.py) 在调用前检查已有用量。以下三种上限分开核算。

- **Run 预算**累计该 Run 已记账的输入和输出，缓存命中不从 token 总数中扣除。子任务各自记账。embedding 发送前原子预留调用次数。
- **路由预算**按同一 Run、同一用途的已完成调用统计输出 token。成功次数剔除质量检查拒绝的调用。
- **组织日预算**跨同一经销商的 Run 汇总用量和费用。

为让剩余额度不足的对话仍能交代结果，`orchestrator.answer` 跳过上述模型次数、token、组织额度和路由预算检查，仍受运行控制约束。`memory.fold` 只豁免 Run 的累计 token 检查，使用[折叠任务自己的时限](memory.md)。两者照常记账。

已发出 `model.started` 的调用被取消时，用同一 `call_id` 关联 `model.failed` 和调用记录，标注 `cancelled=true`。用户取消记 `RUN_CANCELLED`，超期记 `COST_BUDGET_EXCEEDED`。取不到完整用量时记 `usage_source=unknown`，计数字段的 0 不代表厂商免费。取消本身不触发换模型、重试或熔断。

## 工具、幂等与确认

[`session_tools.py`](../../backend/services/session_tools.py) 注册工具及超时。[`execute_task`](../../backend/services/task_run.py) 准备计划参数，复用已保存结果，再由 [`execute_tool`](../../backend/services/tool_execution.py) 执行一次。同步调用被隔离到线程，取消或超时后要等线程真正退出，避免与下一次执行重叠。

| 工具 | 调用时限 | 边界 |
|---|---|---|
| `web_search`、`translate`、`exchange_rate` | 30 秒 | 查询或转换 |
| `data.query`、`brand.search` | 120 秒 | 读取当前业务范围内的数据 |
| `po.draft`、`contract.read`、`report.draft` | 300 秒 | 起草或抽取。正式业务写入另走确认接口 |
| `send_email`、已注册的 MCP 写操作 | 30 秒、60 秒 | 注册为有副作用并要求幂等 |

计划内副作用先按 `{tool_name}:{owner_run_id}:{task_id}` 认领 `tool_calls`，再在事务外执行。已有成功记录时复用结果，遗留的 `running` 记录按 `response_lost` 处理。工具结果、步骤结束和相应审计一起保存。关于未知结果见[人工核查](errors.md#死信处置与重放)。

**确认边界。** 采购确认由 [`service.confirm`](../../backend/service.py) 处理，与 Run 的 `/resume` 分开。后者只接受 `waiting_for_user`。发信和 MCP 的注册信息声明 `requires_approval`，当前计划子任务执行路径没有直接按该字段暂停。不能从注册声明推断每次调用都已得到用户确认。

## 查看、恢复和重跑

| 操作 | 是否新建 Run | 影响 |
|---|---|---|
| 读取 `/trace` 或事件 | 否 | 只读账本 |
| `/resume` 或自动重排 | 否 | 恢复已有状态和进度，不重置截止时间 |
| `/rerun` | 是，按幂等键去重 | 复制或替换输入，保留原记录 |
| `/repair` | 否 | 追加人工修复审计，不代替业务写入 |
| 死信重放 | 是，按死信去重 | 记录处置，沿用原业务副作用的追查关系 |

生产由 Celery 交出下一个 `run_id`。测试中的 `work_chat` 从父子任务状态依次推进。两者都调用 `work_once`，过期租约恢复使用相同的清扫逻辑。[执行路径契约](../../tests/test_execution_contract.py)核对状态事件、checkpoint 顺序和副作用幂等记录，[租约回归](../../tests/test_retry_lease.py)检查过期认领不能写回。
