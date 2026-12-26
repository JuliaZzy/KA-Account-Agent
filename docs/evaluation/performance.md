# 压测与指标

用同一批合成消息衡量入队、等待、模型与工具耗时、回复延迟、吞吐、失败和费用。先读[离线回归](regression.md)。要同时判断回复是否正确，配合[金标评测](golden.md)。正式结果写入[实验记录](../experiments/README.md)。

## 先跑小批次

压测会创建会话、写入 Run 并调用真实模型，可能产生费用。使用隔离的演示环境。检查 API、聊天与子任务 worker、标题 worker、sweeper 和依赖状态。若场景需要网页检索，另确认 `web-search` 可用。按实际模型限额、工作进程数和组织并发限制选择初始压力。

从仓库根在一个终端启动服务，保持运行。

```bash
./dev api
```

在另一个终端核对演示合作关系和用户。空的演示库可用 `./dev py scripts/seed_demo.py` 准备样本。**重新运行会替换演示订单和销售报表**。只需补齐账号时用 `./dev py scripts/seed_demo.py --accounts`。已有数据时按库中实际 ID 调整下面的命令。

```bash
./dev py scripts/load_test_chat.py \
  --base-url http://api:8000 \
  --partnership-id ps-liancai-01 --user-id user-liancai-chen \
  --requests 10 --concurrency 5 \
  --output eval/results/smoke/chat.json
./dev py scripts/evaluation_metrics.py \
  --load-json eval/results/smoke/chat.json \
  --output eval/results/smoke/summary.json
```

[压测脚本](../../scripts/load_test_chat.py)未指定 `--output` 时写入 `eval/results/load-test-result.json`。汇总时将本轮的文件路径传给 `--load-json`，使用另一个文件保存统计。上例将两份文件放在独立的 `smoke/` 目录。

脚本先为每条消息创建独立会话，再从提交消息开始计时，轮询到会话里出现助手回复。单次延迟不含预建会话，也没有测 SSE 首字时间。正常批次要求能读到路由数据且降级次数为零，退出码只反映这道检查或命令异常。仍要检查完成率、服务端状态和回答质量。

默认使用问候消息。替换为业务场景时用 `--message-template '查询最近三个月订单总额，第 {i} 次'`，或用 `--messages-file` 传入每行一条的模板文件。脚本轮流取用模板，把 `{i}` 换成请求序号。上传协议等带附件的场景使用专门的采集流程。采购提交、发信和外部写操作只对受控替身或演练环境执行。

## 怎样设计对照

| 问题 | 负载设置 | 主要观察 |
| --- | --- | --- |
| 用户或组织限额是否影响排队 | S1 单用户 10 条，S2 同组织多用户 20 条，S3 多组织 50 条。冷启动 S4 另做每轮 30 条 | 首批延迟、租户分布、降级和长尾 |
| 基础链路是否稳定 | A1/A2/A3 固定同组织多用户、模板、并发和超时，只将问候条数改为 50、500、2000 | 完成率、超时、成功延迟、标题任务和费用 |
| 业务路径哪里慢 | B1 单并发金标，B2 同类业务并发 5。按采购、合同、查数、单图及完整月报分别统计 | 质量、耗时、缺失账本和工具失败 |
| 上下文或模型策略有何影响 | C 固定题集、评分器、并发及输入数据，每次只改变一个策略 | 硬检查、输入和输出 token、缓存、单次费用与延迟 |
| Worker 并发是否合适 | D 以相同任务组合和客户端并发比较聊天 worker 并发 3、5、10。多组织或多用户另列 | 恢复等待、吞吐、超时与最终状态 |
| 发生故障能否恢复 | E 独立注入限流、超时、进程中断或租约丢失。只有预期降级的实验才加 `--allow-fallback` | 恢复时长、重试与业务执行次数、重复副作用、人工复核状态 |

多用户用 `--user-ids user-liancai-chen,user-liancai-lin,user-liancai-zhou`。跨组织需同时给出等长的 `--partnership-ids` 和 `--user-ids`，顺序一一配对。单数参数仍需提供。

- **闭环**　`--concurrency` 控制同时在途的请求数。一个请求结束或超时后，才有空位发下一个。
- **开环**　在相同参数上加 `--arrival-rate 30 --max-pending 20`，目标每分钟到达 30 条，最多 20 条在途或等待。达到上限后生成器丢弃新请求。另查计划时间、实际发送时间及 `generator_delay_seconds`，不能用闭环吞吐代替开环到达率。

每次正式运行指定独立的输出路径并保存命令。比较版本时固定数据、消息、用户分布、超时、预热、模型与配置。只测一个批次就只报告那次观测。把授权拒绝、备用模型、残留任务和缺失章节导致的路径变化单独列出。

## 怎样读压测 JSON

| 字段 | 解释 |
| --- | --- |
| `offered`、`submitted`、`completed` | 计划数、扣除生成器丢弃后的尝试数、期限内收到回复数。完成率为 `completed / submitted`。入队报错也占一次尝试 |
| `outcomes`、`timeouts` | 区分 `completed`、`client_timeout`、`enqueue_error`、`poll_error`、`generator_dropped`。只有第二类计入超时 |
| `completed_p*_seconds` | 仅统计按时收到回复的样本。成功数不足 300 时不报成功 P99。P95 建议同时给样本量和超时数 |
| `observed_p*_seconds` | 所有带耗时的客户端观测，含失败及被期限截断的超时。不能据此估算超时任务的最终耗时 |
| `open_loop_send_rate_per_minute`、`completion_rate_per_minute` | 前者按首末实际发送间隔计算，后者按开始调度到全部客户端请求返回的时长计算 |
| `follow_up` | 只跟踪本批会话的聊天、标题和关联 Run。默认最多追加轮询 30 秒，`--settle-timeout 0` 只取快照。单次数据库操作耗时另计 |
| `usage`、`route_fallback` | 快照时已记账的成功模型调用，以及降级次数。检查 `snapshot_incomplete`、`scope_note` 和缺失用量，费用可能低估 |

`--request-timeout` 控制单次 HTTP 请求，`--completion-timeout` 控制入队后等回复的期限。客户端超时不会取消服务端任务。事后完成时补记终态，保留原超时。服务端监控的成功 Run 时长与客户端收到回复的时长分开报告。

## 从慢请求追到原因

1. 从输出找到 `session_id`、`run_id`、`outcome` 和超时时的服务端状态。在 `/api/runs/{id}/trace` 对照[运行状态与恢复](../architecture/runtime.md)。
2. 分开看首次排队、让出 worker 等待子任务、恢复后再排队、模型及工具调用。`started_at - created_at` 只算首次排队。`ended_at - started_at` 含后续等待。并发步骤可能重叠，不能把各调用耗时相加当作用户总耗时。
3. 对照 [错误策略](../architecture/errors.md)核查 429、超时、熔断、重试、租约、outbox 和工作进程日志。按组织查长期账本可用 `./dev py scripts/evaluation_metrics.py --org-id dist-liancai`。这会统计该组织的 Run 和工具，范围大于本次会话。
4. 对账时区分聊天与标题、实际用量与估算。按提供商和模型分组，只对有缓存细分的样本计算命中 token 总数除以输入 token 总数。缺失记空，明确零值保留。缓存创建、命中和未命中分列。费用依据[项目价表](../../backend/llm/pricing.py)估算，记录所用版本和时段。
5. 在同一组条件下只改一个瓶颈再测。记录原始和复测批次，写明未完成的后台任务、排除项与证据路径。
