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
          "A3 和后续实验的未完成部分不能作为通过结果。完整进度与命令见原始目录中的 load-progress.json、domain-progress.json。"),
         "", "- 日期与时区：2026-12-02，America/Los_Angeles。",
         "- 代码：`b776b02` 加当前工作区修改；源码和金标哈希见 `manifest.json`。",
         "- 运行：统一通过 `./dev`；Docker 10 CPU、约 16 GB 内存；默认聊天 worker=5，标题 worker=2。",
         "- 用户确认电脑开启 VPN 或代理，本轮未修改网络设置。容器代理环境变量未设置。",
         "- 金标：`golden_all_v2.jsonl` 的 core / dev / heldout；主观 judge 项不计入硬检查通过数。",
         "", "## 前置检查与 E", "",
         "同一工作区刚完成后端 835 项、前端 53 项测试，均通过；TypeScript、构建与不变量检查通过。SIM108 修复后 Ruff 通过。",
         f"E 相关测试文件共 {summary['fault_injection']['tests']} 项回归，0 失败、0 跳过，包括重试、租约、outbox、熔断、死信与副作用幂等。复用该轮 JUnit，没有把测试耗时当作生产恢复时间，也没有注入真实厂商 429。",
         "", "## 连接异常与恢复", "",
         "S4 第三轮 30/30 完成，但 Qwen 的两次 TLS 连接错误触发 DeepSeek 降级，零降级健康检查失败。",
         "首轮 A2 500/500 完成，却有 1305/1500 次路由降级：58 次真实 Qwen 失败（56 次连接错误、2 次超时），1247 次是熔断打开后跳过主模型。该批 P50 1.57 秒主要反映备用模型路径，不能当作性能提升。",
         "A3 首次尝试在预建会话阶段停止，核对没有提交 chat run，不能作为正式 A3 数据。所有旧结果与停止记录保留。",
         "只读连接探测曾复现失败，随后普通 HTTP、SDK 与并发流式探测成功。重启后的部分降级仅来自熔断冷却；最终 recovery-r3 为 20/20、零降级，才另存恢复后复跑。现有证据不足以把原因直接归于 VPN、供应商或某段代码。",
         "", "## 问候负载与历史比较", ""]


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
if summary.get("semantic_review"):
    lines += ["", "## 语义复核与评分口径", "",
              summary["semantic_review"]["method"], ""]
    for item in summary["semantic_review"]["items"]:
        lines.append(f"- **{item['id']} · {item['classification']}**：{item['finding']}")

lines += ["", "## 比较口径", "",
          "延迟统计只包含客户端期限内收到回复的请求，超时单列；少于 300 个成功样本不报 P99。领域小样本少于 20 不报 P95。标题任务另查最终状态。",
          "费用沿用仓库固定人民币价表，是估算而非厂商账单；原始随访费用与任务收口后的补采费用分别保存。缺失账本、未知 usage 或仍在执行时的费用不能视为完整成本。",
          "D 组内只改变聊天 worker 数与配套连接池；标题 worker 保持 2。历史记录部分写标题 worker=3，并且部分客户端超时没有完整收口，因此历史数字不构成严格单变量因果实验。",
          "本轮每批领域实验按所属任务树收口后再进入下一批；历史 W3 的残余任务与费用不完整，不能把口径差异误当成代码优化。heldout 已在历史使用，本次属于回归。",
          "", "## 原始文件", "",
          "- [完整统计与逐项硬检查](../exports/full-20261202/summary.json)",
          "- [运行环境与源码哈希](../exports/full-20261202/manifest.json)",
          "- [负载实验进度](../exports/full-20261202/load-progress.json)",
          "- [离线测试结果](../exports/regression-20261202/summary.json)",
          "", "原始 JSON、JSONL、日志、任务收口快照和实验编排脚本都位于 `docs/experiments/exports/full-20261202/`。"]
(ROOT / "docs/experiments/records/39-full-regression-20261202.md").write_text("\n".join(lines) + "\n")
(OUT / "completeness.json").write_text(json.dumps({"complete": done, "expected_domain_samples": sum(expected.values()),
                                                  "missing": missing}, ensure_ascii=False, indent=2))
print(json.dumps({"complete": done, "missing_batches": len(missing)}, ensure_ascii=False))
