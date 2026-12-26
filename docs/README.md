# 项目文档

第一次接触项目，先看[系统总览](architecture/overview.md)，再沿着[一次聊天](architecture/chat-flow.md)走一遍。安装和启动见[仓库首页](../README.md#快速开始)。修改后端前先读[不变量](INVARIANTS.md)。

## 按任务找文档

### 系统运行

| 我要了解或修改 | 先读 | 这里维护的内容 |
| --- | --- | --- |
| 系统分层和数据边界 | [系统总览](architecture/overview.md) | 模块职责、数据流和一致性 |
| 一条消息怎么得到回复 | [聊天流程](architecture/chat-flow.md) | 用户请求到页面更新的时间线 |
| 投递、租约、账本和取消 | [Run 运行时](architecture/runtime.md) | 状态转换、事务和运行限制 |
| 计划、鉴权和子任务 | [编排器](architecture/orchestrator.md) | 任务依赖、波次和答案材料 |
| 失败后会发生什么 | [错误处理](architecture/errors.md) | 分类、重试预算、降级、熔断和死信 |
| 聊天页面怎么展示进度 | [SSE 协议](architecture/sse.md) | 公开事件、重连、正文和时间线 |
| 模型能看到哪些历史 | [记忆](architecture/memory.md) | 会话记录、滚动摘要和长期备忘 |

图示可按用途查看 [Agent 调用路径](architecture/diagrams/agent-call-paths.html)、[队列与控制流](architecture/diagrams/run-lifecycle.html) 和[可编辑的五页流程图](architecture/diagrams/agent-flow.drawio)。调用路径另有 [PNG 预览](architecture/diagrams/agent-call-paths.png)。

### 业务流程

| 我想弄清楚 | 先读 | 这里维护的内容 |
| --- | --- | --- |
| 采购草稿为什么不能提交，重复确认会怎样 | [采购单（PO）](domains/po.md) | 商品匹配、起订量、条款来源、计价、确认与订单后续动作 |
| 合同何时入库，换约后哪些规则仍生效 | [合同](domains/contract.md) | 上传入口、章节与引文、归档、有效期和采购规则 |
| 同一个月的采购额和销售额为什么不同 | [业务查数（Text2SQL）](domains/text2sql.md) | 数据来源、合作关系隔离、只读校验、重试和结果截断 |
| 查到了数字却没出图，或图出现在另一个面板 | [图表](domains/charts.md) | 图型与列的匹配、查询图和报告配图的保存、显示与删除 |
| 表格导入与月报生成各保存什么 | [销售事实与月报](domains/report.md) | 事实导入、月报取数、写作、审稿和确认 |

### 评测与实验

| 我要了解或修改 | 先读 | 这里维护的内容 |
| --- | --- | --- |
| 如何验证改动 | [评测指南](evaluation/README.md) | [回归](evaluation/regression.md)、[金标](evaluation/golden.md)、[月报评审](evaluation/report-judge.md)、[压测](evaluation/performance.md) |
| 怎么运行题库 | [评测工具](../eval/README.md) | 构建、执行、评分和输出位置 |
| 之前测到了什么 | [实验索引](experiments/README.md) | 各场景的有效结果、复盘和原始证据 |

## 新内容写到哪里

一项规则只在一篇文档展开，其他地方用相对链接引用。先判断这次改动回答哪个问题，再决定更新哪一篇。

| 位置 | 内容与更新时机 | 建议写作顺序 |
| --- | --- | --- |
| `architecture/` | 跨业务的运行机制随实现更新 | 职责 → 主流程 → 事务与异常边界 → 代码和测试入口 |
| `domains/` | 某个业务独有的处理规则随业务更新 | 输入 → 规则和数据来源 → 产物 → 确认与失败条件 |
| `evaluation/` | 题集、指标或评分方法改变时更新 | 目标 → 输入与条件 → 方法 → 通过标准 → 局限 |
| `experiments/records/` | 完成独立实验后新增记录，在[索引](experiments/README.md)中登记 | 目的 → 提交与数据版本 → 条件 → 对照结果 → 结论与证据 |
| [不变量](INVARIANTS.md) | 增加或更改必须始终成立的约束时更新 | 规则 → 原因 → 检查方法 → 回归测试 |

例如，调整月报数字审核时，生成阶段如何拦截写进[月报](domains/report.md)，离线如何判分写进[月报评审](evaluation/report-judge.md)，实际测出的误判率写进实验记录。只改变其中一项就只更新对应文档。

## 提交前检查

- **命名**　常规文档使用稳定的英文小写主题名，单词用短横线连接。直接更新原文，版本交给 Git。新实验用 `YYYY-MM-DD-topic.md`，同一实验的多轮对照写在一起。旧记录保留编号，保证引用可追溯。
- **时效**　现状文档描述可从代码或测试核实的行为。方案落地后把结论并入正文，移除过期计划。实验重评保留当时读数，写明新口径和依据，区分重评与重跑。
- **证据**　题目源、固定输入和评分器在 [eval/](../eval/README.md)。原始轨迹与日志默认写入本机 `eval/results/`。正式结果在记录中注明可取回的位置、校验值和提交，分享前检查脱敏。个人材料与编辑器备份不进入项目文档。
- **联动**　新增主题更新本页，移动文件同步修正引用。图示随对应机制一起核对。修改不变量时核对[检查脚本](../scripts/check_invariants.sh)及[白名单](invariants_allowlist.txt)。
