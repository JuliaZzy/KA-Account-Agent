# 业务查数与只读 SQL（Text2SQL）

问「9 月各品类采购了多少箱」时，[编排器](../../backend/orchestrator/plan.py)把 `data_agent` 任务交给 [`data.query`](../../backend/services/session_tools.py)。查询要同时返回品类和箱数。追加「画成柱状图」时，同一任务带上 `chart=true`。要整份[月报](report.md)时，由报表流程安排取数。

查数读取已经入库的订单、付款、销售事实、产品目录和协议条款。查数无需确认，也不能用它修改业务记录。写入流程见[采购单](po.md)和[合同](contract.md)。

## 这个问题应该算哪一个数

| 用户问法 | 数据来源与计算口径 |
| --- | --- |
| 9 月各品类采购了多少箱 | 按 `purchase_orders.submitted_at` 选下单月，连接 `purchase_order_items`，从 `products.category` 取品类。按品类汇总 `quantity`，单位为箱 |
| 9 月下单和预计 9 月到货各有多少单 | 下单用 UTC 时间戳 `submitted_at`，预计到货用日历日 `eta_date`。连接明细后按订单去重计数。只问已完成时加 `status = 'completed'` |
| 每个品类的采购金额是多少 | 明细的 `line_total` 已含箱数，直接相加。整单折后金额看订单头 `total_amount`，同一张订单的多行明细会重复这个值 |
| 9 月各渠道销售额是多少 | 通过 `sales_reports` 确认期间，汇总 `report_facts` 中 `status = 'confirmed'`、`metric_key = 'revenue'` 的 `numeric_value`。销量、库存和已被替换的事实须排除 |
| 每位工作台用户各下了多少单 | 订单只记录合作关系和经销商归属。缺少下单人字段，不能根据聊天会话推断 |

[查数提示](../../backend/text2sql/prompt.py)要求在一条查询里算出合计、平均、比较或占比。占比应同时返回分子、分母和比例。多次尝试最终只选一份结果，所以需要比较的两个期间必须同时返回。SQL 执行成功仍需核对指标、单位、期间及分组是否符合原问题。

## 为什么只能看到当前合作关系的数据

1. [公司鉴权](../../backend/orchestrator/auth_gate.py)先处理用户点名的公司。需要切换品牌页时，用户应在对应页面重新提问。实际查询使用当前会话绑定的合作关系、品牌和经销商编号，模型传入的其他编号不能切换范围。
2. [表目录](../../backend/text2sql/table_metadata.py)同时定义可见列与临时视图。订单、协议、报表按合作关系过滤，明细通过父表限定范围。目录和品牌资料按品牌过滤。备忘只给当前用户及共享行。工作台用户、会话、审计日志和叙述报告不向查数开放。
3. [校验器](../../backend/text2sql/sql_validator.py)解析 PostgreSQL 语法树，只接受单条只读查询，可带 `WITH`。它检查表名、函数、写操作、模式前缀及行数限制，也拦截连接明细后对订单头金额求和或平均的常见错误。
4. [数据库执行器](../../backend/db/database/text2sql.py)创建临时视图并固定搜索路径，切换为 `text2sql_reader` 执行。单条语句限时 8 秒，等锁限时 2 秒，退出时回滚事务。查询日志另行保存。

## 一次没查对会怎样

[查询循环](../../backend/text2sql/text2sql.py)先看表结构，再执行查询并观察结果。每题最多 10 轮动作，其中最多 2 次有效查表、3 次 SQL 尝试。校验没通过也占一次 SQL 尝试。动作 JSON 无法使用时最多修复 2 次，同样计入总轮数。模型服务故障和预算耗尽按[运行时错误处理](../architecture/errors.md)处理。

错误、缺列或结果形状不符会反馈给模型。例如问月均金额却只返回每月明细，系统会提示改写为聚合。后续改写失败时可以保留先前成功的结果。模型自评分用于选取候选，不能替代业务口径核对。

## 怎样区分无数据、截断和失败

先看 `data.query` 工具结果的 `ok` 和原始行。再看 [`prompt_view`](../../backend/text2sql/text2sql.py) 交给回答模型的预览，其中另有 `no_matching_records` 和 `shown_rows`。

| 观察到的结果 | 应怎样解释 |
| --- | --- |
| `ok=false` | 本次没有可交付的结果。查看 `error_type`、`error` 和 `missing_columns`，不能据此声称没有订单或金额为零 |
| 成功且 `no_matching_records=true` | 没有记录可汇总。包括空行集，或唯一一行只含空值和计数列的零值。计数列按列名中的 `count` 或 `cnt` 识别 |
| 成功且 `total=0` | 普通金额列的零是有效数值，与空集求和返回的 `NULL` 分开处理 |
| `truncated=true` | 查询触及系统行数上限，默认 200 行。系统可去掉顶层限制另查总行数。用户指定的较小 `LIMIT` 会保留，例如只要前 5 名 |
| `shown_rows < row_count` | 回答模型只拿到部分行，预览最多 50 行。例如查到 120 行时，查询可以完整返回，但模型只看前 50 行 |

列明细时，[回答逻辑](../../backend/orchestrator/parent.py)会在成功且只展示部分行时补上总行数、预览行数和排序提示。要合计时应回到查询里聚合，不能加总预览里的数来代表全量。

## 下游能拿到什么

- 单独查数且没有依赖时，`deliver=answer` 不强制列别名。组合任务使用 `deliver=data`，指定了必需列就逐一核对列名，忽略大小写。用尽尝试仍缺列时标记失败。
- 出图使用查询行和 `column_roles` 标出的维度与度量。查询成功但[图表](charts.md)未生成时，数字仍可回答。是否实际出图看 `chart.produced` 和回答材料中的 `charts_drawn`。
- 排查数字不符时，用 `log_id` 对照当次 SQL、轮次、行数和错误。`rows_handle` 指向查询日志，按它取数会在核对合作关系后重新执行已保存的 SQL。底层数据可能已变化，历史核对应保留当次结果。

回归入口见[查数与隔离测试](../../tests/test_text2sql.py)、[公司鉴权测试](../../tests/test_auth_gate.py)和[编排与预览测试](../../tests/test_orchestrator_contract.py)。
