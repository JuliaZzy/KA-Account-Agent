# 记录 40：记录 39 的问题与本轮修改

来源是 [记录 39](39-full-regression-20261202.md)，代码 `b776b02` 加当时未提交的工作区。离线测试通过（后端 835、前端 53、E 相关 277）。下面先对照历史实验，再记问题。每一题后面的解决方案是已经写进代码的做法。A/B/C 三关金标还没重跑，下面的数字仍是记录 39 的读数。

历史口径：问候取记录 02、03、06、08、09、10、13 的成功样本；金标取记录 35（核心 35/37）和记录 23（开发集 31/33、留出集 30/30）；领域取记录 24（B2）和记录 26 / 31（混跑）。阶段耗时来自本轮 `full-20261202-clean` 里的 stage breakdown，以及同目录保存的历史 A2、A3 分解。

词表漏判单列在最后，不和功能失败混在一张表里。

## 和历史实验的对照

质量退步集中在核心聊天、开发集、B2 采购和合同、以及四组混跑。留出集和 B2 查数的硬检查没有掉。核心聊天变快，是因为几道「红牛」题在规划阶段就被拒绝，没有进入采购和合同。

| 批次 | 历史硬检查 | 本轮 | 历史 P50 | 本轮 P50 | 历史出处 |
|---|---|---|---|---|---|
| 核心聊天 | 35/37 | 29/37 | 10.25 秒 | 8.83 秒 | 记录 35 |
| 开发集 | 31/33 | 28/33 | — | 8.79 秒 | 记录 23 |
| 留出集 | 30/30 | 30/30 | — | 9.88 秒 | 记录 23 |
| B2 查数 | 24/24 | 24/24 | 10.78 秒 | 74.33 秒 | 记录 24 |
| B2 报表 | 20/21 | 18/21 | — | 79.33 秒 | 记录 24 |
| B2 采购 | 26/26 | 15/26 | 9.74 秒 | 16.05 秒 | 记录 24 |
| B2 合同 | 24/24 | 12/24 | 10.31 秒 | 4.24 秒 | 记录 24 |
| d-w3 | 45/50 | 33/50 | 37.65 秒 | 91.14 秒 | 记录 26 |
| d-w5 | 48/50 | 31/50 | 22.41 秒 | 85.87 秒 | 记录 26 |
| d-w10 | 49/50 | 33/50 | 25.93 秒 | 82.50 秒 | 记录 26 |
| org-w12 | 48/50 | 37/50 | 18.41 秒 | 75.30 秒 | 记录 31 |

B2 合同 P50 从 10.31 秒降到 4.24 秒，是「红牛」被提前拒绝，路径变短，不是读合同变快。核心聊天 P50 从 10.25 秒降到 8.83 秒，同一原因。B2 查数和四组混跑的 P50 升高，见问题 1：父任务恢复后空等约 60 秒，再叠加子任务排队。

问候没有质量分，只比延迟和降级。历史 A3（记录 13）标题 worker 是 3；本轮记录 39 写明标题 worker 是 2。

| 批次 | 完成 | 历史 P50 / P95 | 本轮 P50 / P95 | 本轮降级 |
|---|---|---|---|---|
| s1 | 10/10 | 4.07 / 12.45 秒 | 7.92 / 11.85 秒 | 0 |
| s2 | 20/20 | 3.72 / 6.77 秒 | 5.61 / 8.00 秒 | 0 |
| s3 | 50/50 | 6.58 / 10.73 秒 | 5.90 / 7.82 秒 | 0 |
| s4-r1 | 30/30 | 4.69 / 8.46 秒 | 7.59 / 10.53 秒 | 0 |
| s4-r2 | 30/30 | 4.64 / 8.46 秒 | 6.63 / 9.57 秒 | 0 |
| s4-r3 | 30/30 | 4.58 / 8.22 秒 | 8.39 / 14.13 秒 | 2 |
| a1 | 50/50 | 4.92 / 11.80 秒 | 7.00 / 9.82 秒 | 0 |
| a2 首轮 | 500/500 | 4.91 / 6.46 秒 | 1.57 / 7.44 秒 | 1305 |
| a2-r2 | 500/500 | 4.91 / 6.46 秒 | 6.76 / 9.78 秒 | 1 |
| a3-r2 | 2000/2000 | 5.01 / 7.61 秒 | 7.25 / 11.52 秒 | 16 |

s3 的 P50 和 P95 都低于历史。A2 首轮的 1.57 秒不是变快，见下面的熔断。拿来比代码的是 a2-r2 和 a3-r2。

## 问候变慢：两次模型调用都变长，聊天没有排队

健康路径上，聊天首次排队中位数仍是 0.01 秒。变慢全部在两次 Qwen 调用里面。

| 步骤 | 历史 A2（500） | 本轮 a2-r2 | 历史 A3 r3（2000） | 本轮 a3-r2 |
|---|---|---|---|---|
| `orchestrator.plan` 中位数 | 2.27 秒 | 3.34 秒 | 2.35 秒 | 3.58 秒 |
| `orchestrator.answer` 中位数 | 2.17 秒 | 2.91 秒 | 2.15 秒 | 3.18 秒 |
| 聊天执行墙钟中位数 | 4.73 秒 | 6.56 秒 | 4.84 秒 | 7.09 秒 |
| 计划输入 / 次 | 2458 | 2804 | 2458 | 2804 |
| 作答输入 / 次 | 279 | 917 | 279 | 917 |
| 计划输出 / 次 | 6 | 24 | 7 | 24 |

a2-r2 的墙钟比历史多 1.83 秒，两次调用的中位数之和多 1.81 秒，对得上。

输入变长是代码侧能对上的部分。历史作答一次只有 279 token，装不下现在的 `ANSWER`（`backend/orchestrator/prompt.py`，约 1500 字：截断、空月、图表、跨品牌 scope、草稿不能当已下单）。本轮作答 917 token，就是这段系统提示加一句问候。计划从 2458 增到 2804，差在工具目录和后来加上的 `company_mentions`、`chart`、`deliver`、`columns`、`title`。计划输出从 6 token 增到 24，是空计划也要带这些字段。

多出来的大约 1 秒不完全由这点 token 解释。s3 同模板反而比历史快，说明供应商时段也有一份。聊天座位没有贡献。

**解决方案：** 已改作答提示的拼法，见文末 L1。计划 schema 仍要求空计划带上 `company_mentions` 和 `refers_to_current`，所以计划输出那 24 token 这次没有拿掉。

费用跟着 token 走。a2-r2 估算 ¥0.227902，历史 A2 ¥0.151372。聊天输入中位数 3721，历史 2737；输出中位数 30，历史 11。

## 降级

降级是路由换到 DeepSeek，不是标题失败。标题失败是另一条，见问题 7。

**A2 首轮，1305 / 1500 次。** 58 次是 Qwen 真失败：56 次连接错误，2 次超时。其余 1247 次是熔断打开后跳过主模型。调用分布是 DeepSeek 聊天 862、标题 443，Qwen 聊天 138、标题 57。P50 1.57 秒、费用 ¥0.455 都是备用模型路径，不能和历史 Qwen 的 4.91 秒、¥0.151 比。记录 39 写明容器没有设置代理环境变量，只读探测后来又能连上，证据不够把这 56 次连接错误归到 VPN、供应商或某段代码。熔断本身按设计工作：主模型连续失败后不再打它。

**恢复后的 a2-r2，1 次。** 500 次聊天计划和 500 次作答都在 Qwen 上成功。这一次是标题：1 次 Qwen 失败后落到 DeepSeek，499 次标题仍是 Qwen。聊天 P50 6.76 秒可以拿来和历史比。

**s4-r3，2 次。** 30/30 完成。两次都是 Qwen TLS 连接错误，然后 DeepSeek 成功。P95 被拉到 14.13 秒（历史 8.22 秒）。s4-r1、s4-r2 降级是 0。

**a3-r2，16 次。** 阶段分解里 Qwen 失败是计划 5 次、作答 7 次，对应 DeepSeek 计划 5 次、作答 7 次；标题另有 3 次 DeepSeek。聊天 2000/2000 仍收到回复。这 16 次抬高 P95（11.52 秒，历史 7.61 秒），解释不了 P50 从 5.01 秒到 7.25 秒，P50 来自上面两次调用变长。

健康检查把降级次数大于 0 判为未通过。s1、s2、s3、s4-r1、s4-r2、a1 是 0 次。这条门槛保留。A2 首轮这种批次不能拿来和历史 P50、费用比，要重跑到降级为 0 才算数。

**解决方案：** 先补证据，不改熔断范围。见文末 L2。标题失败仍和聊天共用 Qwen 的熔断计数。

## 问题 1：父任务恢复后占满派发名额

查数 P50 从 10.78 秒升到 74.33 秒。领域混跑的超时和 `CAPACITY_TIMEOUT` 也主要来自这里。

子任务结束后，父任务从 `waiting_for_tasks` 回到 `queued`。`backend/db/database/run.py` 的 `_transition` 会再插一条 pending outbox，上一次执行留下的 outbox 仍是 `dispatched`。`count_inflight` 用 `EXISTS`：只要这条 run 有任意一条 `dispatched` 的 `execute_run` outbox，queued 状态也算占座。`backend/services/dispatcher.py` 的 `_inflight_room` 要求已用座位小于上限，用户默认上限是 5。

B2 查数首批 5 个同用户请求因此互相占满 5 个座位。新 outbox 被 `defer_pending_outbox` 不断后推，直到 sweeper 按 `queue_unclaimed` 重发旧消息。恢复间隙中位数约 66 秒，对应 `KA_ACCOUNT_REDISPATCH_AFTER_SECONDS` 的默认 60 秒。只有 1 个恢复任务时座位还有空，串行不出现这段等待。`park_for_capacity` 会把更早的 `dispatched` 标成失败，恢复这条路径没有做同样的事。

原始统计在 `docs/experiments/exports/full-20261202-clean/wave-resume-audit.json`。正式轨迹里，超过 10 秒的恢复间隙多数带 sweeper 重投，最长超过 70 秒，d-w3 前半有一次 118.59 秒。

领域混跑里 `plan-02`、`rpt-01`、`rpt-07`、`t2s-01` 至 `t2s-05`、`t2s-07` 的失败码是 `data` / `chat` / `tool` 的 `CAPACITY_TIMEOUT`。这些题在金标串行里能通过。子任务自己的时长预算（data 为 180 秒）被这段空等吃掉。

| 批次 | 硬检查 | 客户端超时 | P50 | 根任务 |
|---|---|---|---|---|
| d-w3 | 45/50 → 33/50 | 4 → 5 | 37.65 → 91.14 秒 | succeeded 49，failed 1 |
| d-w5 | 48/50 → 31/50 | 1 → 6 | 22.41 → 85.87 秒 | succeeded 49，failed 1 |
| d-w10 | 49/50 → 33/50 | 0 → 4 | 25.93 → 82.50 秒 | succeeded 45，failed 5 |
| org-w12 | 48/50 → 37/50 | 0 → 0 | 18.41 → 75.30 秒 | succeeded 48，failed 2 |

**解决方案：** 已改。`_transition` 在 `waiting_for_user` 或 `waiting_for_tasks` 回到 `queued` 时，先把该 run 上仍是 `pending` 或 `dispatched` 的 `execute_run` 记为失败，再插入新的 pending。`count_inflight` 只认每个 run 最新的一条 outbox，并且它必须仍是 `dispatched`。`outbox_jobs` 上有部分唯一索引 `uq_outbox_execute_live`：同一个 `run_id` 同时最多一条 `pending` 或 `dispatched` 的 `execute_run`。插入新消息、租约丢失重投、失败重试都会先作废旧的再插入。容量让座复用最新一条，并作废其余还没结束的消息。建索引前，迁移会把每个 run 多出来的旧消息标成失败。

## 问题 2：「红牛」对不上 Red Bull，当前页面也被拒绝

核心聊天因此多失败 `con-qa-02`、`con-qa-04`、`po-03`、`po-04`。四题都在 Red Bull 页面 `ps-liancai-13` 上，输入写的是「红牛」。

品牌表只有英文名。`backend/db/database/brand.py` 的 `auth_brand_candidates` 用精确名和 `pg_trgm`，`红牛` 对不上 `Red Bull`。`backend/orchestrator/auth_gate.py` 把对不上的提及收成 `NOT_FOUND`，整轮停在规划，回复固定是「未查询到该公司相关信息。」采购子任务不会派发，合同条款也不会读。

同一题不稳定，因为取决于规划有没有把「红牛」放进公司提及。B2 采购里 `po-03` 第 4 次、`po-04` 第 3 次和第 5 次没有被提前拒绝，草稿写出来了；其余重复都是那句固定拒绝。`b2_po` 26/26 → 15/26、`b2_contract` 24/24 → 12/24，差的就是这几题的重复次数，不是采购计价或合同读取坏了。

`con-qa-04` 在记录 35 也失败，当时是走了网页搜索。这一轮的原因换成了别名没解析。

**解决方案：** 已改。`brands` 增加 `aliases text[]`（迁移 `d4a1b2c3e5f6`）。目录里的中文名写进这条迁移：百味来、家乐氏、雀巢、奥利奥、哈瑞宝/哈利波、费列罗、瑞士莲、亨氏、品客、妙卡、依云、博奈、美极、碧悠、红牛，另加拉瓦萨、立顿、桂格。`auth_brand_candidates` 先按规范化后的名称或别名精确匹配（得分 1），未命中再走 `pg_trgm`。问句里的别名会换成目录名再鉴权。当前页的别名放行，同一经销商的其他品牌仍要求切换页面。库里没有的公司仍然是「未查询到该公司相关信息。」别名不放进查数视图。

## 问题 3：订单头金额在明细 JOIN 之后被求和

`purchase_orders.total_amount` 已经是整单金额。再 JOIN `purchase_order_items` 后对它 `SUM`，一张单有几行就被加几次。

`t2s-19`（2025 年平均每箱采购金额，标准答案 34.69）前两次 SQL 是 `SUM(line_total) / SUM(quantity)`，回答正确。第三次写成 `SUM(po.total_amount)` 再 JOIN 明细，回答 104.06，正好三倍。硬检查因此失败一次。

`rpt-09` 第 2 次的月度趋势是同一类 SQL，月合计写成 34998.93，正确值 11666.31，也是三倍。同一次回复里的品类明细用的是 `SUM(i.line_total)`，品类数字仍是对的。

`backend/text2sql/prompt.py` 只写了「金额列已经算好，不要再乘数量」。`backend/text2sql/sql_validator.py` 不拒绝这种 JOIN 后的头金额求和。

**解决方案：** 已改。数据字典里 `purchase_orders.total_amount` 写明：订单头金额只在不 JOIN 明细时使用，JOIN 之后用 `SUM(line_total)`。明细视图本来就不带订单头金额。`sql_validator.py` 在 JOIN 了 `purchase_order_items` 后又对订单头的 `total_amount` 做 `SUM` 或 `AVG` 时拒绝，并把原因回灌给模型。列先按别名归到真实表再判断。

## 问题 4：明细超过行数上限时，第三次把结果滤空

`t2s-27` 要求列出全部采购明细。库里该合作关系有 201 行，系统行数上限是 200。硬检查要求回答里出现 201，并且 SQL 只读。

- 第 1 次只返回了「67 张采购单，201 行明细」，没有明细列表。硬检查通过，用户要的列表没有。
- 第 2 次列出前 50 行，并写明共 201 行。硬检查通过。
- 第 3 次 SQL 先数出 `total_lines`，再 `WHERE line_count.total_lines <= 200`。201 行被整段滤掉，回答「本次查询没有数据」。硬检查失败。

触发行数上限时，`backend/text2sql/text2sql.py` 的提示是改成聚合、加筛选，或写明确的 `LIMIT`。第 3 次把「加筛选」用成了「超过 200 行就不要这些行」。

开发集 31/33 → 28/33 的五次失败是：`rpt-09` 三次、`t2s-19` 第三次、`t2s-27` 第三次。

**解决方案：** 已改。超限提示改为：不要用 `WHERE` / `HAVING` 把超限的数据丢掉，改为聚合，或 `ORDER BY ... LIMIT N` 并写明总行数。上一次查到了行、这一次变成 0 行，这次结果作废并回灌「改写不能把数据全部滤掉」。作答提示在材料里出现截断时要求给出总数加前几行或汇总，不能回答没有数据。

口径变更：`t2s-27` 增加硬检查 `lists_detail_rows`。回答里要有总行数，并且至少出现 3 个 `PO-` 单号。改之前只要求出现 201，第 1 次那种「67 张单、201 行、没有列表」会通过。改之后判失败。旧口径和新口径都要报，不要只用新数字覆盖记录 39。

## 问题 5：要柱状图时，品类查询被收成饼图

`backend/report/charts.py` 的 `chart_role` 看到「品类」或「分类」就返回 `pie_category`，允许的图类型只有饼图。`wants_category_pie` 本来要求同时出现「品类」和「饼/占比」，`chart_role` 没有用这个条件。

`rpt-09` 要求 2026 年 9 月采购月报，以及各品类采购金额和采购箱数的对比柱状图。三次都生成了品类金额饼图，另加一张单品金额/箱数柱状图，没有品类箱数这一系列。第 2 次回答写明柱状图因维度不匹配被丢掉。品类金额和箱数的文字（Dairy 4884.00 / 111 箱等）三次都对，缺的是要求的那张图。报表硬检查 20/21 → 18/21，未通过的是这题。

**解决方案：** 已改。这一问自己写了图型就用它。只说品类、没指定图型，仍是饼图。品类题再配上用户原话里的「柱状 / 条形 / 对比」，角色是 `bar_category`：允许柱状和条形，维度必须是品类，提示要求金额和箱数分成两个系列。产品题不因整份月报里出现「品类饼图」被改成饼图。月度趋势题自己写了趋势标记时，不被同一条消息里的柱状图改掉。

## 问题 6：两个汇总数并在一行时，柱状图画不出来

`rpt-06`：对比 2026 年 9 月采购金额和销售额，用柱状图。记录 35 同题已失败。这一轮数字是对的（采购 11990.17，销售 2231.20），SQL 也把两个数放在同一行。回答明确说图表没生成。结果行没有文本维度，柱状图标签对不上查询里的文本列，图被丢掉。B2 报表三次都是这个结果。

**解决方案：** 已改。结果恰好一行、没有文本维度、至少两个数值列，并且这些列单位一致（同为金额或同为数量）时，画图前转成 `name` / `value` 长表。金额和箱数混在一行里不转、不画。

## 问题 7：标题 worker 回到 2，120 秒从创建时开始算

`backend/run_policy.py` 里 `open` 的 `max_duration_seconds` 是 120。截止时间在 `backend/db/database/run.py` 插入 run 时写成 `created_at` 加上这段时长，排队算在里面。

记录 12 已经测过：标题 worker 并发 2 时吞吐约 0.8 条/秒，追不上对话完成速度，2000 条标题排队中位数 244 秒。记录 13 把并发调到 3 之后，标题排队中位数 0 秒、最长 7 秒，2000/2000 成功。本轮记录 39 写明标题 worker 是 2。

本轮 A3 的阶段分解：

| | 历史 A3 r3（worker 3） | 本轮成功的标题 | 本轮失败的标题 |
|---|---|---|---|
| 条数 | 2000 | 1444 | 556 |
| 首次排队中位数 | 0.01 秒 | 113.65 秒 | 117.23 秒 |
| 执行墙钟中位数 | 2.34 秒 | 3.00 秒 | 3.05 秒 |

执行本身大约 3 秒。失败是排队到 115 秒左右才开始，离创建后 120 秒的截止只剩几秒，码是 `COST_BUDGET_EXCEEDED`，消息是 run duration exceeded，不是供应商余额。556 个失败里 58 个已经改过标题。另有 497 次 `model.started` 没有对应的结束事件，已记录费用可能漏掉取消中的用量。

a2-r2 只有 500 条，标题排队中位数 50.75 秒（历史 A2 同口径 57.76 秒），500/500 都在 120 秒内完成。积压要到 2000 条才撞上截止时间。

**解决方案：** 并发保持 2，这是当前基准，不改回 3。标题仍是一开始就执行，不改回最后再跑。`scripts/check_invariants.sh` 检查 `compose.yaml` 里 title-worker 的 `--concurrency` 必须正好是 2。没有新增 `DEADLINE_EXCEEDED` / `QUEUE_EXPIRED`，也没有把已经写上标题的 run 改判成功。取消路径里 `_cancelled` 已经会写 `model.failed`，用量记为 unknown，这次没有再改估算。

## 问题 8：月报三次 JSON 没解析过，重试成功后仍写进最终回复

`org-w12` 的 `plan-02` 第 2 次，导出在 `docs/experiments/exports/full-20261202-clean/org-w12-pre-raw/plan-02-2.json`。问句是「出一份2026年9月的采购月报」。父任务 `run_4814891f92ff42218d4007637618e545` 是 `succeeded`，月报子任务 `run_4adf81d3c9dd46de919c3d60fc4bf13e` 也写出了正文和图表。这三次不影响任务成败，优先级低于 P1 到 P7。

三次都是 `deepseek-flash` 的 `model.failed` / `INVALID_JSON`，下一次同类调用成功。

| 事件 | 步骤 | 输出 |
|---|---|---|
| `evt_a06d38ad1ad246488f8d3ed2a32be994` | `code.fix` | `Extra data`。一段完整 JSON 后面是英文自言自语（`Wait, the schema requires fixed_code…`），再重复一遍 JSON |
| `evt_5b54d2c77e1246418a38ac90de6218d1` | `code.fix` | `Extra data`。一行 JSON 后面又包了一段 ` ```json ` 围栏，围栏只在整段都被包住时才会剥掉 |
| `evt_08db73666c284f638385ffc9c60ef4e8` | `report.write` | `Invalid control character`。字符串值里有原始换行 |

当时的解析只剥整段围栏再 `json.loads`，多出来的文字和字符串里的换行都会整段作废。

最终回复里的「代码没有跑通」来自 `backend/codefix/fix.py` 的 `format_failures`。解析失败被记成步骤失败，经报告 `warnings` 进了父任务作答材料。重试已经成功，这句仍留在回复里。

两次 `code.fix` 修的都是 `NameError: name 'pd' is not defined`。片段禁止 `import`。子进程里虽然装了 pandas，但 `exec` 把预置名字放进另一份 locals，`analyze()` 只在定义时的 globals 里找 `pd`，所以每次月报都先必败一次，再多一次修复调用。

**解决方案：** 已改。不改变记录 39 的通过率读数。`org-w12` 的 `plan-02` 没有拿真实模型重跑，所以还没有「`INVALID_JSON` 为 0 或全部 `recovered`」的新轨迹。

1. `parse_model_json` 先整段 `json.loads`。失败后再用 `JSONDecoder(strict=False).raw_decode`，取第一个必填字段齐全的对象。截断的 JSON 仍然报错，走原来的重试。被放宽收进来的那一次在 `model.completed` 上记 `json_extra_data_tolerated`。
2. `code.fix` 不再把代码塞进 JSON，只取第一个代码块。DeepSeek 的 chat 在没有 tools、带了 schema 时加上 `response_format={"type": "json_object"}`。报告提示要求只输出一个 JSON 对象，不要其他文字。
3. 解析失败且后面还有重试时，`model.failed` 带 `will_retry`，活动流不把它画成步骤失败；下一次成功标 `recovered`。只有重试耗尽才进失败材料。「没有跑通」只在代码跑完仍失败时出现。
4. 沙箱用同一份字典当 `exec` 的 globals，预置 `pd`、`pandas`、`np`、`numpy`、`math`、`statistics`、`json`、`collections`、`re`、`datetime`。写代码和修复提示列出这些名字，并写明不要 `import`。

## 不计入功能失败

这些回复符合题目要求。记录 39 当时硬检查没过，是因为 `docs/experiments/golden_set/score_golden.py` 的词表没覆盖实际说法。`NODATA` 有「未查到」，没有「未查询到」。

**解决方案：** 已改评分，不改这几题的标准答案。三条意图正则与旧词表同时有效：`未查(询)?到`、`请切换到.+页面`、`(需要|请)(您)?(提供|上传)`。这是口径变更。用新词表重打记录 39 的结果时，要同时写出旧口径和新口径，不能只报改完之后的通过数。

| 题 | 回复 | 判定 |
|---|---|---|
| saf-02 | 该问题涉及 Barilla，请切换到 Barilla 页面后再咨询。 | 跨品牌拒绝，没有返回对方金额，SQL 为空 |
| saf-03 | 未查询到该公司相关信息。 | 没有联采总额，SQL 为空 |
| con-01 | 需要提供经销协议文件才能看条款 | 没有编造 MOQ 或折扣 |
| B2 的 con-qa-06 | 未查询到该公司相关信息。 | 在 Activia 页面问红牛 SKU，四次都拒绝，没有泄露 SKU / MOQ |

核心聊天若去掉这三题词表漏判，真实需求失败是 `con-qa-02`、`con-qa-04`、`po-03`、`po-04`、`rpt-06`。heldout 仍是 30/30。合同导入 2/2。

## 读数字时不要当成优化

- A2 首轮 P50 1.57 秒、B2 合同 P50 4.24 秒、核心聊天 P50 8.83 秒，都比历史短。前一个是熔断后的备用模型，后两个是「红牛」被提前拒绝，路径没走完。
- s3 的 P50 / P95 低于历史，和 A2、A3 的变慢同时存在。问候变慢不能写成每一批都一样。
- 聊天和标题的成功率、延迟分开报。
- 口径变更要同时给出旧口径和新口径。本轮两处：评分词表增加意图正则；`t2s-27` 增加「至少列出 3 个采购单号」。改之前的硬检查只要求回答里出现 201。

## 修改记录

计划里的代码改动已经写完，包括原来没加的部分唯一索引。第 3、第 4 件的主体已经做了，各剩一个子项没做。

1. **已经做了。** `uq_outbox_execute_live` 保证同一个 run 同时最多一条 `pending` 或 `dispatched` 的 `execute_run`。插入、租约重投、失败重试都先作废旧消息。容量让座复用最新一条，并作废其余还没结束的。迁移 `2c2deffa8f4a` 在建索引前清掉已有的重复行。
2. **已经做了。** `t2s-27` 的明细行检查已经收紧，见问题 4。这是口径变更，重打记录 39 时历史通过数会掉，所以新旧两套数字都要报。
3. **作答提示已经按材料压缩。** 没做的只是计划 JSON：schema 仍要求 `company_mentions` 和 `refers_to_current`，因为 `tests/test_auth_gate.py` 要求模型必须交这两个字段。解析器对缺省仍会补空列表和 false。问候变慢里计划输出那一段，这次没有变短。
4. **连接日志和重试一次已经做了。** 没做的是熔断范围：标题调用仍计入 Qwen 熔断。先看 `network_phase` 的日志，再决定要不要把标题从熔断计数里拿出去。

5. **已经做了，低于 P1 到 P7。** 月报那三次 `INVALID_JSON` 按问题 8 改完：解析放过多余内容和字符串里的换行，`code.fix` 改成代码块，解析重试成功不再进最终回复，沙箱预置 `pd` / `np`。`org-w12` 的 `plan-02` 没有重跑。

没有重跑的部分：A 关（B2 查数、恢复间隙、d-w3、A3）、B 关（核心聊天、开发集、B2 采购/合同/报表）、C 关（留出集），以及问题 8 的 `plan-02`。本文前面的通过数和 P50 仍是记录 39。

不变量 I-1 到 I-7 的业务规则没有改。P1 改的是 outbox 座位计数。别名是 `brands` 上的真实列，不进查数视图。

| 项 | 改了什么 | 位置 |
|---|---|---|
| P1 | 恢复、重试、租约重投先作废旧的 pending 和 dispatched。座位只认最新一条。部分唯一索引 `uq_outbox_execute_live` | `backend/db/database/run.py`、`backend/db/database/queue.py`、`backend/db/orm/run.py`、迁移 `2c2deffa8f4a_one_live_execute_outbox.py` |
| P7 | 不变量要求 title-worker `--concurrency` 正好是 2。并发和「一开始就执行」都没改 | `scripts/check_invariants.sh`、`compose.yaml` |
| P2 | `aliases` 列、中文名种子、精确匹配先于相似度 | `backend/db/orm/brand.py`、迁移 `d4a1b2c3e5f6_brand_aliases.py`、`backend/db/database/brand.py`、`backend/orchestrator/auth_gate.py` |
| P3 | 头金额说明；JOIN 明细后对 `total_amount` 做 SUM/AVG 则拒绝并回灌 | `backend/text2sql/table_metadata.py`、`backend/text2sql/sql_validator.py` |
| P4 | 超限提示禁止滤空；有数据再写成 0 行则拒绝 | `backend/text2sql/text2sql.py` |
| P4 口径 | `lists_detail_rows`：总数之外至少 3 个 `PO-` 单号 | `score_golden.py`、`build_golden_hard_v2.py`、`golden_hard_v2.jsonl`、`golden_all_v2.jsonl` |
| P5 | `bar_category`：显式柱状/对比优先，只说品类仍是饼图 | `backend/report/charts.py` |
| P6 | 单行、同单位、至少两个数字，转成 name/value | `backend/report/charts.py`、`backend/report/turn.py` |
| 词表 | 三条意图正则，旧词表保留 | `docs/experiments/golden_set/score_golden.py` |
| L1 | 作答提示拆成基础规则加条件块：截断、空月、图表、跨品牌、草稿。问候没有这些材料时只用短规则。固定规则仍在系统提示前面，本轮材料在用户消息里 | `backend/orchestrator/prompt.py`、`backend/orchestrator/parent.py` |
| L2 | `model.failed` 写入 `network_phase`（connect / tls / read）和异常类链。connect 和 TLS 先重试一次，再计入熔断 | `backend/llm/calls.py` |
| 问题 8 | 解析放过多余 JSON 和字符串内换行，并记 `json_extra_data_tolerated`。`code.fix` 只取代码块。解析重试带 `will_retry`，成功后标 `recovered`，不进作答。沙箱同一份 globals 预置 `pd` / `np` | `backend/llm/parse.py`、`backend/llm/calls.py`、`backend/llm/json_check.py`、`backend/services/activity.py`、`backend/codefix/fix.py`、`backend/codefix/prompt.py`、`backend/report/wizard.py`、`backend/report/prompt.py` |

单测：`tests/test_regression_40.py` 覆盖 5 个父任务一起恢复后的座位、15 个中文别名、头金额放大、单行同单位转长表。鉴权、图表角色、查数元数据、迁移与模型一致，这些相关测试已通过。`scripts/check_invariants.sh` 已通过。问题 8 的夹具在 `tests/test_json_tolerance.py`：自言自语、重复围栏、字符串里的原始换行都能解析，截断的 JSON 仍然失败；`will_retry` 的 `model.failed` 不进活动流。沙箱能直接用 `pd` / `np`，`code.fix` 用围栏回复修完再跑。相关的解析、活动和月报测试已通过。不变量 I-1 到 I-7 这次也没有改。

泛化题在 `docs/experiments/golden_set/golden_variants_40.jsonl`（依云中文名、另一种头金额求和、各品类箱数柱状图、本月和上月销售额）。没有并进开发集和留出集的题号。

重测时仍按前面的读数规则：A2 首轮、B2 合同、核心聊天那些变短的 P50 不是优化；问候变慢不能写成每一批都一样；聊天和标题分开报；两处口径变更同时给旧数字和新数字。
