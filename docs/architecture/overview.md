# 系统架构

从一条消息出发，看[聊天流程](chat-flow.md)。修改后端前先查[不变量](../INVARIANTS.md)。本文只说明模块边界、数据归属和定位问题的入口。

## 服务和数据

```mermaid
flowchart LR
    UI["React 桌面"] -->|HTTP| API["FastAPI"]
    API -->|业务读写、创建任务| PG[("PostgreSQL")]
    PG -->|到期 outbox| D["dispatcher"]
    D --> B["Redis / Celery broker"]
    B --> W["聊天、子任务、标题 worker"]
    W -->|认领、续租、结果、事件| PG
    W --> L["模型、工具和领域模块"]
    L --> PG
    L --> V[("Milvus 品牌向量")]
    W --> R["Redis 并发控制、会话锁、波次计数"]
    S["sweeper"] -->|清扫与对账| PG
    S --> D
    PG -->|已提交的事件| API
    API -->|SSE、轮询| UI
```

PostgreSQL 保存业务事实、Run 账本和待投递的任务。Celery 消息负责唤醒 worker，能否执行由数据库里的状态和租约决定。Redis 的波次计数丢失时，父任务仍可从 checkpoint 和子任务结果恢复。

| 修改目标 | 从哪里读起 | 需要保持的边界 |
|---|---|---|
| 页面、HTTP 和请求模型 | `frontend/src/`、[app.py](../../backend/app.py)、`backend/router/`、[runs.py](../../backend/routes/runs.py) | 桌面只读写 HTTP 接口。请求体定义在 `backend/schemas/` 模块层 |
| 会话和业务操作 | [service.py](../../backend/service.py) | 业务代码不依赖页面和 HTTP 框架。确认操作校验会话和提交依据 |
| 入队、调度和执行 | [运行时](runtime.md) | Run 和 outbox 同事务创建。重复投递不能重复执行副作用 |
| 规划和分派任务 | [聊天编排](orchestrator.md) | 模型给出任务和提及的公司，代码检查权限与依赖。只有聊天父任务写本轮对话 |
| 失败和恢复 | [错误处理](errors.md) | 统一分类、恢复决策和次数口径。外部操作结果不确定时转人工核查 |
| 进度和回复 | [SSE 与页面](sse.md) | 页面订阅父任务的公开事件，按序号补读。关闭页面不会取消任务 |
| 记忆和提示词 | [会话与记忆](memory.md) | 会话保留全文，提示词按预算取摘要、近期原文和可见备忘 |
| 持久化 | [Database 门面](../../backend/db/)、[迁移说明](../../README.md#数据库与迁移) | 只有 `backend/db/` 内部直接接触 ORM。业务实体按表、列、外键和索引建模 |

## 领域边界

| 领域 | 模型参与 | 代码和用户负责 |
|---|---|---|
| [采购](../domains/po.md) | 从对话、图片抽取固定槽位，解释草稿 | 代码选定 SKU，计算价格、MOQ、折扣和提交条件。用户确认后，令牌、订单与明细、会话关联一起提交 |
| [合同](../domains/contract.md) | 提取商业条款和原文依据 | 聊天草稿经用户确认后归档，直接导入接口成功时立即归档。采购还要检查合同适用日期 |
| [查数](../domains/text2sql.md) | 生成候选查询、解释结果 | 只读 SQL 校验与合作关系作用域约束数据范围 |
| [图表](../domains/charts.md) | 选择图型、标题和列名 | 代码校验列的用途，从查询行生成图表数据，独立查询图与月报配图分开显示 |
| [报表](../domains/report.md) | 拟定问题、撰写和修订章节 | 按期间读取事实、验证数字，确认后保存叙述报告 |
| [品牌资料](../../backend/brand_knowledge/) | 改写问题、据检索材料作答 | 按品牌检索、融合与可选重排，保留文件和页码来源 |
| [工具](../../backend/tools/) 与 [MCP](../../backend/mcp/) | 提供候选操作和参数 | 注册表声明副作用和审批要求，执行路径负责超时与幂等，详见[工具与确认边界](runtime.md#工具幂等与确认) |

## 如何定位一次请求

1. 从 `run_id` 查 `GET /api/runs/{id}`。排队或等待时先看状态、队列和子任务，详见[运行时](runtime.md)。
2. 在 `GET /api/runs/{id}/trace` 对照步骤、模型和工具调用。子任务的模型路由、质量检查需在发起调用的 Run 上查。页面丢事件时再核对[公开事件与游标](sse.md)。
3. 批量变慢时看 `GET /api/monitor` 的首次排队、认领、PLAN、子任务、模型、工具、ANSWER 和写入会话等阶段。部分阶段互相包含或并行，不能直接相加。
4. 失败增多时看错误类型、恢复动作、预算和待处置死信。副作用超时按[人工核查流程](errors.md)处理。

### 监控口径

[monitor.py](../../backend/services/monitor.py) 生成监控和服务目标。`/api/metrics` 返回当前经销商的 Prometheus 指标。Compose 内部抓取入口 `/api/metrics/scrape` 覆盖全部经销商，不依赖用户请求头。

| 指标 | 统计范围 | 服务目标 |
|---|---|---|
| 完成时间 | 成功结束的 Run。失败另计 | P95 < 60 秒，P99 < 120 秒 |
| 首次排队 | 已开始执行的 Run，从创建到首次开始 | P95 < 10 秒，P99 < 30 秒 |
| 失败比例 | 失败数 / 创建数 | < 1% |
| 发信、MCP 错误率 | 各自的错误数 / 调用数 | 分别 < 0.1% |
| 卡住的 Run | 排队超过 10 分钟或运行中租约过期 | 少于 10 条 |

账本给出 P50、P95、P99 和样本数，空样本返回 `null`。建 Run 之前的 HTTP 耗时、被拒请求的分母尚未单独采集。服务目标不能当作实测成绩。[压测报告](../evaluation/performance.md)另有样本门槛和客户端超时口径。

## 图示

[模型与工具调用图](diagrams/agent-call-paths.html) · [静态预览](diagrams/agent-call-paths.png) · [单轮聊天生命周期](diagrams/run-lifecycle.html) · [可编辑流程图](diagrams/agent-flow.drawio)

## 改动时核对

新增领域或工具时先明确谁提供输入、谁授权、谁能写业务数据。再检查失败能否追溯、重试是否安全、同一请求重放会不会重复提交。涉及状态迁移、模型路由、事件或记忆时，同步更新上表对应的专题和回归测试。实验条件、样本数和结果写入[评测文档](../evaluation/README.md)指向的记录。
