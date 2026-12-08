# 报错、重试与故障恢复

本文是当前运行规则。异常识别的扩展方法见 [error-classification.md](error-classification.md)，生命周期见 [runtime.md](runtime.md)，副作用与 checkpoint 见 [runtime.md](runtime.md#5-工具调用和副作用)。

## 统一入口与职责

1. 外部边界保留原始异常，用 observe_error 附加来源；不把断连转换为 ValueError，也不把未知实现错误兜底改成 network。
2. registry.py 识别性质；errors.classify 返回 kind/code；policy.POLICIES 提供性质策略，decision.decide 根据调用层、必选/可选、副作用和剩余预算产生明确动作。
3. 工具统一进入 services/tool_execution.py，应用超时，保留抛出的原异常或返回的完整 error_json。非副作用失败交给 worker；副作用结果不确定不能自动重放。
4. 模型路由执行允许的候选切换。client、SDK 和单模型调用不另开传输重试循环。
5. worker、路由和修复器执行自己的动作；数据库事务写预算、状态、事件和 outbox；dispatcher 只负责发布。业务模块不自行读取 retryable 判断恢复。

ClassifiedError 用于本系统主动产生的预算、配置、质量门等领域错误。原生 SDK/HTTP 异常不需要重新包装。跨工具返回值传递的结构化错误只有一个载体，序列化时完整保留原记录。

## 次数口径

唯一常量是 resilience/attempts.py：MAX_ATTEMPTS=3，包含首次；MAX_RETRIES=2。连续失败的路径都是“第一次失败 → 再试；第二次失败 → 再试；第三次失败 → 结束”，不会执行第四次。

不同层使用各自计数，不能混用：

- 执行失败：业务 execution_failures 与基础设施 infrastructure_attempts 分开记录，**两者之和最多 3**。第三次失败进入死信，run 为 failed；错误种类切换不能重置预算。
- 发布失败：每条 outbox 的 attempts/max_attempts 独立，默认最多 3 次发布；第三次失败关闭 outbox，对仍等待该消息的 run 写失败与死信。不会增加执行失败计数或覆盖之前的执行错误事件。
- 内容纠正：content_repairs 单独累计 PLAN 修复/简化、JSON、SQL/评价和代码修复动作，不消耗执行失败次数；各修复器保留局部上限。PLAN 明确保留首次→修复→简化→修复四轮。
- embedding：embedding_attempts 在发送前原子预留，和普通模型调用共享 max_model_calls；崩溃和失败不退还，也不会因写入 model_calls 再重复计费。
- 进程丢失：worker_loss_redeliveries 单独持久化。允许两次重投执行；第三次重投通知说明前三次均丢失，直接收尾，不执行第四次。
- Celery 领取前数据库连接、队列关闭、同会话忙：同一消息链最多初次加两次 retry。数据库始终不可用时无法写终态，抛出原异常，由数据库恢复后的 sweeper 补投，并受任务绝对截止时间限制。
- 标题高峰：初次加两次重试，仍繁忙则成功跳过精修，保留临时标题。

agent_runs.attempts 只统计进入 running 的次数。波次结束、人工确认后正常续跑也会增加它，所以不能用它限制失败恢复。

每次执行重排创建新 outbox；新消息有自己的发布预算。发布与执行预算隔离，故端到端可能存在多于三次底层发布操作，这不代表第四次业务执行。正常波次、模型候选切换和 PLAN 的内容修订是显式业务流程，不混入传输重试计数。

## 错误决策

- rate_limited、server_error、timeout、network：基础设施重排，允许路由的 provider 降级，计入熔断。`network` 含断连和临时解析失败（`Temporary failure in name resolution`）。
- dns：不重试、不换模型、不计熔断。只包括域名没有记录：`EAI_NONAME`、`Name or service not known`、`nodename nor servname`。联网检索的 429、5xx、超时、连接被拒绝仍按上面的种类重试，不因为这一条改成直接失败。
- capacity：基础设施重排，可走 capacity 降级，不计熔断。
- database、worker_lost：基础设施重排，不换模型，不计熔断。
- invalid_json：业务重排；仅路由明确允许 invalid_json 时换候选。
- authentication、quota、bad_response、circuit_open：同一候选不重试，路由允许 provider 降级时换候选。
- quality_gate：路由允许 quality_gate_failed 时换候选，不重试，不计熔断。
- bad_request、content_filter、config、tool_error、budget、permanent、unknown：不自动重试，不计熔断；unknown 也不换模型。

decision.py 是恢复动作的统一入口：requeue（调度重排）、fallback（路由换候选）、repair（内容修复）、degrade（可选步骤降级）、fail（失败）、manual_review（副作用结果核查）。决策版本为 recovery-v1，规则变化时应提升 POLICY_VERSION 并补样例回归。工具注册表已删除独立 retryable_errors 名单，避免出现两套规则。POLICIES 决定错误性质对应的基础规则，业务模块只执行所在层的决策。可选报告步骤在 I-5 登记后允许显式降级；不可选步骤失败后交给统一终态出口。

所有异常记录保留原类型、模块、来源、HTTP 状态、请求 ID、响应摘要、异常链与 traceback；敏感内容先脱敏再截断。unknown 也有完整记录，人工确认后在注册表增加限定边界的完整类型规则。

## 重排与等待

执行中失败由 schedule_retry 处理。它必须接收本次认领的 lease_owner；事务内锁定 running + owner 后读取当前时间，校验有效租约、取消标记和 deadline_at。失效认领返回 None，不修改预算、流式输出、事件或 outbox。有效认领遇到取消或到期则收尾。查数（`data`）和工具（`tool`）子任务从创建起超过 45 秒就不再重试，写成 `failed` 并进死信，原因 `retry_wall`。聊天和报表父任务不受这道墙限制，仍按三次总尝试和 `deadline_at` 收尾。

基础设施默认等待：min(60, base_seconds × 2^(n−1)) 内随机抖动，至少 0.05 秒。网络 base=1 秒，容量/数据库 base=5 秒；业务等待 5、15 秒。有效 Retry-After 是最早允许时间，不再截到 300 秒；只增加 0～min(原等待×10%, 30秒) 的抖动。例如要求 100 秒则等待 100～110 秒，要求 1000 秒也不会在 300 秒提前请求。无效、负数、NaN 和无穷值不作为厂商等待。任何重排若无法在 deadline_at 前执行，立即按 over_duration_outcome 收尾，不创建一条提前执行的 outbox。

重排事务清空当前流式文本并切换 generation_id；前端替换整段文本，不能把重试内容接到上一段后面。

Celery 的 SoftBusy 与领取前异常走 self.retry：发布一条带 countdown 的重试消息，Celery 结束当前尝试；ETA 消息可能被 worker 预取后在内存中等待，Redis ready 队列为空不表示消息丢失。run 仍 queued；每次安排重试前写 queue_heartbeat_at。领取前的数据库失败等待为第一次 2–6 秒、第二次 4–12 秒；同会话忙约 10 秒，队列关闭约 30 秒。等待用尽时只允许关闭仍 queued 的 run，不能覆盖其他 worker 已认领的执行。

## 发布与进程恢复

API 同一事务创建 run 和 outbox。dispatcher 从到期 pending 行发布 Celery 消息，成功后标记 dispatched；发布失败调用 mark_outbox_retry。

发布成功但标记前崩溃仍可能重复发布。执行互斥依赖 PostgreSQL：claim 只允许 queued → running，事务行锁使并发消息只有一条成功；lease_owner 每次认领带随机值。重复消息若发现已有执行或终态就 ack。不能把“消息恰好一次”作为保证。

执行消息使用 late ack，worker 丢失可由 broker 重投；重投计数保存在 PostgreSQL，不依赖 Celery request.retries。被重投的 run 若仍有有效租约，不能强抢；租约到期由 sweeper 恢复。副作用需另有幂等记录，认领 run 本身不能撤销已经发生的外部操作。

发布失败传递原始异常，last_error_json 保留完整类型、原因、状态与堆栈；代码等永久错误直接失败，已识别的传输错误才按发布预算重试。发布失败只改本条消息的 attempts/last_error_json。执行错误留在 run 和 run.retry_scheduled 事件里；死信记录触发终止的错误与相应预算。进入死信同事务关闭遗留 pending outbox，每个 run 最多一封死信。

## 租约与清扫

租约证明当前 worker 的执行所有权，不是任务总时长。续租、终态、重排、暂停等用户、暂停等子任务、容量归队和波次提交都必须使用本次 claim 的 owner。暂停共用 _active_claim，在行锁内核对 owner、有效租约、取消和截止时间。终态拿锁后重新读时间，失效租约不得写入；有效租约但任务期限已到走截止策略，提交后按真实终态通知父任务。旧 worker 不得读取新 owner 冒充自己。

sweep_expired_leases 锁住过期 running 行：已取消则 cancelled；内联合同导入没有 worker 可重放，失败结束；其他任务把租约丢失计为 infrastructure_attempts。执行失败总数达到 3 则 failed + dead_letter，否则 queued + 新 outbox。正常波次恢复不消耗失败预算。

绝对 deadline_at 从创建时计算，覆盖排队、运行、重排、等待用户与子任务。子任务期限不得晚于祖先；重排不延长。执行守卫和 sweeper 都检查同一截止时间。父任务结束或取消会收回未执行后代，并给运行中后代发取消标记。

排队补投：sweeper 以 queued run 为查询主表，检查 queued_at 与 queue_heartbeat_at，以及旧 dispatched outbox，使用 SKIP LOCKED 批量认领；有近期心跳则不补投。补投受 deadline_at 与卡队列上限约束；长时间无进展按 STUCK_QUEUE_EXPIRED 收尾。

父任务等待子任务：先对账已终态但 checkpoint 缺失的结果。仍有活子任务则不计空转；连续三轮没有进展后把缺失任务写成 WAVE_STALE，唤醒父任务执行 ANSWER。同一 task_id 的结果只接受第一次。

终态写入统一经过 _write_terminal；提交后 after_terminal_row/after_terminal 通知父任务、保存失败对话与安排标题。通知失败只记 warning，由后续对账补齐。终态旧 dispatched outbox 按保留期清理，活跃任务的投递证据不能被删。

## 熔断状态与所有权

熔断按 provider brand 隔离。默认连续 5 次可计入的故障后打开，冷却 30 秒；KA_ACCOUNT_CIRCUIT_FAILURES=0 可禁用。

- 关闭：普通调用携带当前 epoch。成功清零失败数，指定网络故障增加失败数；达到阈值时原子打开并换 epoch。
- 打开：请求立即获得 circuit_open，由路由降级或失败，不调用厂商。
- 半开：冷却键到期后，由下一次请求尝试获取探测票；没有后台定时请求。Redis SET NX 原子地只发一张票，值为唯一 UUID token，票有效期至少 60 秒。
- 探测成功：Lua 同时校验 epoch 与 token，关闭熔断、清除计数并换 epoch。
- 探测传输失败：校验后重新打开并换 epoch。不计入熔断的失败或租约丢失只释放自己的票，允许下一次探测。
- 票过期换人：旧请求的释放、成功、失败都因 token 不匹配被拒绝。普通迟到请求也不能用旧 epoch 清除或修改后来打开的熔断。

获取票、比较票并更新状态都在 Redis Lua 中原子执行，不是先 GET 再 DEL。Redis 报错时放行，该请求拿不到可写 token/epoch，恢复后无权回写状态；实际调用失败仍走统一策略和三次执行上限。

并发测试使用真实 Redis：12 路同时抢半开票、旧票过期后新票接管、旧普通请求跨代迟到，以及 Redis 故障后恢复。

## 顺序与配置

outbox 按 next_attempt_at 取到期消息；相同时间近似先进先出。Retry-After 较长的任务会让路给已到期任务，不保证全局严格 FIFO。dispatcher 扫描会带来少量额外延迟。

关键配置：熔断阈值 KA_ACCOUNT_CIRCUIT_FAILURES（5），冷却 KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS（30 秒），outbox 保留 KA_ACCOUNT_OUTBOX_RETENTION_DAYS（7 天）、KA_ACCOUNT_OUTBOX_CLEANUP_BATCH（1000）。次数常量只在 resilience/attempts.py 定义；预算默认值只在 run_policy.py 定义。

## 统一恢复记录与 embedding

恢复决定使用 recovery-v1，并记录 action、reason、remaining、wait_seconds 和 budgets。候选切换、内容修复、可选步骤降级及工具不确定结果写 recovery.decided 或结构化 handling；重排的实际时间、预算和 handling 与状态/outbox 同事务写在 run.retry_scheduled。原始 error_json 不被动作摘要覆盖；用户文案由独立映射生成。

embedding SDK max_retries=0，每批发送前加锁预留 embedding_attempts，并复查总调用次数、已用 token、取消和绝对截止时间。普通模型预算同时读取这些预留，不能把失败或崩溃的请求当作未发生。每批成功/失败写 model_calls，成功时记录实际 prompt_tokens。SDK 传输超时不得超过剩余期限；同步 I/O 在隔离线程执行，取消等待线程真正退出。命令行建索引没有 agent run 上下文时每批也只发送一次，不开启独立重试。

## 死信处置与重放

GET /api/dead-letters 按当前用户的经销商列出死信，可按 disposition 筛选；POST /api/dead-letters/{id}/dispose 必须提供 action 与 note。四个动作：handled 已处理、discarded 放弃、review 核查、replayed 创建新 run 重放。状态、操作者、原因、时间和 replay_run_id 使用明确列；同事务写审计和事件。待处理或核查中可以继续处置，已结束处置不能被覆盖；重复提交相同动作返回同一记录。

重放锁住死信，一次事务创建新 run、新 outbox 并关联处置结果。两个请求并发重放只得到同一条新 run。原 run 保持失败，原错误和历史不改；新 run 清零执行计数、重新计算有限期限并保留原配置预算。replay_source_run_id 沿新的子任务继承，常规 rerun 也保留来源。

副作用认领在原任务树里按工具与参数寻找唯一业务记录，找到就复用原幂等键和状态，不再次发送；参数改变或存在多条候选不能自动猜测，写 response_lost 与人工核查事件。采购仍先烧确认 token，再按确定性业务键建单。死信“已处理”不等于外部副作用已成功，外部结果仍需按 tool_calls 的人工核查流程处理。

桌面 Run data 的死信区域可填写原因并选择上述动作，提供新任务链接。监控展示独立的基础设施、业务、内容修复、embedding、进程恢复计数和待处置死信；Grafana 有“恢复动作与预算”“待处置死信”面板，不使用 run_id 等高基数指标标签。
