# 记录 44 同批重评与评测工具迁移验证

2026-12-26 08:55–08:56 UTC 在整理后的工作区重评[记录 44](44-golden-chat-20261223.md)的 198 份回答。原始成绩 **187/198**，按[记录 45](45-suite-offline-dw3-a3-20261224.md)修订的规则为 **188/198**。回答没有变化，不能由此推断模型表现提高。

## 只比较评分器

迁移前的工作区已经包含降幅规则修订。对比该工作区中的旧脚本和迁移后的[评分器](../../../eval/chat/score.py)，分别输入同一份 pre 和 post 结果，要求两次评分输出逐字节相同。两份输出都一致。[汇总脚本](../../../eval/chat/summarize.py)生成的耗时和费用汇总也与当时的 `summary.json` 逐字节相同。

| 范围 | 迁移前工作区 | 迁移后 | 未通过的题号 |
| --- | --- | --- | --- |
| pre | 159/168 | 159/168 | `rpt-01`、`rpt-05`、`rpt-09`、`plan-03`、`auth-02` |
| post | 29/30 | 29/30 | `po-02` |

与最初记录相比，只有 `t2s-12` 第 2 次的硬检查结论改变。回答用“降幅”表达方向，数值写作 45.24%，修订后与 -45.24% 等价。查数从 92/93 变为 93/93。分母仍为 66 道聊天题各 3 次，不含两次合同导入。没有再次调用模型、重做月报评审或测试 OCR。

## 如何复核

原始输入来自[迁移前的归档](../README.md#怎样查旧记录的原始文件)。如果本机没有这一批，且本地 Git 历史包含提交 `451e84a407a7c59d35875fe3b28c23baf7d6464f`，可在仓库根目录按需取回下面三个文件。已有文件直接跳过。

```bash
batch=round-20261223-chat
archive=eval/results/archive/exports/$batch
mkdir -p "$archive"
for file in pre.jsonl post.jsonl summary.json; do
  if [ ! -e "$archive/$file" ]; then
    git show "451e84a407a7c59d35875fe3b28c23baf7d6464f:docs/experiments/exports/$batch/$file" > "$archive/$file"
  fi
done
```

在包含本次迁移的工作区运行以下命令。按阶段累加 `per category` 的运行数与通过数。只在另一阶段执行的题目会显示 `no-result`，不单独计入分母。

```bash
archive=eval/results/archive/exports/round-20261223-chat
./dev py -m eval.chat.build --check
./dev py -m eval.chat.score --results "$archive/pre.jsonl"
./dev py -m eval.chat.score --results "$archive/post.jsonl"
./dev py -m eval.chat.summarize --results "$archive/pre.jsonl" "$archive/post.jsonl" --out eval/results/check/summary.json
cmp "$archive/summary.json" eval/results/check/summary.json
```

| 文件 | 本次复核使用的 SHA-256 |
| --- | --- |
| `pre.jsonl` | `5a93ba9b74c4d3a7419fe5f1da877a7b0e436f98b7fe1f2dc7593c735b241c4c` |
| `post.jsonl` | `99ad176adfb957cb3521d1644e308cc116275e35c46e2c478d190862b8c45837` |
| `summary.json` | `d0a93acda3c8bedabd9853c543ba805376bdd38c450714cda289732957ff0190` |
| `eval/chat/cases.jsonl` | `0aa2819d432c9305a60a7a996eb3e390163558bce10827e736d2a0c0881a3074` |
| `eval/chat/score.py` | `98607d39940987deaf5a5a21b3066f72f1c9ce47ec3cf18311301510344ce491` |

## 迁移后的离线回归

基于上述提交加本次未提交的工作区变更，按[离线回归手册](../../evaluation/regression.md)执行。后端 984/984，跳过 0，前端 66/66。Ruff、不变量检查和前端构建通过。后端依赖 ranx 报一次 Numba 类型转换警告，Vite 提示部分产物大于 500 kB。JUnit 与统计在本机 `eval/results/regression/`。

对记录 45 的三个问题分别复核。评测测试按包导入，截图脚本通过 Ruff 检查。[恢复测试](../../../tests/test_run_api.py)覆盖首次消息已派发和仍待派发两种情况，分别核对事件顺序、旧消息被替换的原因和新消息 ID。未修改运行时投递逻辑。

## 评测路径和阶段复测

2026-12-26 09:22–09:25 UTC，在同一基准提交的工作区统一[路径定义](../../../eval/paths.py)与采集、评分的[阶段映射](../../../eval/chat/__init__.py)后复测。题库和上表输入不变，评分脚本 SHA-256 为 `59d2d6a84e2515d921fb042dbf92de0e6d44ca4abcad7c6df451a2909ff24fd1`。

- 不指定阶段时，两个文件的评分输出与初次迁移后逐字节相同，汇总与归档相同。显式使用 `--phase pre` 得到 159/168，`--phase post` 得到 29/30，均无缺证据项。
- 按[离线回归手册](../../evaluation/regression.md)执行，后端 1015/1015，跳过 0，前端 68/68，Ruff 通过。ranx 仍有一次 Numba 类型转换警告。为保留初次结果，这次 JUnit 和汇总写入本机 `eval/results/regression/migration/`，`summary.json` 的 SHA-256 为 `b91c4c9897f3ef79072cce1c01b017fed469129b79324f5c5e468070a6475003`。
- [目录测试](../../../tests/test_eval_paths.py)在独立目录里校验题库，未复制历史结果或 PDF。[合同上传测试](../../../tests/test_experiment_b.py)通过 FastAPI 路由核对表单身份，替换了模型和实际导入过程。没有重新采集回答、调用 OCR 或发起在线评审。
