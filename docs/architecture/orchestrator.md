# 聊天编排

[一轮聊天](chat-flow.md)可能需要多次认领父 Run。每次认领时，[`execute_parent`](../../backend/orchestrator/parent.py) 都先看已经完成的步骤和 checkpoint，再决定是否规划、派下一波任务或生成最终回复。标题精修独立调度，见[运行时](runtime.md)。

## PLAN 产生什么

[`make_plan`](../../backend/orchestrator/plan.py) 读取本轮消息、附件名、是否有未完成采购单、最近对话和[记忆](memory.md)。提示词由 [`plan_system`](../../backend/orchestrator/prompt.py) 构造。计划只描述任务和依赖，`kind` 由代码根据名字确定。

例如，查询后再翻译的计划可以写成以下形式。

```json
{
  "tasks": [
    {
      "id": "orders",
      "name": "data_agent",
      "title": "查询订单",
      "input": {"question": "本月订单总额是多少？"},
      "depends_on": []
    },
    {
      "id": "translate_orders",
      "name": "translate",
      "title": "翻译结果",
      "input": {"target_language": "英文"},
      "depends_on": ["orders"]
    }
  ],
  "company_mentions": [],
  "refers_to_current": true,
  "declined": null
}
```

`company_mentions` 是用户提及的公司、品牌和经销商名。`refers_to_current` 记录是否指代当前品牌，不单独决定权限。`declined` 在无拒绝时为 `null`。模型可以指出 `not_supported` 或 `need_user_confirm`，由代码生成作答材料。普通拒绝只在没有可执行任务时采用。

### 校验与修复

[`plan.py`](../../backend/orchestrator/plan.py) 将结构检查和可执行任务筛选分开。首次生成后最多再修复一次、简化一次、修复一次。内容纠正和执行失败重试[分别计数](errors.md)。

| 最后一次检查的结果 | 处理 |
|---|---|
| 无任务的合法计划 | 鉴权通过后直接回答，不再让模型选择工具 |
| 缺少任务标识、名称或重复标识 | 跳过无效项，记录 `dropped` |
| 工具或代理未知，依赖项被丢弃或不存在 | 保留能执行的任务，将被拒任务和失去依赖的任务写成失败结果，传给 ANSWER |
| 非法 JSON、不可用的截断输出、依赖成环等致命错误 | 记录 PLAN 失败与 `plan_note`，不派子任务，附带「计划没有生成」的说明进入作答 |
| 模型调用本身抛出异常 | 交给统一[错误处理](errors.md)，不伪装成空计划 |

`planned` 表示已保存规划结果。判定计划能否执行时还要看 `plan_note`、步骤错误和 `rejected`。修复次数、拒绝项、提及的公司和任务内容均可从 PLAN 步骤核对。

### 任务归一化

| 计划中的名称 | Run 类型 | 执行和补充规则 |
|---|---|---|
| `po_agent` | `po` | `po.draft`，同一计划保留一项采购任务。只起草，价格和业务规则由采购代码计算 |
| `contract_agent` | `contract` | `contract.read`，解析用户提供的文件。缺附件时按下文分流 |
| `report_agent` | `report` | `report.draft` 自行派发查数与搜索任务。若计划把查数列为报表依赖，一并去掉重复查数和那条依赖 |
| `data_agent` | `data` | `data.query`，单独查数且不依赖其他任务时用 `deliver=answer`，其他组合保留数据给下游 |
| `brand_agent` | `brand` | `brand.search`，在会话对应品牌内检索 |
| 原生或已启用的 MCP 工具 | `tool` | 用注册名称执行，例如 `web_search`、`translate`、`exchange_rate`、`send_email` |

用户明确要上传合同却没附文件时，`route_missing_contract_file` 移除解析任务和相关依赖，补一条 `need_file`，即使还在做其他任务也要提醒用户。用户只问合同条款时，误排的无附件解析任务改为查已有数据。

## 公司鉴权

[`authorize`](../../backend/orchestrator/auth_gate.py) 在取得可执行计划后、派出第一波任务前运行。它合并模型提及的名字和原文词典匹配，处理别名和代词，再用当前合作关系判断。查数与品牌检索的品牌范围取自会话。

| 情况 | checkpoint | 结果 |
|---|---|---|
| 当前页面品牌、自己的经销商，或未点名其他公司 | `auth_allowed` | 允许继续 |
| 同一经销商有合作的其他品牌 | `auth_blocked`，`wrong_context` | 提示切换品牌页面 |
| 无合作、查无此公司、多个候选无法区分 | `auth_blocked`，`denied` | 统一回复「未查询到该公司相关信息。」 |

同一句出现多种限制时，`denied` 优先。被拒的父 Run 返回固定话术，不派子任务、不调 ANSWER。checkpoint 也不区分无合作和查无公司，避免从轨迹推断公司是否存在。

恢复时，已鉴权、已经派波或已有子任务的计划沿用进度。`auth_blocked` 直接读回原话。计划不可用时没有可派任务，直接传递失败说明。

## 波次与恢复

`ready_wave` 选择所有依赖均已结束且自身尚未完成的任务。同一波的子任务分别通过 outbox 投递。子任务还可继续派任务，例如[报表](../domains/report.md)会并行派发查数和检索，恢复后根据已有查询结果标记风险。

### 派出一波

1. [`dispatch_wave`](../../backend/orchestrator/gather.py) 先找出已有终态结果，生成 `wave_id`，调用 Redis `begin_turn`。计数先于数据库提交建立，避免极快的子任务回写时找不到计数。
2. `_collect_prior` 校验依赖结果。[`_arguments_for`](../../backend/services/task_run.py) 可以用上游结果填补缺失的翻译正文、发信正文等参数。模型不应为未完成的任务编造正文。
3. [`commit_task_wave`](../../backend/db/database/run.py) 在同一事务中创建子 Run、`run.created` 和 outbox，向父 Run 写入 `tool.started`、checkpoint 和 `waiting_for_tasks`，释放父租约。子任务键为 `chat:{session_id}:{owner_run_id}:{task_id}`。已存在的子任务不会重复创建 outbox。
4. 事务没有成功挂起父任务时清掉 Redis 计数。提交成功后再投递。等待期间父任务不占 worker。

每个子任务带有 `owner_run_id`、`task_id`、`wave_id`、工具名、输入和依赖结果。`owner_run_id` 指直接派发者。`parent_run_id` 记录重跑、重放或独立标题的来源，不用于等待和取消子任务。

### 结果如何回到父任务

结果包含 `id`、`kind`、`name`、`ok`、`error`、`payload`，并以 `status` 表示 `succeeded`、`failed` 或 `skipped`。兼容旧结果时可缺少 `status`，有值时必须合法。`ok=false` 是有效的失败材料。缺少必填字段、标识不匹配或类型错误会阻止依赖派发，不能补空对象冒充成功。

[`finish_child`](../../backend/orchestrator/gather.py) 先通过 `record_child_wave_result` 写入父 checkpoint 和工具结果事件，再用 Redis `store_result` 更新本波计数。计数归零的 worker 尝试重新入队父任务，成功后清理波次键并投递。Redis 写回失败时仍有数据库记录可供[清扫对账](errors.md)。

| 恢复位置 | 如何避免重复 |
|---|---|
| 规划结束 | 读取 `state_json.orchestrator` 中的 `tasks`、`finished`、`results`、`wave_id` 等字段，保留失败和拒绝的结果 |
| 子任务已完成 | `tool_done` 或已有工具调用记录可复用。副作用调用的结果不确定时转人工核查 |
| 收齐一波 | 同一任务以父 checkpoint 已保存的结果为准。`collect_wave` 从子 Run 的 `output_json` 和 Redis 补齐缺项 |
| 缺少父 checkpoint | `recovered_plan` 尝试从已保存的 PLAN 步骤、拒绝项和子 Run 重建进度 |
| 已有最终回复 | 优先取 `answer_done` 或已完成的 ANSWER 步骤，避免再次生成 |

## ANSWER 与写入会话

[`compose_answer`](../../backend/orchestrator/parent.py) 读取用户原话、近期对话、备忘、摘要和本轮全部结果。成功、失败、跳过都要传给模型。用户点名的月份没有数据时，代码校正首句。需要展示查询明细时，按结果补上预览。

`execute_chat` 把工具结果转换成页面需要的草稿、图表和来源。父任务在 `hold_session` 锁内重读会话，由 [`save_reply`](../../backend/orchestrator/speak.py) 按 `run_id` 去重写入。鉴权拒绝也走这条保存路径。子任务可以生成草稿，但不直接向会话追加助手回复。

相关回归见[编排契约](../../tests/test_orchestrator_contract.py)、[鉴权](../../tests/test_auth_gate.py)、[波次并发](../../tests/test_fanout.py)和[会话并发](../../tests/test_session_concurrency.py)。
