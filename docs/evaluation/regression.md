# 离线回归

用离线回归确认代码约定。所有项目命令从仓库根经 `./dev` 进入 Compose。后端测试只用 `FakeLLM` 或固定样本。数据库测试从 [make_db](../../tests/conftest.py) 获取一次性 PostgreSQL 库。若数据库测试意外跳过，先核对 Compose 注入的测试连接。

## 常规检查

```bash
./dev lint
./dev test --junitxml=eval/results/regression/tests.xml
./dev py scripts/evaluation_metrics.py \
  --junitxml eval/results/regression/tests.xml \
  --output eval/results/regression/summary.json
./dev test-web
./dev check-web
```

[持续集成](../../.github/workflows/test.yml)与上面的回归命令共用 `eval/results/regression/`。JUnit 汇总给出通过、断言失败、错误和跳过数。通过率分母为前三项之和，跳过单列。先看是否成功收集全部测试，收集失败时不能从部分结果推断整套通过。前端单测和构建状态另列。耗时指标测试使用构造样本，实际负载另见[压测](performance.md)。

## 十条跨模块检查

需要快速定位影响范围时运行这组用例。它们依次覆盖 HTTP 聊天、采购确认、合同导入、月报修订、分析代码限制、品牌资料引用、合作关系隔离、拒绝写 SQL、并行子任务和工作进程丢失后的幂等恢复。

```bash
./dev test \
  tests/test_app.py::test_full_flow \
  tests/test_submit.py::test_confirm_creates_one_order_and_burns_the_token \
  tests/test_contract_read.py::test_read_and_file_an_agreement \
  tests/test_report_agent.py::test_review_passes_at_85_and_revises_named_sections_together \
  tests/test_report_agent.py::test_insight_code_reads_the_rows_and_rejects_an_import \
  tests/test_brand_rag.py::test_brand_question_is_retrieved_then_answered_by_the_text_model \
  tests/test_text2sql.py::test_a_question_only_sees_this_partnership \
  tests/test_text2sql.py::test_a_write_is_refused_and_the_order_stays \
  tests/test_fanout.py::test_same_wave_is_two_child_runs \
  tests/test_execution_contract.py::test_a_lost_worker_resumes_without_sending_twice
```

## 按改动补查

| 改动 | 关注的约束 | 对应测试 |
| --- | --- | --- |
| 采购和提交 | 价格与 MOQ 由代码计算，条款有来源，确认失败整体回滚，重试和并发点击只建一单 | [规则](../../tests/test_rules.py)、[槽位](../../tests/test_slots.py)、[校验](../../tests/test_check.py)、[提交](../../tests/test_submit.py) |
| 编排与恢复 | 未知任务、悬空依赖和环，失败材料保留，子任务和 checkpoint 同步提交，跨会话并发与单会话顺序 | [编排](../../tests/test_orchestrator_contract.py)、[并行](../../tests/test_fanout.py)、[会话](../../tests/test_session_concurrency.py)、[恢复](../../tests/test_recovery_contract.py) |
| 模型与容量 | 组织和单次预算，缓存字段缺失与零值，租约续期和回收，备用模型、质量检查和降级轨迹 | [模型](../../tests/test_llm.py)、[容量](../../tests/test_entry_guard.py)、[路由](../../tests/test_model_routing.py)、[供应商故障](../../tests/test_provider_errors.py) |
| 运行与监控 | 终态、取消、重试记账，监控作用域，指标脱敏，空样本、超时和开环丢弃的统计 | [Run API](../../tests/test_run_api.py)、[监控](../../tests/test_monitor_metrics.py)、[压测](../../tests/test_load_test_chat.py)、[指标](../../tests/test_performance_metrics.py) |
| 评测实现 | 合同导入与聊天分别记账，缺少用量显式标记，数字复算和忠实度判分 | [聊天题库](../../tests/test_eval_chat.py)、[ANSWER 正反例](../../tests/test_eval_answer.py)、[金标采集](../../tests/test_experiment_b.py)、[月报评分](../../tests/test_report_judge.py)、[题集校验](golden.md) |
| 评测目录与命令 | 从空结果目录启动、覆盖默认路径、拒绝覆盖输入、采集和评分的阶段一致、缺证据单列 | [路径与命令行](../../tests/test_eval_paths.py)、[评分与汇总](../../tests/test_eval_outputs.py) |

重命名测试、调整用例边界或修改统计分母时同步维护本页。新增用例以测试文件为准，只在上面的入口能帮助判断改动范围时更新列表。
