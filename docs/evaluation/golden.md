# 金标与回答评测

聊天金标从 HTTP 请求开始，检查计划、工具、数据库结果和最终回复。ANSWER 评测把上游材料固定下来，只看模型怎样表达。两者分别维护题集、采集结果和通过率。

## 先确认题集

| 用途 | 正式题集 | 修改入口 |
| --- | --- | --- |
| 聊天与协议 | [eval/chat/cases.jsonl](../../eval/chat/cases.jsonl) | [模板](../../eval/chat/templates/)和[构建逻辑](../../eval/chat/build.py)，取数依据为[固定夹具](../../eval/fixtures/) |
| 独立回答 | [eval/answer/cases.jsonl](../../eval/answer/cases.jsonl) | [材料与检查项构建逻辑](../../eval/answer/build.py) |

从仓库根运行以下离线校验。若有意修改了模板、数据或判分预期，先核对业务依据，去掉对应构建命令的 `--check` 重新生成并审阅差异，再重复校验。保留题号，分组和阶段用字段表达。聊天题集及输入的校验值见[构建清单](../../eval/chat/manifest.json)。需要复现历史版本时按提交和校验值取回。

```bash
./dev py -m eval.chat.build --check
./dev py -m eval.answer.build --check
./dev py -m eval.answer.score --selftest
```

## 聊天采集

先在隔离环境启动 `./dev api`，涉及网页检索的题目用 `./dev api web-search` 一并启动搜索服务。确认当前合作关系、用户、订单、销售事实和合同状态与题目匹配。夹具文件用于推导预期值，校验题集不会重置运行中的数据库。真实采集会写入会话、调用模型并产生费用。无负载基线保持并发 1，避免其他订单写入干扰前后行数检查。

| `--phase` | 执行内容 | 前提 |
| --- | --- | --- |
| `pre` | 采集 `any` 与 `pre_contract` 的聊天题 | 核对要求未导入协议的题目，避免已有合同污染对照 |
| `ingest` | 通过协议接口上传并读回，记录 OCR、抽取与费用 | 仅用于需要重测导入且尚无合同的合作关系。先按[采集脚本](../../eval/chat/run.py)的 `AGREEMENTS` 在 `fixtures/demo/` 准备两份本地 PDF。Git 中的 Markdown 用于题集构建。已有合同会跳过上传 |
| `ingest-check` | 只检查已入库协议 | 不会重新上传，不计作导入性能样本 |
| `post` | 采集 `post_contract` 的聊天题 | 对应协议已入库并符合题意 |

**合同导入身份**　[采集脚本](../../eval/chat/run.py)向[合同导入接口](../domains/contract.md)提交文件、标题和 `user_id`，并把所用账号记到本次上传结果里。题目指定的用户优先，未指定时联采可通过 `--liancai-users` 轮换，海纳使用自己的默认账号。`--phase ingest --inproc` 用同样的身份直接执行后端导入逻辑，跳过 HTTP 表单和路由鉴权。

以下示例先采集通用与导入前题目，再离线评分、汇总。默认 `--split core,dev`，每道聊天题重复 3 次，超时 180 秒。单题排查用 `--only` 加逗号分隔的题号，仍受分组和阶段约束。

```bash
./dev py -m eval.chat.run --phase pre
./dev py -m eval.chat.score --results eval/results/chat/pre.jsonl --phase pre --split core,dev
./dev py -m eval.chat.summarize --results eval/results/chat/pre.jsonl --out eval/results/chat/summary.json
```

采集和评分共用[阶段定义](../../eval/chat/__init__.py)。`score --phase pre` 包含通用题，`--phase post` 只评导入后题目。旧参数 `pre_contract` 和 `post_contract` 仍可使用。范围内缺少个别题目时显示 `no-result`，整批没有匹配结果时报错。常用的合同读回与导入后采集如下。

```bash
./dev py -m eval.chat.run --phase ingest-check
./dev py -m eval.chat.run --phase post
./dev py -m eval.chat.score --phase ingest-check --results eval/results/chat/ingest-check.jsonl
./dev py -m eval.chat.score --phase post --split core,dev --results eval/results/chat/post.jsonl
```

默认结果为 `eval/results/chat/<阶段>.jsonl`，聊天轨迹写入同名的 `<阶段>-raw/`。正式复跑时用 `--out` 指向独立批次，必要时另给 `--raw-dir`，避免覆盖证据。鉴权题显式加 `--split auth`，与能力题分列。留出集显式加 `--split heldout`，只用于验收，避免用它调试。已经看过的留出题再跑时标为回归。

### 判读结果

- [硬检查](../../eval/chat/score.py)按每次运行统计。全部通过才是 `pass`。证据缺失的 `n/a` 与失败、无结果分别列出。先看采集错误和缺失字段，再分析模型或业务问题。按题多数通过需要另写判定规则和重复次数。
- [汇总](../../eval/chat/summarize.py)的 `--results` 可接多个文件。按题和类别汇总耗时、调用与费用。完成采集不代表业务答对。聊天金标汇总按成功样本数决定是否报告分位数，至少 20 条报 P95，至少 300 条报 P99。`contract_import` 单列实际上传。缺少账本、使用旧账本或用量不明时，已知费用只能当下限。
- 报表题会保留正文、证据和图表。聊天采集默认对硬检查通过的月报执行叙述评审。离线重打硬检查不会自动补调模型。详见[月报评分](report-judge.md)。

## 单独检查 ANSWER

先用固定正例跑通采集与评分，改为 `--canned bad` 可检查反例。对照题使用固定错误答案验证评分器，单独统计捕获情况，不计入模型通过率。

```bash
./dev py -m eval.answer.run --canned good --out eval/results/answer/sample.jsonl
./dev py -m eval.answer.score --results eval/results/answer/sample.jsonl
```

要评估真实作答模型，使用[适配器](../../eval/answer/adapter.py)提交已准备的材料。该路径跳过规划、查库、工具执行和输出后的文案修正。默认输出为 `eval/results/answer/answers.jsonl`。

```bash
./dev py -m eval.answer.run --adapter eval.answer.adapter:answer
./dev py -m eval.answer.score
```

先核对实际送入的 `materials`，再查数值、SKU、订单号和邮箱是否有依据，是否误称画图、发信或写入成功，是否说明失败和未执行项。适配器异常保留错误，按空回复检查。措辞规则可能漏判，语义复核与自动分数分开记录。
