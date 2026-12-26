# 实验索引

这里只回答“测过什么，结果能说明什么”。执行命令和判分规则见[评估手册](../evaluation/README.md)。同一项实验有多个读数时，先查下面的表，再看原记录里的条件、失败样本和未测项。

## 各项最近一次有效记录

下表按测试范围选取有记录的批次。每行只代表当时的代码、数据和评分器。**收到回复、业务硬检查通过、后台任务成功**分别统计。改了代码但还没复测时，保留原结论和日期。记录 44–46 的正式测量都在 2026-12-24 UTC，目录名沿用开批标识。

| 测试范围 | 记录与读数 | 适用范围和证据目录 |
| --- | --- | --- |
| 聊天金标 | [44](records/44-golden-chat-20261223.md) · 原硬检查 187/198，[同批重评](records/2026-12-26-chat-score-replay.md) 188/198 | `round-20261223-chat/`。66 题各 3 次，含鉴权和已用过的留出集，不含合同导入。[45](records/45-suite-offline-dw3-a3-20261224.md) 更新了 `t2s-12` 的降幅判法，未重新生成回答 |
| 合同读回 | [45](records/45-suite-offline-dw3-a3-20261224.md) · 2/2 | `round-20261224-suite/ingest-check.jsonl`。检查已入库协议，未重测上传、OCR 和抽取 |
| 问候长跑 A3 | [45](records/45-suite-offline-dw3-a3-20261224.md) · 聊天 2000/2000，P95 9.52 秒，降级 0 次 | `round-20261224-suite/a3.json`。另有 285 个标题任务超预算失败，费用快照不完整 |
| 混合负载 | [45](records/45-suite-offline-dw3-a3-20261224.md) 与 [46](records/46-dw5-dw10-org-w12-20261224.md) · 硬检查 d-w3 48/50、d-w5 49/50、d-w10 45/50、org-w12 50/50 | `round-20261224-suite/`。各批均收到 50 份回复。d-w3 原为 47/50，同批重评后为 48/50。org-w12 同时改变用户分布与客户端并发 |
| 领域并发 B2 | [41](records/41-second-regression-20261203.md) · 查数 24/24、报表 17/21、采购 24/26、合同 23/24 | `round-20261203/`。后续混跑与聊天金标未复测这四组并发 5 的负载 |
| 月报数字重评 | [43](records/43-prompt-decline-and-contract-route.md) · 按次 25/27，按题多数通过 9/9 | `report-judge/b2-report-rescored.jsonl`。复用已生成的月报，只重评数字。另见[待核数字数量](records/report-number-review-load.md) |
| 离线检查 | [12 月 26 日脚本复测](records/2026-12-26-chat-score-replay.md#评测路径和阶段复测) · 后端 1015/1015，前端 68/68 | 覆盖新工作区、结果写入、导入身份和阶段筛选。[初次迁移验证](records/2026-12-26-chat-score-replay.md#迁移后的离线回归)保留原读数。后续改动按[回归手册](../evaluation/regression.md)验证 |

不纳入上表的批次包括 [39](records/39-full-regression-20261202.md) 的同名品牌干扰、[41](records/41-second-regression-20261203.md) 的冷启动及残留任务、[44](records/44-golden-chat-20261223.md) 的热重载中断。原始失败材料保留作排障证据。

## 写一份新记录

在 `records/YYYY-MM-DD-topic.md` 写一次实验。主题用小写英文和连字符，例如 `2026-12-24-worker-concurrency.md`。同一实验的多轮对照追加到同一张表。另一个问题或独立的新实验才新建文件。旧编号继续用于引用。

1. **问题与对照**　写明要验证的假设、对照记录、唯一改动和通过条件。没有可比对照时，只描述本次水平。
2. **复现条件**　写明起止时间与时区、提交和未提交变更、数据与评分器版本、命令、模型和预算。压测还要给出机器与容器配置、预热、租户分布、并发、超时、同期负载和任务收尾状态。
3. **结果与例外**　按轮列样本分母、硬检查、客户端超时、服务端终态、延迟、吞吐、费用和缺失项。区分首次测量、同批重评、重新运行和作废批次。单列失败案例和未验证的改动。
4. **证据与结论**　写明原始文件位置、可取回的归档标识和校验值，说明结论能用在哪里。将新记录加入主题索引，只更新上表中本轮确实测过的行。

新结果写入 `eval/results/`，每次正式实验使用独立目录。发布结论前把证据保存到可取回的位置，记录中只放必要的脱敏摘要。日志、轨迹、导出数据和可执行脚本都留在文档目录外。

## 怎样查旧记录的原始文件

01–46 保留当时的命令、结果和评分口径。迁移后，旧文的“原始文件”链接指向这里。上表证据目录、附件清单中的文件名和原路径 `docs/experiments/exports/<路径>` 都从仓库根下的 `eval/results/archive/exports/` 查找。

本机归档还保留了旧题库和快照。`docs/experiments/` 下的 `raw_data`、`raw_data_v2`、`golden_set`、`golden_set_text2sql` 以及原 `eval/datasets` 都在 `eval/results/archive/` 下按原目录名查找。维护当前题库只改[评测工具](../../eval/README.md)中列出的题源。

本地归档不随 Git 检出。有完整历史时，可从迁移前的提交按旧路径查看当时已提交的文件。下面的命令读取记录 44 的汇总，无法取回个人工作区中未提交的修改。

```bash
git show 451e84a407a7c59d35875fe3b28c23baf7d6464f:docs/experiments/exports/round-20261223-chat/summary.json
```

## 按主题查历史

### 问候、冷启动和排队

- 单用户与多用户　[01 单用户冒烟](records/01-s1-smoke-concurrency-5.md) · [02 修复后复测](records/02-s1-r2-smoke-concurrency-5.md) · [03 同组织多用户](records/03-s2-multiuser-20.md)
- 多组织　[04 发现长尾](records/04-s3-multiorg-50.md) · [05 抓取异常](records/05-s3-r2-multiorg-50.md) · [06 异步流修复](records/06-s3-r3-multiorg-50.md)
- 样本与预热　[07 A1 出站抖动](records/07-a1-greeting-50.md) · [08 A1 复测](records/08-a1-r2-greeting-50.md) · [09 A2 扩量](records/09-a2-greeting-500.md) · [10 S4 冷启动](records/10-s4-cold-start-30.md)
- A3 长跑　[11 连接预算与积压](records/11-a3-greeting-2000.md) · [12 补投误判](records/12-a3-r2-greeting-2000.md) · [13 队列深度与标题任务](records/13-a3-r3-greeting-2000.md)
- 历史附录　[首次 40 请求超时调查](records/chat-timeout-pilot.md)

### 金标、查数与回答质量

- 选型　[14 领域基线](records/14-b-domain-baseline-golden.md) · [15 查数重试](records/15-b2-text2sql-react-golden.md) · [16 固定流程与 ReAct](records/16-c-text2sql-workflow-vs-react.md)
- 困难题　[17 开发集与种子校正](records/17-c2-hard-set-dev.md) · [18 对照复测](records/18-c3-hard-set-final.md) · [19 留出集](records/19-c4-heldout.md)
- 全量回归　[20 首轮](records/20-c5-full-golden-react.md) · [21 失败项修复](records/21-c6-fixes-smoke.md) · [22 修复后全量](records/22-c7-full-golden-after-fixes.md) · [23 开发与留出集复测](records/23-c8-final-regression.md)
- 评分复核　[记录 44 同批重评及迁移验证](records/2026-12-26-chat-score-replay.md)

### 月报、费用与并发

- 负载　[24 B2 分领域](records/24-b2-domain-concurrency-5.md) · [25 月报预算不足](records/25-b2-c1-and-report-budget.md) · [26 Worker 对照](records/26-d-worker-concurrency.md) · [27 正文调用补账](records/27-c-pre-missing-writes.md)
- 调度　[28 洞察与联网检索](records/28-c34-insights-search-smoke.md) · [29 组织并发限制](records/29-c-gate-org-mix.md) · [30 混跑](records/30-c58-smoke-and-mix.md) · [31 多用户并发](records/31-c-org-w12-multiuser.md)
- 输出　[32 空月图表](records/32-honesty-chart-smoke.md) · [33 Qwen 审稿](records/33-qwen-review-smoke.md) · [34 空月开场](records/34-empty-month-opening.md) · [35 整体对照](records/35-after-all-before-after.md)
- 历史附件　[月报方案和取舍复盘（HTML）](records/monthly-report-c-review.html) · [27 份月报数字复核负荷](records/report-number-review-load.md)

### 故障、恢复和综合复测

- 故障注入　[36 测试覆盖](records/36-e-inventory.md) · [37 实验室故障](records/37-e-lab-faults.md) · [38 DeepSeek 超时](records/38-e-deepseek-timeout.md)
- 定位与修复　[39 完整复跑](records/39-full-regression-20261202.md) · [40 问题和修改](records/40-regression-39-problems.md) · [41 第二轮回归](records/41-second-regression-20261203.md) · [42 月报排队复测](records/42-monthly-queue-after-scheduling.md)
- 分项验证　[43 拒绝操作与协议路由](records/43-prompt-decline-and-contract-route.md) · [44 聊天金标](records/44-golden-chat-20261223.md) · [45 离线、合同读回、d-w3 和 A3](records/45-suite-offline-dw3-a3-20261224.md) · [46 并发与多用户](records/46-dw5-dw10-org-w12-20261224.md)
