# KA Account Agent 运行时设计

本文说明当前代码中的 Run、队列、租约、状态迁移、模型/工具调用和故障恢复。架构总览见 [`architecture.md`](architecture.md)。

## 1. 运行时组件

```text
API
  └─ 创建 agent_runs + outbox_jobs
       └─ dispatcher
            └─ Redis/Celery broker
                 └─ Celery worker
                      ├─ claim run + acquire lease
                      ├─ PLAN / 鉴权 / 子任务 / 工具 / ANSWER
                      ├─ checkpoint + events + trace
                      └─ complete / fail / requeue

sweeper
  ├─ 清理过期 run lease
  ├─ 按每个 queued Run 的派发时间与心跳补投 stale outbox，仍受绝对截止时间约束
  ├─ 清理终态 Run 的旧 dispatched outbox
  └─ 唤醒等待子任务的 owner
```

主要实现路径：

- 入队：`backend/services/chat_run.py`、`backend/services/dispatcher.py`；
- Worker：`backend/celery/tasks.py`、`backend/services/run_worker.py`；
- 单 Run 执行：`backend/services/run_worker.py`、`backend/services/run_execution.py`；
- 父子任务：`backend/orchestrator/parent.py`、`backend/orchestrator/gather.py`；
- 清扫：`backend/services/sweeper.py`；
- 监控：`backend/services/monitor.py`、`backend/routes/runs.py`。

## 2. 状态机

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: worker claim
    running --> waiting_for_tasks: dispatch wave
    waiting_for_tasks --> queued: wave complete / requeue
    running --> waiting_for_user: approval required
    waiting_for_user --> queued: confirm or skip
    running --> succeeded: complete
    running --> failed: permanent error / budget / timeout
    queued --> cancelled: cancel
    running --> cancelled: cancel requested
    running --> queued: infrastructure retry
```

- `queued`：等待 outbox/worker，或等待基础设施重试；
- `running`：持有 Run lease，正在执行；
- `waiting_for_tasks`：父 Run 已派出一波任务，释放 lease 等待子 Run。回到 `queued` 的事件带 `since_yield_seconds`（让出 worker 到重新入队）。`queued` → `running` 的事件带 `seat_wait_seconds`（入队到再次跑起来）。写完后父任务再排的队，是聊天那条 run 下一次 `seat_wait_seconds`；
- `waiting_for_user`：副作用或确认门等待用户；
- `succeeded`、`failed`、`cancelled`：终态。

状态迁移集中在 `backend/services/run_worker.py` 和 `backend/db/database/run.py`。工具函数本身不直接改变 Run 状态。

## 3. 聊天父 Run 和子 Run

聊天父 Run 的执行顺序是：

1. 读取 session、历史、摘要和长期记忆；
2. PLAN 生成结构化 `tasks[]`，并抽出 `company_mentions`；
3. 代码鉴权。拒绝则用固定话术结束，不派子 Run，也不调 ANSWER；
4. 放行后按 `depends_on` 找出当前可执行波次；
5. 每项任务创建一个子 Run；
6. 父 Run 进入 `waiting_for_tasks` 并释放 lease；
7. 子 Run 完成后把结果写入 PostgreSQL checkpoint 和 Redis wave box；
8. 波次归零后重新入队父 Run，这条带 `lane=resume`，发布时走聊天队列的高优先级；
9. 所有任务结束后执行 ANSWER，并由 `save_reply` 写入 session history。鉴权拒绝的那一句也由 `save_reply` 写入，不经过 ANSWER。

`owner_run_id` 表示存活期受上游约束的调度关系，`parent_run_id` 表示重跑或独立后置任务的来源。子 Run 不直接写聊天 history。用户可见回复来自父 Run 的 ANSWER，或来自鉴权闸门的固定话术。闸门的状态和话术见 [orchestrator.md](../performance/orchestrator.md) 的「鉴权闸门」。查数和品牌检索的 `brand_id` 取自当前会话，不取模型参数。

## 统一执行策略与预算

`backend/run_policy.py` 是所有 run 的预算唯一来源。数据库创建入口为聊天、波次子任务、独立任务和未知类型统一填入模型调用数、token 与时长预算；模型用途路由只管理单次候选和局部预算。

`deadline_at = 创建时间 + 本任务时长`。子任务再取父任务截止时间的更早值；重排、续租、等待下游与用户都不重置截止时间。默认聊天 7200 秒，报告和合同 900 秒，审稿与改稿 600 秒，查数与品牌检索 180 秒，标题精修 120 秒，其余类型 300 秒。模型与 token 默认值见唯一策略表，不在各模块复制。

所有失败重试使用 resilience/attempts.py 的 MAX_ATTEMPTS=3（包含首次），只允许两次重试。业务与基础设施失败分别记录，共用三次执行失败上限；outbox 发布独立最多三次。查数和工具子任务另有一道 45 秒的墙，从创建算起，到点写成 `retry_wall`，不再占满这三次。租约清扫使用同一执行失败预算，不再用包含正常续跑的 run.attempts。Celery 领取前等待和连接重试也最多两次；细节见 [errors.md](errors.md)。

执行重试的数据库入口 `schedule_retry` 必须接收 worker 本次认领的 `lease_owner`。锁定 `running + owner` 对应行后再读取当前时间，拒绝缺失或过期租约；然后检查取消和截止时间。拒绝旧认领返回 None，状态、预算、回复、事件和 outbox 均不改变。通过校验的重试在同一事务里更新这些记录；前置续租只是提前检查，不能替代事务内校验。暂停等待、容量归队和波次提交通过 _active_claim 使用同样的有效认领检查；完成写入也拒绝已过期租约。

worker 的 `services/run_execution.py` 守卫在执行期间检查取消和截止时间；模型调用前复查；sweeper 关闭超过截止时间的所有非终态任务，包括 queued 与 waiting_for_user。等待 Redis 或供应商也不能无限重排。

父 run 结束或用户请求取消时，数据库同事务关闭未执行后代、给运行中的所有后代设置取消标记。执行守卫停止协程并等待清理，副作用仍按幂等记录处理；同步 SDK 线程只能等待其传输超时，取消不承诺撤回已发送操作。sweeper 对旧版本遗留活跃后代进行补收。

首条消息创建聊天 run 后立即另排标题精修，与聊天并发，使用独立的 ka_account.title 队列。查数和联网检索使用 ka_account.child，由 child-worker 消费，不占聊天 worker 的座位。等子任务结束的父任务以优先级 0 回到 ka_account，新请求是优先级 9；高优先级里最多先排 2 个恢复任务。
标题通过 parent_run_id 记录来源，不属于 owner_run_id 的存活任务树，不占聊天执行名额。
每个会话只创建一个标题任务；聊天终态保留幂等补排，覆盖早期入队失败或旧版本遗留请求。
120 秒仍从标题任务创建开始计时，包含它自己的排队；提前并发不消除标题队列积压。

## 4. 模型调用

`backend/llm/calls.py` 是统一模型调用入口。一次调用记录：

- provider、model、step 和 run；
- prompt/completion/total Token；
- usage 来源是厂商实际返回、本地估算，还是取消后无法确认的 `unknown`；
- latency、错误码、重试属性和响应摘要；
- 估算成本和 Run 预算消耗。

所有 Run 在创建时都会写入最大模型调用次数和最大 Token。预算耗尽时不再请求厂商，记录 `COST_BUDGET_EXCEEDED`。

已经发出 `model.started` 的调用被协程取消时，沿用 `model.failed` 结束事件并标记 `cancelled=true`。
模型调用、用量记录、未结束步骤的关闭和结束事件在同一事务中提交；事件保留开始时的 `call_id`，
并关联 `model_call_id`。执行守卫把停止原因传入取消：用户取消记 `RUN_CANCELLED`，期限用尽记
`COST_BUDGET_EXCEEDED`；模型边界只记录调用停止，Run 本身仍由 worker 的统一出口收尾。
取消不触发重试、换模型或供应商熔断。完整用量未取得时不挪用客户端上一次的 usage，也不估算未完成的输出，
按现有计数字段写 0 并标记 `usage_source=unknown`，进入未知用量统计；这些 0 不表示厂商未计费。
取消收尾落库失败会回滚整笔记录并记日志，原始取消继续向上传播。

本地模型并发槽位不足和厂商 429/5xx/超时是两类问题：前者释放 Run lease 后回队列，后者保留原生 SDK/HTTP 异常，由统一注册表、Retry-After 和熔断策略处理。详细规则见 [`errors.md`](errors.md)。

## 5. 工具调用和副作用

工具注册信息包含参数 Schema、超时、是否有副作用和幂等要求；不再为每个工具维护另一份重试错误名单。执行入口会：

1. 校验工具名和参数；
2. 检查作用域、开关和确认要求；
3. 对副作用工具先 claim 幂等键；
4. 调用工具并记录 `tool_calls`；
5. 经 services/tool_execution.py 调用：抛出的原异常保持身份；失败结果完整保留 error_json 后交给 worker 决策，工具内部不另开传输重试；
6. 对可能已经发出的超时副作用记录 `response_lost`，不自动重试。

确认入口是 `backend/service.py` 的 `confirm()`，下单前消费确认 token，再执行确定性提交。

## 6. Checkpoint、事件和恢复

Checkpoint 保存工具循环、已完成工具、开放步骤、父 Run 任务和子任务结果。Run events 保存公开进度和内部恢复事件：

- 公开：`run.started`、`step.started`、`model.completed`、`tool.completed`、`run.reply_updated`、`run.completed` 等；
- 内部：`run.retry_scheduled`、`run.resumed`、`run.enqueued`、`run.queue_stale`、`run.budget_warning` 等。

SSE 先读取已经落库的事件，再通过 `LISTEN` 和 sequence cursor 补齐后续事件。断线重连通过 `after` 继续读取，不依赖浏览器内存。

Worker 消失、lease 过期或 outbox stale 时由 sweeper 和 outbox 机制重新投递。stale outbox 的查询以 `agent_runs(status='queued')` 为主表，并用 `queued_at` 部分索引和 `FOR UPDATE SKIP LOCKED` 避免旧终态 outbox 挤掉真正卡住的 Run。终态 Run 不重复执行；已经 claim 的副作用根据幂等键复用结果或进入人工复核。补投次数不单独设上限，但不能超过任务的 `deadline_at`；排队超过 2 小时没有任何动静（`queued_at` 与 worker 重试心跳 `queue_heartbeat_at` 中较晚者）的 Run 以 `STUCK_QUEUE_EXPIRED` 失败并进入死信，不重放。

## 恢复决策与人工处置

resilience/decision.py 的 RecoveryContext 输入调用层、必选/可选、副作用不确定性、候选配置和剩余预算，返回重排、换候选、修复、降级、失败或人工核查。动作携带 recovery-v1，轨迹记录原因、等待与预算。JSON/SQL/代码与 PLAN 的内容纠正使用 content_repairs；embedding 发送前原子预留 embedding_attempts 并共享模型预算，SDK 不另行重试。

Retry-After 不能提前，长等待也不截到 300 秒；只向后增加少量抖动。等待跨过绝对截止时间则立即按截止策略收尾，不能把 outbox 提前排到截止时间。

死信 API、桌面四种处置动作、审计与并发幂等重放见 [errors.md](errors.md#死信处置与重放)。原 run 不改；新 run 继承重放来源，副作用复用原业务记录，无法唯一对应就人工核查。恢复分项和待处置死信进入 Prometheus 与 Grafana。

## 7. 当前运行时风险和优化项

- `/monitor` 已有完成时间、排队和阶段耗时的 P50/P95/P99。SLO、超时和并发默认值见 [`architecture.md`](architecture.md) 的「当前运行标准」。压测步骤见 [`../performance/performance-test-plan.md`](../performance/performance-test-plan.md)。
- 父 Run/子 Run 没有 `plan_version`。信封、失败码和恢复契约见 `tests/test_orchestrator_contract.py`。
- 测试中的 `work_chat` 同步 drain，生产通过 Celery 执行。两条路径都进入 `work_once`；租约过期后的续跑走 sweeper 的 `sweep_expired_leases`。契约见 `tests/test_execution_contract.py`。
- `response_lost` 目前没有通用的外部对账协议，副作用工具仍需人工介入。
- 模型路由、Prompt、工具 Schema 和检索索引版本应进入 Run trace，才能复现实验和回滚。

