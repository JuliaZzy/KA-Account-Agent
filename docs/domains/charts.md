# 查询图表与月报配图

用户说“画一张 10 月各品类销售额占比图”，先查各品类已确认的销售额，再用金额决定每个扇区的大小。模型选图型、标题和列名，代码按查询返回的行填入数值。**每份查询结果最多生成一张图**，一条回复可以包含多份查询的图。

## 图从哪里来

| 用户要什么 | 谁发起查询 | 图出现在哪里 |
| --- | --- | --- |
| 单独画图，例如“对比本月采购金额与销售额，用柱状图” | [编排器](../../backend/orchestrator/plan.py)给查数任务标记 `chart: true`。[查数工具](../../backend/services/session_tools.py)取得结果后调用 `chart_for_query` | 聊天右侧的“图表”标签页，汇集本会话各轮单独查询的图 |
| 整份月报，例如“写 10 月采购月报，带品类饼图” | [月报流程](../../backend/report/turn.py)给业绩和库存章节的各个问题分别配图。明确要求品类饼图时，会检查业绩章节是否已有品类查询，缺少就补齐 | “报告”标签页中对应章节，确认后也能在报表页查看 |

当计划里没有月报任务时，代码还会从用户原话识别画图请求，补上规划遗漏的标记。识别到“散点图”等字样只会触发绘图尝试，实际支持的图型由下表的规则决定。

## 哪些查询结果能画图

[查数层](text2sql.md)根据列名和数据给列标注角色，见 [`label_column_roles`](../../backend/text2sql/text2sql.py)。[绘图规则](../../backend/report/charts.py)先检查列角色，再让模型从已有列中选择。只读取第一组绑定，检查图型、标题、列名和每行数值后，由 `chart_from_rows` 生成 ECharts 配置。

| 要表达的关系 | 查询至少要返回什么 | 绘图限制 |
| --- | --- | --- |
| 品类占比 | 品类列和一列金额或数量 | 饼图只取一个值列。产品名、订单状态不能代替品类，已有的百分比列也不能充当金额 |
| 品类对比 | 品类列和金额或数量 | 纵向或横向柱状图。金额与箱数可以分别作为系列 |
| 按月变化 | 时间列和金额或数量 | 折线图或柱状图。顺序沿用查询结果，先核对期间和排序 |
| 产品对比 | 产品或品类维度和金额或数量 | 可画纵向柱状、横向柱状或折线图。未指定品类饼图时也允许饼图。用户明确要品类饼图时，不能用产品名代替品类 |
| 单行指标对比 | 同一行至少两列金额，或至少两列数量 | 用列名作横轴画柱状图。例如可比较采购金额与销售额，金额与箱数不能按这种方式并排比较 |

绘图会优先使用 `full_rows`。有成功查询的日志 ID 时，后端可在同一合作关系下[重新执行记录的 SQL](../../backend/db/database/text2sql.py)，取回超出预览的行。没有完整行或重读失败时，使用已有的 `rows`。核对点数时同时看 `truncated` 和查询本身的限制。重读时业务数据可能已经变化。

## 图怎样跟随回复保存

- **单独查询**　[合并子任务结果](../../backend/services/chat_run.py)时，同一条回复内重复的查询图编号会重新分配。[写入会话](../../backend/orchestrator/speak.py)时，只有独立图就放在 `charts`。同一轮也有月报时，`charts` 留给月报，独立图放在 `query_charts`。回答模型读取已出图的标题，桌面读取图表配置。
- **月报配图**　正文用 `[品类销售额](chart_001)` 引用图。审稿后会恢复所属章节和遗漏的引用。[正文组件](../../frontend/src/markdown-view.tsx)在首次引用处展示，未引用的图放在文末。[确认月报](../../backend/report/confirm.py)时保存随正文提交的图表，再次确认更新原报告。
- **显示上限**　[桌面解析器](../../frontend/src/format.ts)对每个传入的图表数组最多保留四张有标题和配置的图。月报确认接口同样最多保存四张。会话图表页可汇集多轮结果。
- **删除独立图**　[聊天页](../../frontend/src/pages/Chat.tsx)调用 [`POST /api/sessions/{sid}/charts/drop`](../../backend/router/session_router.py)，以 `history_index` 和 `chart_id` 定位。[会话存储](../../backend/db/database/session.py)只移除该条消息的独立图，月报内的图保留。

## 有数字却没有图，先查哪里

独立查询先看工具结果的 `chart.requested`、`chart.produced`、`chart.error` 和 `charts`。绘图失败时，成功查到的数字仍可用于回答。月报看[草稿结果](../../backend/orchestrator/report.py)中 `chart_status` 的问题、章节、`status`、`reason` 与 `note`。

| 现象或原因 | 下一步 |
| --- | --- |
| `no_data` 或查询没有返回行 | 先看查询是否成功，再核对合作关系、期间和已确认事实。查询失败也可能落在 `no_data`，不能据此判断业务值为零 |
| `no_column_roles` | 检查查数结果和传递过程中的 `column_roles`。缺少标注时跳过绘图模型 |
| `bad_dimension` 或 `no_chart` | 对照上表检查类别、时间、度量及空值，再看模型是否给出了带标题的有效绑定 |
| `degraded` | 月报某张图发生可降级异常时，其余图和分析可继续。预算耗尽与取消按[错误处理](../architecture/errors.md)执行 |
| 已生成但页面缺图或遮挡 | 先核对两组图的字段、编号和数量，再看 [ECharts 渲染](../../frontend/src/ui.tsx)与[饼图布局](../../frontend/src/chart-layout.ts) |

修改时核对[图型与列绑定](../../tests/test_report_agent.py)、[单图降级](../../tests/test_report_degrade.py)、[多图合并](../../tests/test_chat_run.py)、[删除隔离](../../tests/test_desk_api.py)及[前端布局](../../frontend/src/chart-layout.test.ts)。
