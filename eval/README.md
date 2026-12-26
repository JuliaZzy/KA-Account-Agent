# 评测工具

从仓库根目录执行命令。改题或评分规则看下表，选择评测范围和判读指标看[评测指南](../docs/evaluation/README.md)，查历次结论看[实验索引](../docs/experiments/README.md)。

| 目录 | 在这里维护 | 生成结果 |
| --- | --- | --- |
| [fixtures/](fixtures/) | 当前演示数据的 CSV 快照，配合[协议原文](../fixtures/demo/)计算聊天题预期 | 只读输入，不会重置业务库 |
| [chat/](chat/) | [模板](chat/templates/)、[计算口径](chat/build.py)、[采集](chat/run.py)、[评分](chat/score.py)与[汇总](chat/summarize.py) | [聊天题库](chat/cases.jsonl)和[来源清单](chat/manifest.json) |
| [answer/](answer/) | [固定上游材料和正反例](answer/build.py)、[模型适配](answer/adapter.py)与[评分](answer/score.py) | [独立回答题库](answer/cases.jsonl) |
| [report/](report/) | 聊天报表题共用的[证据与硬检查](report/evaluate.py)、[模型复核](report/judge.py)和[评分标准](report/rubric.py) | 复用聊天题号，不单建题库 |
| `results/` | 本地运行产生的回答、轨迹、日志与汇总，默认不入 Git | 重要批次另存并在实验记录中附位置和校验值 |

## 如何定位文件

[路径定义](paths.py)从评测包定位题库、CSV、协议和默认结果目录。新检出的仓库无需手建 `results/`，离线校验也不需要[历史归档](../docs/experiments/README.md#怎样查旧记录的原始文件)或本地 PDF。通过 `./dev py -m eval.…` 运行模块时，显式传入的相对路径从仓库根解析。

| 用途 | 默认位置 | 需要改路径时 |
| --- | --- | --- |
| 聊天采集与汇总 | `eval/results/chat/<阶段>.jsonl`、`<阶段>-raw/`、`summary.json` | 采集用 `--out` 指定结果文件，轨迹目录跟随文件名，另有 `--raw-dir` 可覆盖。汇总单独指定 `--out` |
| 独立回答 | `eval/results/answer/answers.jsonl` | 采集的 `--out` 和评分的 `--results` 指向同一个文件 |
| 月报数字与叙述评审 | `eval/results/report/numbers.jsonl` 和 `judged.jsonl` | 按[月报评分](../docs/evaluation/report-judge.md)传入同批聊天结果与轨迹，分别用 `--out` 指定新文件 |
| 压测 | `eval/results/load-test-result.json` | [压测和指标脚本](../docs/evaluation/performance.md)使用 `--output` |
| 离线回归 | [CI](../.github/workflows/test.yml) 使用 `eval/results/regression/` | 本地按[回归手册](../docs/evaluation/regression.md)指定 `--junitxml` 和 `--output` |

留存一轮正式实验时，为这一轮指定独立子目录，例如 `eval/results/2026-12-26-chat/pre.jsonl`。同名输出会被新一轮替换。评分、汇总和重评脚本会拒绝将输出写到本次读取的题库或结果文件上。

## 改题与离线验证

1. 聊天题在模板里写稳定题号、输入、阶段、分组和检查项。[核心题](chat/templates/core.jsonl)用于日常回归，[难题](chat/templates/hard.jsonl)用 `split` 区分开发和留出，[鉴权题](chat/templates/auth.jsonl)独立验收。数字随快照变化时在构建脚本中计算，`gold_sql` 仅记录取数口径。独立回答题直接修改对应构建脚本。
2. 对改过的一套执行 `./dev py -m eval.chat.build` 或 `./dev py -m eval.answer.build`。审查题目和评分预期差异，连同题源和构建清单一起提交。不要手改生成的 `cases.jsonl`。快照变更时更新构建脚本中的来源标识，并核对原有题目的业务前提。
3. 以下命令可在不调用真实模型的情况下验证题源和评分器。

```bash
./dev py -m eval.chat.build --check
./dev py -m eval.answer.build --check
./dev py -m eval.answer.score --selftest
./dev test tests/test_eval_paths.py tests/test_eval_outputs.py tests/test_eval_chat.py tests/test_eval_answer.py tests/test_experiment_b.py tests/test_report_judge.py tests/test_load_test_chat.py tests/test_performance_metrics.py
```

## 运行与输出

| 目的 | 命令 | 默认输出 |
| --- | --- | --- |
| 离线检查独立回答 | `./dev py -m eval.answer.run --canned good --out eval/results/answer/sample.jsonl`，然后 `./dev py -m eval.answer.score --results eval/results/answer/sample.jsonl` | `eval/results/answer/sample.jsonl` |
| 采集真实聊天 | `./dev py -m eval.chat.run --phase pre` | `eval/results/chat/pre.jsonl` 与 `eval/results/chat/pre-raw/` |
| 离线评分 | `./dev py -m eval.chat.score --phase pre --split core,dev --results eval/results/chat/pre.jsonl` | 终端 |
| 汇总耗时和费用 | `./dev py -m eval.chat.summarize --results eval/results/chat/pre.jsonl` | `eval/results/chat/summary.json` |
| 用当前价格重算 | `./dev py -m eval.chat.recost eval/results/chat/pre.jsonl` | 终端，缺少调用明细的样本另列 |

真实聊天会写入会话并调用模型。先按[金标手册](../docs/evaluation/golden.md)核对数据与协议状态、启动服务，再选择采集阶段。月报复核可能额外调用模型。正式记录使用题库校验值和提交标识区分版本，旧数据按原批次复现，不与当前分数混算。
