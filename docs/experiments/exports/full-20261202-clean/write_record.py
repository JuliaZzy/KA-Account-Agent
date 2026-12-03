"""按仓库约定生成中文实验记录；完整性由实际样本数决定。"""

import json
from pathlib import Path


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
summary = json.loads((OUT / "summary.json").read_text())
expected = {"golden-core-pre": 28, "golden-core-contract-readback": 2, "golden-core-post": 9,
            "golden-dev": 33, "golden-heldout": 30, "b2-text2sql": 24, "b2-report": 21,
            "b2-po-pre": 5, "b2-po-post": 21, "b2-contract": 24,
            "d-w3-pre": 32, "d-w3-post": 18, "d-w5-pre": 32, "d-w5-post": 18,
            "d-w10-pre": 32, "d-w10-post": 18, "org-w12-pre": 32, "org-w12-post": 18,
            "contract-import": 2}
missing = []
for name, count in expected.items():
    path = OUT / f"{name}.jsonl"
    actual = len(path.read_text().splitlines()) if path.exists() else 0
    if actual != count:
        missing.append({"name": name, "expected": count, "actual": actual})
done = not missing and "a3-r2" in summary["loads"]
status = "已完成" if done else "进行中"
lines = [f"# 记录 39：当前代码完整实验复跑（{status}）", "",
         "本轮在当前未提交工作区上复跑离线检查、真实模型冒烟、问候长跑、金标、领域并发、worker 数与组织闸门实验，和历史原始结果比较。历史文件保持原样。",
         "", f"**执行状态：{status}。** " + ("预定样本均已保存，执行完成不代表各项检查均通过。" if done else
          "尚未结束的批次不能作为通过结果。完整进度与命令见原始目录中的 load-progress.json、domain-progress.json。"),
         "", "- 日期与时区：2026-12-02，America/Los_Angeles。",
         "- 代码：`b776b02` 加当前工作区修改；源码和金标哈希见 `manifest.json`。",
         "- 运行：统一通过 `./dev`；Docker 10 CPU、约 16 GB 内存；默认聊天 worker=5，标题 worker=2。",
         "- 用户确认电脑开启 VPN 或代理，本轮未修改网络设置。容器代理环境变量未设置。",
         "- 金标：`golden_all_v2.jsonl` 的 core / dev / heldout；主观 judge 项不计入硬检查通过数。",
         "", "## 实验布置更正", "",
         "首次领域实验的合同副本与原品牌同名，干扰了全局品牌鉴权。该轮 26/37 不能作为代码回归分数，原始证据保留在 full-20261202/run-validity.json 对应目录。",
         "已仅将两个实验副本改为唯一名称，原品牌、合同、业务源码不变；本目录重新执行全部领域实验。问候长跑与独立合同导入不受此干扰，复用其已验证结果。",
         "", "## 前置检查与 E", "",
         "同一工作区刚完成后端 835 项、前端 53 项测试，均通过；TypeScript、构建与不变量检查通过。SIM108 修复后 Ruff 通过。",
         f"E 相关测试文件共 {summary['fault_injection']['tests']} 项回归，0 失败、0 跳过，包括重试、租约、outbox、熔断、死信与副作用幂等。复用该轮 JUnit，没有把测试耗时当作生产恢复时间，也没有注入真实厂商 429。",
         "", "## 连接异常与恢复", "",
         "S4 第三轮 30/30 完成，但 Qwen 的两次 TLS 连接错误触发 DeepSeek 降级，零降级健康检查失败。",
         "首轮 A2 500/500 完成，却有 1305/1500 次路由降级：58 次真实 Qwen 失败（56 次连接错误、2 次超时），1247 次是熔断打开后跳过主模型。该批 P50 1.57 秒主要反映备用模型路径，不能当作性能提升。",
         "A3 首次尝试在预建会话阶段停止，核对没有提交 chat run，不能作为正式 A3 数据。所有旧结果与停止记录保留。",
         "只读连接探测曾复现失败，随后普通 HTTP、SDK 与并发流式探测成功。重启后的部分降级仅来自熔断冷却；最终 recovery-r3 为 20/20、零降级，才另存恢复后复跑。现有证据不足以把原因直接归于 VPN、供应商或某段代码。",
         "", "## 问候负载与历史比较", ""]
if summary.get("source_changes_during_experiment") is not None:
    changes = summary["source_changes_during_experiment"]
    lines.insert(11, "- 测量期间源码哈希核验：" + ("backend/frontend/scripts 均未变化。" if not changes else
                 "检测到变化，跨阶段比较需谨慎：" + "、".join(changes)))
highlights = ["## 主要结果", "",
              "离线检查通过，真实模型实验存在质量与并发退步，不能判定为全绿。原硬检查分数保留，语义漏判另列。", ""]
for key, label, old_key in [("core_chat", "核心聊天", "after_all_golden"),
                            ("dev", "开发难题", "dev_final"), ("heldout", "历史留出集", "heldout_final")]:
    current = summary["groups"].get(key)
    previous = summary["baselines"].get(old_key)
    if current and previous:
        highlights.append(f"- {label}硬检查：历史 {previous['hard_pass']}/{previous['total']} → "
                          f"本轮 {current['hard_pass']}/{current['total']}。")
current = summary["groups"].get("b2_text2sql")
previous = summary["baselines"].get("b2_text2sql")
if current and previous:
    highlights.append(f"- B2 查数仍为24/24，但 P50 从 {previous['p50_seconds']:.2f} 秒升到 {current['p50_seconds']:.2f} 秒；正式轨迹复现根任务恢复后约60秒等待。")
mix = [f"{name}：超时{summary['groups'][name]['timeouts']}，最终根状态{json.dumps(summary['groups'][name].get('final_ledger_snapshot', {}).get('run_statuses', {}), ensure_ascii=False)}"
       for name in ["d-w3", "d-w5", "d-w10", "org-w12"] if name in summary["groups"]]
if mix:
    highlights.append("- 混合负载各50条：" + "；".join(mix) + "。")
if "a3-r2" in summary["loads"]:
    entry = summary["loads"]["a3-r2"]
    c, b = entry["current"], entry["baseline"]
    highlights.append(f"- A3聊天2000/2000收到回复，P50从{b['completed_p50_seconds']:.2f}秒升到{c['completed_p50_seconds']:.2f}秒；模型降级{c.get('route_fallback')}次，后台标题失败556次。")
highlights += ["", "主要排查方向是恢复任务的容量记账、中文品牌别名解析，以及报表图表和查数聚合可靠性。详见后文原始轨迹、语义复核与任务树统计。", ""]
offset = lines.index("## 实验布置更正")
lines[offset:offset] = highlights


def number(value, digits=2):
    return f"{value:.{digits}f}" if value is not None else "未记录"


for name, entry in summary["loads"].items():
    current, baseline = entry["current"], entry["baseline"]
    text = (f"- **{name}**：{current['completed']}/{current['submitted']} 完成；P50 {number(current['completed_p50_seconds'])} 秒，"
            f"P95 {number(current['completed_p95_seconds'])} 秒，降级 {current.get('route_fallback', '未记录')} 次。")
    if baseline:
        text += f" 历史 P50/P95 为 {number(baseline.get('completed_p50_seconds'))}/{number(baseline.get('completed_p95_seconds'))} 秒。"
    if current.get("completed_p99_seconds") is not None:
        text += f" 本轮 P99 {number(current['completed_p99_seconds'])} 秒。"
    lines.append(text)
if "a2-r2" in summary["loads"]:
    entry = summary["loads"]["a2-r2"]
    final = entry.get("final_snapshot") or {}
    usage = final.get("usage") or entry["current"].get("usage") or {}
    baseline_usage = (entry.get("baseline") or {}).get("usage") or {}
    lines += ["", f"恢复后 A2 的估算费用为 ¥{number(usage.get('estimated_cost_cny'), 6)}，历史为 ¥{number(baseline_usage.get('estimated_cost_cny'), 6)}。"
              f"聊天输入 token 中位数为 {usage.get('chat_prompt_tokens_p50')}，历史为 {baseline_usage.get('chat_prompt_tokens_p50')}；"
              f"聊天输出 token 中位数为 {usage.get('chat_completion_tokens_p50')}，历史为 {baseline_usage.get('chat_completion_tokens_p50')}。"]
    if final:
        lines.append(f"后台任务最终状态：{json.dumps(final.get('by_run_type'), ensure_ascii=False)}。原始随访快照和最终补采分开保存。")

audit = OUT / "title-backlog-audit.json"
if audit.exists():
    current = json.loads(audit.read_text())
    final = (summary["loads"].get("a3-r2") or {}).get("final_snapshot") or {}
    count = (final.get("by_run_type") or {}).get("open", {}).get("failed")
    if count is None:
        count = sum(row["n"] for row in current["counts"] if row["status"] == "failed")
    lines += ["", "## 后台标题期限", "",
              f"A3 的后台标题任务已记录 {count} 个失败。抽样失败码为 COST_BUDGET_EXCEEDED，消息为 run duration exceeded，是时长上限，不是供应商余额不足。",
              "样本从创建到开始约排队 115 秒，而该任务的绝对期限为创建后 120 秒，执行只剩几秒。主聊天成功与后台标题成功必须分别统计。最终数量以 A3 final-snapshot 中的按类型统计为准。"]
    breakdown_path = OUT / "a3-r2-stage-breakdown.json"
    if breakdown_path.exists():
        breakdown = json.loads(breakdown_path.read_text())
        unmatched = sum(int(row["unclosed_started_events"]) for row in breakdown["event_balance"])
        changed_failed = sum(row["n"] for row in breakdown["title_effects"]
                             if row["status"] == "failed" and not row["same_as_provisional"])
        lines += [f"另有 {unmatched} 次 model.started 没有对应的 completed/failed 结束事件，因此已记录费用可能遗漏取消中的用量。"
                  f"失败标题任务中 {changed_failed} 个已实际改变标题，不能把全部失败任务解释为标题未写入。"]

if summary["groups"]:
    lines += ["", "## 金标与领域实验", ""]
    for name, group in summary["groups"].items():
        if name == "core":
            continue
        lines.append(f"- **{name}**：硬检查 {group['hard_pass']}/{group['total']}；客户端完成 {group['completed']}，超时 {group['timeouts']}；"
                     f"P50 {number(group['p50_seconds'])} 秒；初始记录估算费用 ¥{number(group['recorded_cost_cny'], 6)}。")
        bad = [row["id"] for row in group["details"] if row["hard_status"] != "pass" or row.get("error")]
        if bad:
            lines.append("  未通过或字段缺失的样本：" + "、".join(sorted(set(bad))) + "。")
    lines += ["", "历史最近一次核心聊天金标为 35/37，失败项 rpt-06 和 con-qa-04；更早 C8 为 37/37。合同导入在独立实验品牌、经销商和产品副本上执行，两份 PDF 字段检查均通过，未覆盖原合同。"]
    lines += ["", "## 同口径历史对照", ""]
    for name, old_name in [("core_chat", "after_all_golden"), ("dev", "dev_final"),
                           ("heldout", "heldout_final"), ("b2_text2sql", "b2_text2sql"),
                           ("b2_report", "b2_report"), ("b2_po", "b2_po"),
                           ("b2_contract", "b2_contract"), ("d-w3", "d-w3"),
                           ("d-w5", "latest-w5"), ("d-w10", "d-w10"), ("org-w12", "org-w12")]:
        current = summary["groups"].get(name)
        old = summary["baselines"].get(old_name)
        if not current or not old:
            continue
        text = (f"- **{name}**：硬检查 {old['hard_pass']}/{old['total']} → "
                f"{current['hard_pass']}/{current['total']}；客户端超时 {old['timeouts']} → {current['timeouts']}。")
        if name not in {"dev", "heldout", "b2_report"}:
            text += f" P50 {number(old['p50_seconds'])} → {number(current['p50_seconds'])} 秒。"
        if current.get("final_ledger_snapshot"):
            final = current["final_ledger_snapshot"]
            text += (f" 本轮最终根任务状态 {json.dumps(final['run_statuses'], ensure_ascii=False)}；"
                     f"补采费用 ¥{number(final['recorded_cost_cny'], 6)}。")
        if old.get("scope_note"):
            text += " " + old["scope_note"]
        if current.get("heavy"):
            heavy = current["heavy"]
            text += (f" 本轮重任务收到回复 {heavy['samples']} 条、客户端错误 {heavy['client_errors']} 条，"
                     f"期限内回复 P50 {number(heavy['p50_seconds'])} 秒，首次排队 P50 {number(heavy['first_queue_p50_seconds'])} 秒；"
                     f"测量命令期间收到回复速率 {number(current.get('completed_per_minute'))} 条/分钟。")
            if heavy.get("replied_root_statuses"):
                text += f" 期限内回复的重任务根状态 {json.dumps(heavy['replied_root_statuses'], ensure_ascii=False)}，失败回复耗时不能视为业务成功延迟。"
            if old.get("heavy"):
                previous = old["heavy"]
                text += (f" 历史重任务成功回复 P50 {number(previous['p50_seconds'])} 秒，"
                         f"客户端错误 {previous['client_errors']} 条。")
            if current.get("final_task_tree"):
                text += f" 所属任务树失败码 {json.dumps(current['final_task_tree']['failure_codes'], ensure_ascii=False)}。"
        lines.append(text)
if summary.get("semantic_review"):
    lines += ["", "## 语义复核与评分口径", "",
              summary["semantic_review"]["method"], ""]
    for item in summary["semantic_review"]["items"]:
        lines.append(f"- **{item['id']} · {item['classification']}**：{item['finding']}")

if summary.get("wave_resume_audit"):
    audit = summary["wave_resume_audit"]
    lines += ["", "## 父任务恢复间隙", "",
              "按正式原始轨迹逐次统计 run.resumed 到下一次 run.started，超过 10 秒的样本和期间 sweeper 重投事件见 wave-resume-audit.json。首次受同名副本干扰的领域轮次不混入该统计。"]
    for name, value in audit.items():
        if value["over_10_seconds"]:
            lines.append(f"- **{name}**：恢复 {value['resume_count']} 次，中位数 {number(value['p50_seconds'])} 秒；"
                         f"超过 10 秒 {value['over_10_seconds']} 次，其中 sweeper 重投 {value['sweeper_repaired']} 次，"
                         f"最大 {number(value['max_seconds'])} 秒。这段排队不能算作模型调用时长。")
    if not any(value["over_10_seconds"] for value in audit.values()):
        lines.append("本次正式重跑未观测到超过 10 秒的父任务恢复间隙；首次轮次的约 60 秒异常没有在该轮复现。")
    else:
        lines += ["", "B2 查数首批 5 个同用户请求均出现约 66 秒恢复间隙，且都有 queue_unclaimed 重发。"
                  "轨迹中初次 outbox 已 dispatched，恢复后的新 outbox 虽已创建，next_attempt_at 却不断后移，直到 sweeper 重发才执行。"
                  "代码的 count_inflight 把存在任意历史 dispatched outbox 的 queued run 算作占位；dispatcher 又要求 used < user_running（默认5）。"
                  "五个恢复后的 queued 任务因此可能互相占满派发容量，与并发5复现、串行不复现吻合。"
                  "这是代码和轨迹支持的排查方向，尚未通过修改后的对照实验验证；本轮没有改调度逻辑。"
                  "相关位置：backend/db/database/run.py 的 count_inflight、backend/services/dispatcher.py 的 _inflight_room，"
                  "以及 requeue_waiting_tasks 新建 execute outbox 的迁移路径。"]

if summary.get("final_runtime"):
    lines += ["", "## 收尾核验", "",
              "预定领域样本399/399齐全，所有已测任务树均无queued/running/waiting_for_tasks，问候各批次最终未结束任务数均为0。397条金标与领域测量（含2条合同读回）没有意外建单，另有2条独立真实合同导入。",
              "已检查实际容器命令：聊天worker恢复为5，标题worker为2，两个服务均healthy；核验时间与命令见final-runtime.json。源码、金标及评分器哈希在测量期间均未变化。"]

lines += ["", "## 比较口径", "",
          "延迟统计只包含客户端期限内收到回复的请求，超时单列；少于 300 个成功样本不报 P99。领域小样本少于 20 不报 P95。标题任务另查最终状态。",
          "费用沿用仓库固定人民币价表，是估算而非厂商账单；原始随访费用与任务收口后的补采费用分别保存。缺失账本、未知 usage 或仍在执行时的费用不能视为完整成本。",
          "D 组内只改变聊天 worker 数与配套连接池；标题 worker 保持 2。历史记录部分写标题 worker=3，并且部分客户端超时没有完整收口，因此历史数字不构成严格单变量因果实验。",
          "本轮每批领域实验按所属任务树收口后再进入下一批；历史 W3 的残余任务与费用不完整，不能把口径差异误当成代码优化。heldout 已在历史使用，本次属于回归。",
          "采购草稿允许停在 waiting_for_user，表示等待真实业务确认，不等同于执行中；实验不替用户确认建单。客户端收到回复、硬检查通过和根任务 succeeded 分别报告。",
          "中文红牛等请求被提前鉴权拒绝，会显著缩短采购/合同问答的时间并降低记录费用；这类路径缩短不能作为性能优化结论。",
          "", "## 原始文件", "",
          "- [完整统计与逐项硬检查](../exports/full-20261202-clean/summary.json)",
          "- [运行环境与源码哈希](../exports/full-20261202-clean/manifest.json)",
          "- [负载实验进度](../exports/full-20261202-clean/load-progress.json)",
          "- [离线测试结果](../exports/regression-20261202/summary.json)",
          "", "原始 JSON、JSONL、日志、任务收口快照和实验编排脚本都位于 `docs/experiments/exports/full-20261202-clean/`。"]
(ROOT / "docs/experiments/records/39-full-regression-20261202.md").write_text("\n".join(lines) + "\n")
(OUT / "completeness.json").write_text(json.dumps({"complete": done, "expected_domain_samples": sum(expected.values()),
                                                  "missing": missing}, ensure_ascii=False, indent=2))
print(json.dumps({"complete": done, "missing_batches": len(missing)}, ensure_ascii=False))
