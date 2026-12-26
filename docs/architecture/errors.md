# 错误识别、重试与恢复

先查出错的 Run 和步骤，在 `error_json` 看原始性质，在 `recovery.decided`、`handling` 或 `run.retry_scheduled` 看实际动作。`kind` 相同的故障，在模型候选、可选步骤、普通任务和外部写操作上可能有不同处理。识别和处置的边界见[不变量 I-4、I-5](../INVARIANTS.md#i-4-错误分类只有一个函数)。

## 从异常到动作

| 入口 | 负责什么 |
|---|---|
| [`errors.py`](../../backend/resilience/errors.py) | `observe_error` 给原异常补充边界、供应商、模型和操作。`classify` 统一分类，`to_error_json` 序列化 |
| [`registry.py`](../../backend/resilience/registry.py) | 根据完整异常类型、调用边界、协议码等确定错误性质 |
| [`policy.py`](../../backend/resilience/policy.py) | 按性质决定可否重排、候选切换分组、熔断计数和退避基数 |
| [`decision.py`](../../backend/resilience/decision.py) | 用 `RecoveryContext` 结合所在层次、必选性、剩余预算和副作用状态，返回具体动作 |
| [`run_worker.py`](../../backend/services/run_worker.py) 和 [`queue.py`](../../backend/db/database/queue.py) | 执行任务级处置，在事务中写状态、预算、事件和 outbox |

已有 SDK 或 HTTP 异常保留原对象、消息、异常链和 traceback。预算、配置、质量检查等主动产生的领域错误可用 `ClassifiedError`。工具已经返回结构化失败时，[`ToolExecutionError`](../../backend/services/tool_execution.py) 携带原记录跨过返回值边界，避免丢失诊断信息。

持久化的错误详情可包括 `exception`、`boundary`、`operation`、`cause_chain`、HTTP 状态、请求 ID 和 `Retry-After`。先脱敏再截断，响应摘要最多 500 字，traceback 保留末尾 4000 字。页面展示使用独立的[公开事件](sse.md)和文案，不能把原始诊断内容直接发给用户。

### 分类依据

- 人工登记的 `RULES` 优先，必须限定完整异常类型和适用边界，可再限定操作。
- 外部 HTTP 的 429、408、402、401/403、5xx 分别对应限流、超时、配额、认证和服务端错误。其他 4xx 按请求错误处理。
- 外部传输错误按异常类型及原因链识别。`EAI_NONAME` 等确定不存在的域名归 `dns`，临时解析失败仍归 `network`。没有边界信息的本地 `TimeoutError` 不直接判为供应商故障。
- MCP 的 JSON-RPC 码 `-32000`、`-32001` 为断连、超时，`-32600` 至 `-32602` 为请求错误，`-32603` 为服务错误，`-32700` 为响应错误，其他整数码归 `tool_error`。
- 数据库边界的 SQLAlchemy 或 psycopg `OperationalError` 归 `database`。broker 连接异常、SMTP 拒绝、外部 JSON 解码异常和工具自身超时也按各自边界分类。

### 如何处理 unknown

用[近七天模型调用诊断 SQL](../../scripts/diagnostics/unknown-errors.sql)按异常全名、边界和操作聚合 `UNKNOWN`，回到具体调用核对异常链。确认根因后，在 `registry.RULES` 增加尽可能窄的匹配，例如下列示意规则。

```python
ErrorRule(
    exception="vendor.sdk.TemporaryFailure",
    kind="network",
    boundaries=frozenset({"provider"}),
    operation="model.call",
)
```

若可复用已有性质，沿用其策略。只有补偿行为确实不同才增加新性质和 `POLICIES` 项。不要把整个 `ValueError` 或 `Exception` 设为可重试。增加[识别回归](../../tests/test_error_registry.py)，同时检查同名异常和不匹配的边界。规则变更不改写历史诊断，也不自动重跑过去的任务。

## 错误决策

当前 `recovery-v1` 有六种动作。副作用结果不明时优先 `manual_review`。预算耗尽直接 `fail`。经登记的可选步骤可 `degrade`。有剩余预算时，调度层可 `requeue`，模型路由可 `fallback`，内容纠正层可 `repair`。策略变化要同步核对 `POLICY_VERSION` 和[恢复契约](../../tests/test_recovery_contract.py)。

| 性质 | 普通执行失败的动作 | 路由允许时可切换候选 | 计入供应商熔断 |
|---|---|---|---|
| `rate_limited`、`server_error`、`timeout`、`network` | 基础设施重排 | `provider` | 是 |
| `capacity` | 基础设施重排 | `capacity` | 否 |
| `database`、`worker_lost` | 基础设施重排 | 否 | 否 |
| `invalid_json` | 业务重排 | `invalid_json` | 否 |
| `authentication`、`quota`、`bad_response`、`circuit_open` | 不在同一候选重试 | `provider` | 否 |
| `quality_gate` | 不重排 | `quality_gate_failed` | 否 |
| `dns`、`bad_request`、`content_filter`、`config`、`tool_error`、`budget`、`permanent`、`unknown` | 不重排 | 否 | 否 |

[模型路由](../../backend/llm/routing.py)依赖各用途的 `fallback_on`。普通模型调用遇到连接或 TLS 建连失败时，[`calls.py`](../../backend/llm/calls.py) 可即时重连一次。`memory.fold` 跳过这次重连，受自己的总时限约束。该重连与 SDK 隐式重试、模型候选切换、任务重新入队分开看。

## 次数口径

[`MAX_ATTEMPTS=3`](../../backend/resilience/attempts.py) 含首次，所以最多再试两次。每一层看自己的计数。`agent_runs.attempts` 统计进入 `running` 的次数，包含正常波次续跑，不能用来判定失败预算耗尽。

| 计数 | 用途和上限 |
|---|---|
| `execution_failures` + `infrastructure_attempts` | 业务与基础设施失败分列保存，合计三次。切换错误类型不能刷新预算 |
| `outbox_jobs.attempts` | 每条消息单独计算，默认最多三次发布。新 outbox 有自己的发布预算 |
| `worker_loss_redeliveries` | 进程丢失后的 broker 重投次数持久化。第三次重投通知直接收尾，避免第四次执行 |
| `content_repairs` | PLAN、JSON、SQL、代码等的内容纠正。各自有局部限制，例如 [PLAN 的最多四轮](orchestrator.md#校验与修复) |
| `embedding_attempts` | 每批发送前锁住 Run 预留次数，与普通模型共用 Run 调用预算。失败或崩溃不归还，成功记账不重复扣次数 |

embedding 预留还会检查取消、截止时间和已用 token。[`recovery.py`](../../backend/db/database/recovery.py) 保存实际决定和预算。命令行建索引没有 Run 上下文时不进行这笔 Run 预留。相关测试见[调用预算](../../tests/test_embedding_budget.py)和[重试计数](../../tests/test_retry_accounting.py)。

## 重排与等待

`schedule_retry` 必须带本次 `lease_owner`，锁住匹配的运行行后再读当前时间。过期或不属于当前 worker 的认领不能更新状态、次数、流式回复、事件和 outbox。取消或到期则走统一收尾。`data` 和 `tool` 子任务从创建起满 45 秒后不再安排重试，按 `retry_wall` 失败并进入死信。这条限制不会在第 45 秒主动打断一次正常调用。

- 基础设施等待采用随机退避。第 n 次失败的随机上限为 `min(60, base × 2^(n−1))` 秒，下限保护为 0.05 秒。网络类从 1 秒起，容量和数据库从 5 秒起。
- 有效 `Retry-After` 是等待下限，只向后增加最多原值 10% 且不超过 30 秒的随机等待。要求等 1000 秒时不会截成 300 秒。负数、非有限值和无法解析的值不采纳。
- 业务重排依次等待 5 秒和 15 秒。若下一次执行时间达到或超过 `deadline_at`，直接按超期处理。
- 实际重排会清空本次流式正文、更换 `generation_id`，并将预算、等待、事件、状态和新 outbox 一起提交。[前端](sse.md)按新一代正文重新显示。

认领前的处理由 [Celery 任务](../../backend/celery/tasks.py)负责。同一会话繁忙时约等 10 秒，队列关闭时约等 30 秒。数据库连接失败两次退避分别为 2–6 秒和 4–12 秒。同一条消息链最多初次加两次重试。写入 `queue_heartbeat_at` 能避免将已被 worker 预取的延迟消息误判为丢失。标题任务高峰重试用尽时跳过精修，保留临时标题。

## 租约与清扫

[`sweeper`](../../backend/services/sweeper.py) 默认每 15 秒执行一轮。先处理过期租约和等待中的父任务，再检查截止时间、容量等待、滞留副作用，最后补投、投递和清理旧 outbox。

| 现象 | 如何处理 |
|---|---|
| pending 消息发布失败 | `mark_outbox_retry` 保存 `last_error_json`。永久错误直接结束，可重试错误按本条消息次数退避。耗尽时关闭 outbox，将仍在排队的 Run 写成失败并记死信 |
| 已发布但一直未领取 | [`republish_unclaimed`](../../backend/services/dispatcher.py) 按每条 Run 的 `queued_at`、`queue_heartbeat_at` 和对应 outbox 的 `dispatch_at` 判断。默认宽限 60 秒，可配 `KA_ACCOUNT_REDISPATCH_AFTER_SECONDS`。`FOR UPDATE SKIP LOCKED` 防止多个清扫者同时认领 |
| 正在运行但租约过期 | 取消优先。内联合同导入没有 worker 可以重放，按失败结束。其他任务计一次基础设施失败，仍有预算时回队列并建新 outbox |
| 父任务等待子任务超过 15 分钟 | 先把已终态但缺失的子结果补进父 checkpoint。还有活动子任务时不计空转。连续三轮无进展时，给缺失项写 `WAVE_STALE`，唤醒父任务收尾 |
| 等待用户、排队或运行超过绝对期限 | 统一关闭超时任务。提醒不会代替用户确认。清扫也补收已结束父任务遗留的后代 |
| 容量等待超限 | 按[容量等待配置](runtime.md#容量与执行预算)独立处理，记录 `CAPACITY_TIMEOUT` |
| 识别为副作用的调用停在 `running` 超过 90 秒 | 记为 `response_lost`，写审计并转人工核查 |
| 已终态任务的旧 dispatched 消息 | 默认保留 7 天，每轮最多清理 1000 条，分别由 `KA_ACCOUNT_OUTBOX_RETENTION_DAYS` 和 `KA_ACCOUNT_OUTBOX_CLEANUP_BATCH` 控制 |

[`_write_terminal`](../../backend/db/database/run.py) 统一写终态。提交后的通知或补排失败不会回滚终态。清扫对账按任务标识只收第一份结果。broker 可能重复投递，执行权仍由[数据库认领和租约](runtime.md#投递与认领)决定。

## 熔断状态与所有权

[熔断器](../../backend/resilience/breaker.py) 按供应商标识隔离。`KA_ACCOUNT_CIRCUIT_FAILURES` 默认 5，设为 0 可禁用。`KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS` 默认 30 秒。

1. 关闭时，普通调用带当前 `epoch`。成功清零，达到可计数的连续失败阈值时打开并更换 `epoch`。
2. 打开时直接返回 `circuit_open`。冷却后由请求触发半开探测。Redis 的 `SET NX` 只发一张带唯一 token 的探测票，至少保留 60 秒。
3. 成功或传输失败时，Lua 同时校验 `epoch` 和 token，再关闭或重新打开熔断器。不计入熔断的失败只释放自己的票。迟到的普通请求或旧探测无法改写新一轮状态。
4. Redis 报错时放行但不给可写凭据，恢复后这些请求也无权写回。并发场景见[熔断回归](../../tests/test_breaker_concurrency.py)。

## 死信处置与重放

`GET /api/dead-letters` 列出当前经销商的死信，可按 `disposition` 筛选。`POST /api/dead-letters/{id}/dispose` 需要 `action` 和非空的 `note`。

| 动作 | 效果 |
|---|---|
| `review` | 标记核查中，允许后续处置 |
| `handled` | 标记已处理 |
| `discarded` | 放弃继续处理 |
| `replayed` | 对具备条件的原任务创建新的 Run 和 outbox，并记录 `replay_run_id` |

仅 `pending`、`review` 可继续改变处置。重复提交同一动作返回原记录。处置事务锁住死信，记录操作人、时间、原因、审计和事件。并发重放只能创建一条新 Run。原任务保留原状态和错误，新任务重置执行次数，沿用原预算配置并重新计算期限。

重放时根据工具与参数在原任务树查找副作用记录。能唯一对应时复用原键和结果，无法唯一对应时需要人工核查。死信标为已处理并不能证明邮件已经送达。`response_lost` 应先对照 `tool_calls`、外部回执和审计核实，在外部结果不明时不得自动重发。`/repair` 只追加审计。回归见[死信处置](../../tests/test_dead_letter_disposition.py)与[工具执行](../../tests/test_tool_execution.py)。
