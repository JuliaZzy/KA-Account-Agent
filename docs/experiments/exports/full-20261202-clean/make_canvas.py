"""把已完成的实验结果嵌入 Canvas，供并排查看与后续更新。"""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


OUT = Path(__file__).resolve().parent
data = json.loads((OUT / "summary.json").read_text())
data["captured_at"] = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %H:%M %Z")
source = '''import { Stack, Row, H1, H2, Text, Table, Callout, Button, useCanvasState, useHostTheme } from "cursor/canvas";

const data: any = __DATA__;
const names: Record<string, string> = {s1:"S1 单用户",s2:"S2 同组织多用户",s3:"S3 多组织","s4-r1":"S4 单用户首次","s4-r2":"S4 三用户","s4-r3":"S4 单用户重复",a1:"A1 · 50 条",a2:"A2 · 500 条",a3:"A3 · 2000 条","a2-r2":"A2 恢复后复跑","a3-r2":"A3 恢复后复跑",core_chat:"核心聊天金标",core_contract_readback:"已有合同读回",dev:"难题开发集",heldout:"历史留出集",b2:"B2 领域并发 5","d-w3":"D · worker 3","d-w5":"D · worker 5","d-w10":"D · worker 10","org-w12":"组织闸门 · worker 12","contract-import":"新合同真实导入"};
const num = (value: any, digits = 2) => value == null ? "未记录" : Number(value).toFixed(digits);
Object.assign(names,{b2_text2sql:"B2 · 查数",b2_report:"B2 · 报表",b2_po:"B2 · 采购草稿",b2_contract:"B2 · 合同问答"});
const historical: Record<string,string> = {core_chat:"after_all_golden",dev:"dev_final",heldout:"heldout_final",b2_text2sql:"b2_text2sql",b2_report:"b2_report",b2_po:"b2_po",b2_contract:"b2_contract","d-w3":"d-w3","d-w5":"latest-w5","d-w10":"d-w10","org-w12":"org-w12"};

export default function ExperimentReview() {
  const theme = useHostTheme();
  const [showBaseline, setShowBaseline] = useCanvasState("show-baseline", true);
  const loads = Object.entries(data.loads) as [string, any][];
  const groups = Object.entries(data.groups).filter(([key]) => key !== "core") as [string, any][];
  const failed = loads.filter(([, value]) => value.current.route_fallback > 0 || value.current.completion_rate < 100);
  const settledLoads = loads.filter(([, value]) => value.final_snapshot?.by_run_type?.open);
  return <Stack gap={20} style={{padding:24,background:theme.bg.editor,color:theme.text.primary}}>
    <Stack gap={6}>
      <H1>全实验复跑 · 2026 年 12 月 2 日</H1>
      <Text>{data.execution_complete ? "预定领域样本399/399齐全，执行已完成；各项未通过结果保留。" : "只显示已经生成原始结果的批次；运行中的批次不计为通过。"}快照：{data.captured_at}。</Text>
      {data.final_runtime && <Text tone="secondary">收尾已验证：聊天worker=5，标题worker=2，均healthy；所有已测任务树无执行中任务。</Text>}
    </Stack>
    <Callout tone="info">首次领域轮次受到实验合同副本同名干扰，已保留证据并作废其回归分数；这里的领域结果来自副本改为唯一名称后的完整重跑。问候长跑与独立合同导入已核实不受影响。</Callout>
    {failed.length > 0 && <Callout tone="warning">{failed.map(([key]) => names[key]).join("、")} 存在降级或未完成，保留失败判定。S4 第三轮的两次降级均记录到 Qwen TLS 连接异常，不能据此认定为代码回归。</Callout>}
    {data.live_progress?.stage === "a3-r2" && !data.loads["a3-r2"] && <Stack gap={10}>
      <H2>A3 正在运行 · 临时服务端快照</H2>
      <Table headers={["任务类型","状态","数量"]}
        rows={data.live_progress.counts.map((row:any) => [row.run_type === "open" ? "后台标题" : row.run_type === "chat" ? "聊天" : row.run_type,row.status,row.n])}
        rowTone={data.live_progress.counts.map((row:any) => row.status === "failed" ? "warning" : "neutral")} />
      <Text style={{color:theme.text.secondary}}>这是按时间窗观察的临时进度，不是 A3 正式统计；最终以精确会话范围和后台收口结果为准。</Text>
    </Stack>}
    <Row gap={12} align="center" justify="space-between">
      <H2>链路与问候负载 · 已记录 {loads.length} 批结果（含复跑）</H2>
      <Button onClick={() => setShowBaseline(!showBaseline)}>{showBaseline ? "隐藏历史基线" : "显示历史基线"}</Button>
    </Row>
    <Table headers={showBaseline ? ["批次","完成 / 请求","当前 P50（秒）","历史 P50（秒）","当前 P95（秒）","历史 P95（秒）","当前降级"] : ["批次","完成 / 请求","P50（秒）","P95（秒）","P99（秒）","降级"]}
      rows={loads.map(([key,{current:c,baseline:b}]) => showBaseline ? [names[key],`${c.completed}/${c.submitted}`,num(c.completed_p50_seconds),num(b?.completed_p50_seconds),num(c.completed_p95_seconds),num(b?.completed_p95_seconds),c.route_fallback ?? "未记录"] : [names[key],`${c.completed}/${c.submitted}`,num(c.completed_p50_seconds),num(c.completed_p95_seconds),num(c.completed_p99_seconds),c.route_fallback ?? "未记录"])}
      rowTone={loads.map(([,v]) => v.current.route_fallback > 0 || v.current.completion_rate < 100 ? "warning" : "neutral")} />
    <Text style={{color:theme.text.secondary}}>延迟从提交到 assistant 回复写回；成功样本不足 300 不报 P99。历史来源与每批具体配置保存在 summary.json。各轮的模型缓存温度没有人为固定。</Text>
    {settledLoads.length > 0 && <Stack gap={10}>
      <H2>前台聊天与后台标题 · 收口后的准确统计</H2>
      <Table headers={["批次","聊天成功","标题成功","标题失败 / 取消","未结束","最终记录费用（元）"]}
        rows={settledLoads.map(([key,v]) => {const f=v.final_snapshot;const o=f.by_run_type.open;return [names[key] ?? key,f.by_run_type.chat?.succeeded ?? 0,o.succeeded ?? 0,(o.failed ?? 0)+(o.cancelled ?? 0),f.follow_up.unfinished_count,num(f.usage?.estimated_cost_cny,4)];})}
        rowTone={settledLoads.map(([,v]) => v.final_snapshot.by_run_type.open.failed ? "warning" : "neutral")} />
      <Text style={{color:theme.text.secondary}}>A3 标题失败的错误码为 COST_BUDGET_EXCEEDED，样本耗尽创建后 120 秒的时限。556 次失败中 58 次已改变标题；497 次模型开始没有结束事件，取消中的用量可能缺失。费用是已记录 usage 的固定价表估算，原始随访与最终补采分别保留。</Text>
    </Stack>}
    {groups.length > 0 && <Stack gap={12}>
      <H2>质量与领域负载</H2>
      <Table headers={["批次","硬检查通过 / 请求","完成","客户端超时","P50（秒）","P95（秒）","已记录估算费用（元）"]}
        rows={groups.map(([key,g]) => [names[key] ?? key,`${g.hard_pass}/${g.total}`,g.completed,g.timeouts,num(g.p50_seconds),g.total < 20 ? "样本不足" : num(g.p95_seconds),num(g.recorded_cost_cny,4)])}
        rowTone={groups.map(([,g]) => g.hard_pass < g.total ? "warning" : "neutral")} />
      <Text style={{color:theme.text.secondary}}>硬检查通过与请求完成分开统计。主观 judge 不计入通过数；历史留出集已使用过，本次是回归验证。合同读回与真实导入分别报告。</Text>
      {showBaseline && <Table headers={["批次","历史硬检查","当前硬检查","历史 / 当前超时","最终根任务状态"]}
        rows={groups.filter(([key]) => historical[key] && data.baselines[historical[key]]).map(([key,g]) => {const b=data.baselines[historical[key]];return [names[key] ?? key,`${b.hard_pass}/${b.total}`,`${g.hard_pass}/${g.total}`,`${b.timeouts} / ${g.timeouts}`,JSON.stringify(g.final_ledger_snapshot?.run_statuses ?? {})];})} />}
      <Text style={{color:theme.text.secondary}}>开发/留出集历史部分月报流程预算较低，B2 历史月报缺洞察/审阅，因此这些完整报告的延迟与费用不直接比较。历史部分轮次标题 worker=3，本轮为2，不能作单变量因果推断。</Text>
      {groups.some(([key,g]) => (key.startsWith("d-w") || key === "org-w12") && g.final_task_tree) && <Table headers={["混合批次","最终根任务状态","整棵任务树仍在执行","任务树失败码 / 次数"]}
        rows={groups.filter(([key,g]) => (key.startsWith("d-w") || key === "org-w12") && g.final_task_tree).map(([key,g]) => [names[key],JSON.stringify(g.final_ledger_snapshot?.run_statuses ?? {}),g.final_task_tree.active,JSON.stringify(g.final_task_tree.failure_codes)])} />}
    </Stack>}
    {data.semantic_review?.items?.length > 0 && <Stack gap={10}>
      <H2>原始分数与语义复核</H2>
      <Text>{data.semantic_review.method}</Text>
      <Table headers={["题目","原硬检查","复核分类","依据"]}
        rows={data.semantic_review.items.map((item:any) => [item.id,item.automatic,item.classification,item.finding])} />
    </Stack>}
    {data.wave_resume_audit && Object.values(data.wave_resume_audit).some((row:any) => row.over_10_seconds > 0) && <Stack gap={10}>
      <H2>父任务恢复等待 · 正式轨迹</H2>
      <Table headers={["批次","恢复次数","中位等待（秒）","最大等待（秒）","超过10秒","期间sweeper重发"]}
        rows={Object.entries(data.wave_resume_audit).filter(([,row]:any) => row.over_10_seconds > 0).map(([key,row]:any) => [key,row.resume_count,num(row.p50_seconds),num(row.max_seconds),row.over_10_seconds,row.sweeper_repaired])} />
      <Text style={{color:theme.text.secondary}}>来源：wave-resume-audit.json，run.resumed 到下一次 run.started。B2 查数首批5条约66秒等待，恢复的新outbox延后派发，旧outbox仍为dispatched；容量统计可能把这些queued任务互相计入占位。尚未做修复后的对照验证。</Text>
    </Stack>}
    <Stack gap={10}>
      <H2>E · 故障恢复</H2>
      <Text>{data.fault_injection.tests} 项相关测试，{data.fault_injection.failed} 失败、{data.fault_injection.skipped} 跳过。复用同一工作区刚完成的 835 项全量测试结果。</Text>
      <Text style={{color:theme.text.secondary}}>{data.fault_injection.mode}。测试执行耗时不能当作线上恢复时间。</Text>
    </Stack>
    <Text style={{color:theme.text.secondary}}>来源：docs/experiments/exports/full-20261202-clean/summary.json；离线验证：regression-20261202/junit.xml。费用使用仓库固定价表估算，未完成任务与缺失 usage 会使费用不完整。</Text>
  </Stack>;
}
'''.replace("__DATA__", json.dumps(data, ensure_ascii=False))
target = Path("/Users/juliazzy/.cursor/projects/Users-juliazzy-Workspace-ka-account-agent/canvases/full-regression-20261202.canvas.tsx")
target.write_text(source)
print(target)
