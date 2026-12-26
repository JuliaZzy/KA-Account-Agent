# 月报评分

评测使用已采集的正文、图表、查询结果和数字编号表，检查报告是否符合题目要求、数字是否可复算、结论是否有证据。生产环节怎样审稿、改写和保存，见[月报生成](../domains/report.md)。

| 评估项 | 依据 | 是否计入聊天金标通过数 |
| --- | --- | --- |
| 图表、交接列、空月份 | [题目](../../eval/chat/cases.jsonl)中指定的硬检查及[聊天评分器](../../eval/chat/score.py) | 计入对应题目 |
| 章节、期间、正文数字 | [正文评分器](../../eval/report/evaluate.py)读取原始问题、报告正文和证据 | 配置了对应硬检查的题目计入 |
| 忠实度、质量 | [评审规则](../../eval/report/rubric.py)与[计分逻辑](../../eval/report/judge.py) | 单独报告。当前 `JUDGE_ENFORCE = False`，评审汇总中的 `pass` 为 `None` |

## 从保存的结果复核

以下示例使用[聊天采集](golden.md)的 `pre` 阶段文件。先用离线评分确认缺失字段和失败项。随后两条命令分别做数字重评、叙述评审，都可能产生真实模型调用费用。若采集时已经有完整的叙述评审结果，可省略最后一条。

```bash
./dev py -m eval.chat.score --results eval/results/chat/pre.jsonl
./dev py -m eval.report.rescore_numbers \
  --results eval/results/chat/pre.jsonl --raw-dir eval/results/chat/pre-raw \
  --out eval/results/report/numbers.jsonl
./dev py -m eval.report.judge_reports \
  --results eval/results/chat/pre.jsonl --out eval/results/report/judged.jsonl
```

[数字重评](../../eval/report/rescore_numbers.py)只选题库中带 `report_numbers` 检查的题目，按 `id`、`repeat` 关联同批轨迹，结果写入独立文件。复核历史题库时用 `--cases` 指定当时的题目文件。只测图表的题目不会计入正文数字通过率。

缺正文时记录 `missing_report_body`，找不到数字编号表时记录 `missing_number_table`。两者的 `status` 都是 `n/a`，`pass` 为 `null`，单列数量并从通过率分母中排除。排查时对照 `report_body`、`report_evidence`、`table_lines` 和原始轨迹。仅凭待核列表为空不能认定月报通过。

[叙述评审](../../eval/report/judge_reports.py)针对输入文件的硬检查结果执行，不读取上一步的独立重评文件。报告结论时保留原始评分与同批重评，区分按次和按题统计。勿把重新评分计成一次新的生成实验。

## 正文硬检查

- `report_chapters` 要求关键指标、摘要、业绩表现、库存情况、下一周期计划五个标题齐全。问题与风险按标记选写。
- `report_period` 检查正文是否出现用户点名的年月。题目未提供可解析年月时记 `n/a`。
- `report_numbers` 读取写作时的证据。缺正文或证据时对应检查记 `n/a`。扫描范围为千分位、至少两位小数或五位及以上整数，跳过链接目标、年份、后接“亿”的数等。没有覆盖每个数量和百分数。

### 一个数字如何判定

1. **用证据直接核对。** [核对逻辑](../../backend/report/check.py)按显示精度和单位比对已知数值。例如证据中的 `0.5174` 可以写成 `51.74%`，下降用语可以配负数的绝对值。紧随数字的引用若能找到对应的 `E` 编号，优先按指定编号核对。百分数或精度足够的值还可以尝试一至两步有单位约束的四则运算。原样匹配不了的 `8.43` 天会进入待核清单。
2. **补充可复算的依据。** 普通离线评分只读取已有 `number_claims`。单独调用数字重评时，才把待核数字交给 Qwen。每条返回原文 `written`、结论 `verdict`、算式 `expr`、矛盾原话 `quote` 和含义标记 `meaning_ok`。遇到格式不合格或漏项时，从严格 JSON Schema 改用 JSON 对象再试一次。
3. **由代码复算。** `verify_number_claim` 解析语法树，只允许四则运算、最多四次证据编号引用和常数 1、100、1000、10000。单次引用的容差是半个显示单位，多次引用为一个显示单位。复算成立记 `supported`。算式非法、数值不符或缺失记 `unsupported`。声称矛盾时，原话必须能在正文中找到才记 `contradicted`，否则记 `unsupported`。后两项都失败。含义不符目前单独告警。

## 忠实度与质量

聊天采集默认跳过硬检查失败的样本。只有诊断需要时才给 `eval.chat.run` 加 `--judge-anyway`。先核对评审输入是否包含完整正文、风险标记、证据和图表。

- **忠实度**　逐条核对数字、涨跌方向、原因和其他断言，再检查缺失披露、风险遗漏、无依据归因及正负方向。成立的断言占比和适用清单通过率各占一半。出现矛盾或无依据数字时再评一次，两次都发现严重问题才确认，并停止该样本的质量评分。
- **质量**　覆盖度、洞察、可执行性、可读性各 0–2 分，总分 8 分。洞察和建议若无法追溯到证据，该项最多 1 分。
- **汇总**　忠实度总均分低于 0.85、单题均分低于 0.70，或提供基线时单题下降超过 0.10，记入问题。单题质量总分均值低于 6，或单项均值相对基线下降超过 0.30，只告警。解析失败和未评分样本单列，不能当成通过。

## 修改评分时

运行 `./dev test tests/test_report_judge.py`。保留[固定样例](../../tests/test_report_judge.py)对单均金额 `5,023.21`、占比相加 `48.26%` 与 `92.36%` 的复算，以及错误引用 `0.00075%` 和矛盾表述 `8.43` 天的检查。判定依据取决于样例证据，不能按特定数字直接拦截。

用 `mutate_report` 检查金额放大、方向翻转、凭空添加原因、删除缺失说明或风险等反例。调整评审提示或门槛时保留人工核对过的基线，并记录误判、漏判与同批重评的差异。
