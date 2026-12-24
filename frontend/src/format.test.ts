import { describe, expect, it } from "vitest";

import {
  chatTitle,
  citationSources,
  dataQueryMark,
  contractFiling,
  contractSaveAction,
  galleryCharts,
  reportCharts,
  reportPaneText,
  reportSaveAction,
  reportTextPatch,
  resultLink,
  resultPanes,
  webNotes,
  discountText,
  draftCasesText,
  failureReason,
  greeting,
  isFailedRow,
  lastMonth,
  lineFlag,
  liveSummary,
  money,
  orderedVsSold,
  revenueLabel,
  rowMatchesFilters,
  failedChoiceValues,
  sumBy,
  termText,
  unitsLabel,
  runNoticeCounts,
  visibleRunTree,
  holdingLine,
  queueLine,
  stepsFromTrace,
} from "./format";

describe("desk formatters", () => {
  it("formats money the way the order panel did", () => {
    expect(money("USD", 1000)).toBe("USD 1,000.00");
    expect(money("USD", null)).toBe("—");
  });

  it("keeps report charts that carry an echarts option", () => {
    const option = { series: [{ type: "line", data: [1, 2] }] };
    expect(reportCharts([{
      id: "chart_002",
      title: "已确认动销",
      subtitle: "近五个报告期",
      echarts_option: option,
    }, {
      title: " ",
      echarts_option: option,
    }, {
      title: "缺配置",
    }, {
      title: "没有编号",
      echarts_option: option,
    }])).toEqual([
      { id: "chart_002", title: "已确认动销", subtitle: "近五个报告期", option },
      { id: "chart_001", title: "没有编号", subtitle: "", option },
    ]);
    expect(reportCharts(null)).toBeUndefined();
    expect(webNotes([" Black Friday ", "", 618])).toEqual(["Black Friday", "618"]);
  });

  it("builds a tab for each order, report, and contract, and keeps a live one last", () => {
    const filing = contractFiling({ title: "2026 协议", file_name: "a.pdf", discount_rules: [] });
    expect(filing?.title).toBe("2026 协议");
    expect(contractFiling({})).toBeUndefined();
    expect(resultPanes({
      hasOrder: true,
      reports: [{ id: "report-2", text: "九月", charts: [] }, { id: "report-4", text: "十月" }],
      contracts: [{ id: "contract-3", filing: filing! }],
      live: { kind: "report", text: "正在写" },
    }).map((pane) => pane.label)).toEqual(["采购单", "报告 1", "报告 2", "报告 3", "合同"]);
    expect(resultPanes({ hasOrder: false, reports: [], contracts: [], live: null })).toEqual([]);
    expect(resultPanes({
      hasOrder: false, reports: [], contracts: [], live: { kind: "po", text: "" },
    }).map((pane) => pane.id)).toEqual(["order-live"]);
    expect(resultPanes({
      hasOrder: false, reports: [], contracts: [], live: null, pending: ["po", "report", "contract"],
    }).map((pane) => pane.id)).toEqual(["order-live", "report-live", "contract-live"]);
    expect(resultLink("报告")).toBe("查看生成的报告");
    expect(resultLink("报告 2")).toBe("查看生成的报告 2");
    expect(resultLink("合同")).toBe("查看生成的合同");
    expect(resultLink("采购单")).toBe("查看采购单");
    expect(resultLink("图表")).toBe("查看图表");
    const picture = { id: "chart_001", title: "销量", subtitle: "", option: { series: [] } };
    expect(resultPanes({
      hasOrder: false,
      reports: [{ id: "report-2", text: "九月" }],
      contracts: [],
      charts: [picture],
      live: null,
    }).map((pane) => pane.label)).toEqual(["报告", "图表"]);
    expect(galleryCharts([
      { reportDraft: true, charts: [picture], historyIndex: 1 },
      { reportDraft: true, charts: [picture], queryCharts: [{ ...picture, id: "chart_002", title: "渠道" }], historyIndex: 3 },
      { reportDraft: true, charts: [picture], queryCharts: [], historyIndex: 5 },
      { charts: [{ ...picture, title: "占比" }], historyIndex: 7 },
    ]).map((chart) => ({ title: chart.title, historyIndex: chart.historyIndex }))).toEqual([
      { title: "渠道", historyIndex: 3 },
      { title: "占比", historyIndex: 7 },
    ]);
  });

  it("edits the report body the pane is showing, not the chat reply", () => {
    const turn = { text: "月报已生成，请在右侧查看。", reportBody: "十月动销" };
    expect(reportPaneText(turn)).toBe("十月动销");
    expect(reportTextPatch(turn, "十月动销。")).toEqual({ reportBody: "十月动销。" });
    expect(reportPaneText({ text: "只有一段", reportBody: "" })).toBe("");
    expect(reportTextPatch({ reportBody: "" }, "补上")).toEqual({ reportBody: "补上" });
    expect(reportPaneText({ text: "旧草稿" })).toBe("旧草稿");
    expect(reportPaneText({ text: "", reportBody: "合计 [[52,603.59 = sum(E1,E2)]]。" })).toBe("合计 52,603.59。");
    expect(reportTextPatch({}, "改过")).toEqual({ text: "改过" });
  });

  it("confirms a new report once, then updates only after an edit", () => {
    expect(reportSaveAction({ saved: false, title: "十月", text: "正文" })).toEqual({
      label: "Confirm", enabled: true,
    });
    expect(reportSaveAction({ saved: false, title: "十月", text: "  " })).toEqual({
      label: "Confirm", enabled: false,
    });
    expect(reportSaveAction({
      saved: true, title: "十月", text: "正文", baselineTitle: "十月", baselineText: "正文",
    })).toEqual({ label: "Update", enabled: false });
    expect(reportSaveAction({
      saved: true, title: "十月修订", text: "正文", baselineTitle: "十月", baselineText: "正文",
    })).toEqual({ label: "Update", enabled: true });
    expect(reportSaveAction({
      saved: true, title: "十月", text: "改过", baselineTitle: "十月", baselineText: "正文",
    })).toEqual({ label: "Update", enabled: true });
  });

  it("confirms a new contract once, then updates only after a term changes", () => {
    const filed = {
      title: "经销协议", contract_type: "distribution_agreement", confirmed: true,
      discount_rules: [{ title: "阶梯", tiers: [{ from_container: 1, to_container: 1, discount_percent: 3 }] }],
      derived_rules: [{ name: "moq" }],
    };
    expect(contractSaveAction({ saved: false, filing: { title: "经销协议" } })).toEqual({
      label: "Confirm", enabled: true,
    });
    expect(contractSaveAction({ saved: true, filing: filed, baseline: filed })).toEqual({
      label: "Update", enabled: false,
    });
    expect(contractSaveAction({ saved: true, filing: filed })).toEqual({
      label: "Update", enabled: false,
    });
    expect(contractSaveAction({
      saved: true,
      filing: { ...filed, title: "经销协议修订", derived_rules: [{ name: "other" }] },
      baseline: filed,
    })).toEqual({ label: "Update", enabled: true });
    expect(contractSaveAction({
      saved: true,
      filing: { ...filed, discount_rules: [{ title: "阶梯", tiers: [{ from_container: 1, to_container: 2, discount_percent: 3 }] }] },
      baseline: filed,
    })).toEqual({ label: "Update", enabled: true });
    expect(contractSaveAction({
      saved: true,
      filing: { ...filed, derived_rules: [{ name: "recomputed" }] },
      baseline: filed,
    })).toEqual({ label: "Update", enabled: false });
  });

  it("keeps a data-query rating only when the log id is a positive integer", () => {
    expect(dataQueryMark({ log_id: 4, feedback: "bad" })).toEqual({ logId: 4, feedback: "bad" });
    expect(dataQueryMark({ log_id: 4, feedback: "maybe" })).toEqual({ logId: 4, feedback: undefined });
    expect(dataQueryMark({ log_id: 0 })).toBeUndefined();
    expect(dataQueryMark(null)).toBeUndefined();
  });

  it("titles a chat from the session title, else the first user line", () => {
    expect(chatTitle({ title: "10 cases fish oil" })).toBe("10 cases fish oil");
    expect(chatTitle({ title: null, history: [{ role: "user", content: "hello there" }] })).toBe("hello there");
    expect(chatTitle({ title: null, history: [{ role: "user", content: "(confirm)" }] })).toBe("New chat");
  });

  it("keeps numbered file citations and drops a blank one", () => {
    expect(citationSources([
      { n: 1, source: "品牌手册.pdf，第3页" },
      { n: 2, source: "  " },
      { n: "3", source: "价目表.pdf，第1页" },
    ])).toEqual([
      { n: 1, source: "品牌手册.pdf，第3页" },
      { n: 3, source: "价目表.pdf，第1页" },
    ]);
    expect(citationSources(undefined)).toBeUndefined();
  });

  it("greets with the partnership names", () => {
    expect(greeting({ distributor_name: "Nordic", brand_name: "Aurora" })).toContain("Nordic");
    expect(greeting({ distributor_name: "Nordic", brand_name: "Aurora" })).toContain("What would you like");
  });

  it("起订量只在箱数不足时紧跟数量显示，商品栏不重复提醒", () => {
    const line = {
      name: "Corn Squares", sku: null, reference: "玉米方块", cases: 1, case_price: 51.99, line_total: 51.99,
      moq_cases: 10, ambiguous: false, unresolved: false, below_moq: true, missing_price: false,
      partial_layer: true, cases_to_full_layer: 11,
    };
    expect(lineFlag(line)).toBe("");
    expect(draftCasesText(line)).toBe("1（最少 10 箱）");
    expect(draftCasesText({ ...line, cases: 10, below_moq: false })).toBe("10");
    expect(draftCasesText({ ...line, cases: 0, below_moq: false })).toBe("待确认");
  });

  it("flags a draft line and describes a contract discount", () => {
    expect(lineFlag({
      name: "Serum", sku: null, reference: "the serum", cases: 10, case_price: null, line_total: null,
      moq_cases: null, ambiguous: true, unresolved: false, below_moq: false, missing_price: false,
      partial_layer: false, cases_to_full_layer: null,
    })).toBe("which one?");
    expect(discountText(null, "USD")).toBe("not yet decided");
    expect(discountText({ kind: "percent", value: 3, source: "contract" }, "USD")).toBe("3% · per contract");
    expect(discountText({ kind: "none" }, "USD")).toBe("none");
  });

  it("keeps commercial terms in English", () => {
    expect(termText("net_60")).toBe("Net 60");
    expect(termText("50_50")).toBe("50/50");
    expect(termText("100_prepaid")).toBe("100% prepaid");
    expect(termText("sea")).toBe("Sea");
    expect(termText("CIF")).toBe("CIF");
  });

  it("rolls the default reporting period back one month", () => {
    expect(lastMonth(new Date(2026, 9, 15))).toBe("2026-09");
    expect(lastMonth(new Date(2026, 0, 2))).toBe("2025-12");
  });

  it("sums confirmed sell-out the way the reports page did", () => {
    const facts = [
      fact("units_sold", "FO-100", 120, "2025-08-01"),
      fact("revenue", "FO-100", 1200, "2025-08-01"),
      fact("units_sold", "SR-200", 30, "2025-08-01"),
      fact("revenue", "SR-200", 1500, "2025-08-01"),
    ];
    const summary = liveSummary(facts, "USD");
    expect(revenueLabel(summary)).toBe("USD 2,700");
    expect(unitsLabel(summary.units)).toBe("150");
    expect(summary.months).toBe(1);
    expect(summary.skus).toBe(2);
    expect(sumBy(summary.revenueRows, (f) => (f.period_start || "").slice(0, 7))).toEqual([
      { label: "2025-08", value: 2700 },
    ]);
  });

  it("compares ordered units with reported sell-out", () => {
    const rows = orderedVsSold(
      [{ items: [{ sku: "FO-100", quantity: 10, case_pack: 12, product_name: "Fish Oil" }] }],
      [fact("units_sold", "FO-100", 60, "2025-08-01")],
    );
    expect(rows).toEqual([{ sku: "FO-100", product: "Fish Oil", ordered: 120, sold: 60, sellThrough: 0.5 }]);
  });

  it("reads a failed step out of a table row", () => {
    const event = {
      event_type: "step.failed",
      payload_json: { status: "failed", error: { message: "COST_BUDGET_EXCEEDED" } },
    };
    expect(isFailedRow(event)).toBe(true);
    expect(failureReason(event)).toBe('{"message":"COST_BUDGET_EXCEEDED"}');
    expect(isFailedRow({ event_type: "model.quality_gate_failed", payload_json: {} })).toBe(false);
    expect(isFailedRow({
      event_type: "recovery.decided",
      payload_json: { mode: "none", error: { code: "INVALID_JSON", message: "model did not return valid JSON" } },
    })).toBe(false);
    expect(isFailedRow({ status: "failed", event_type: "model.completed" })).toBe(true);
    expect(isFailedRow({ status: "succeeded", error_json: null })).toBe(false);
    expect(isFailedRow({ status: "succeeded", error_json: { code: "NO_RUN_SEAT" } })).toBe(false);
    const failed = { status: "failed", event_type: "step.failed", run_id: "same" };
    const done = { status: "succeeded", event_type: "step.completed", run_id: "same" };
    expect(rowMatchesFilters(failed, { status: ["failed"] })).toBe(true);
    expect(rowMatchesFilters(done, { status: ["failed"] })).toBe(false);
    expect(rowMatchesFilters(failed, { status: ["failed", "succeeded"] })).toBe(true);
    expect(failedChoiceValues([failed, done], "status")).toEqual(["failed"]);
    expect(failedChoiceValues([failed, done], "event_type")).toEqual(["step.failed"]);
    expect(failedChoiceValues([failed, done], "run_id")).toEqual([]);
  });

  it("nests child runs under the parent until the triangle is opened", () => {
    const parent = { id: "parent", ownerRunId: "" };
    const child = { id: "child", ownerRunId: "parent" };
    const other = { id: "other", ownerRunId: "" };
    const rows = [parent, child, other];
    const always = () => true;
    expect(visibleRunTree(rows, new Set(), "", always).map((item) => item.row.id)).toEqual(["parent", "other"]);
    expect(visibleRunTree(rows, new Set(["parent"]), "", always).map((item) => [item.row.id, item.depth, item.childCount])).toEqual([
      ["parent", 0, 1],
      ["child", 1, 0],
      ["other", 0, 0],
    ]);
    const byId = (row: { id: string }, query: string) => row.id.includes(query);
    expect(visibleRunTree(rows, new Set(), "child", byId).map((item) => item.row.id)).toEqual(["parent", "child"]);
    const onlyChild = (row: { id: string }) => row.id === "child";
    expect(visibleRunTree(rows, new Set(), "", always, onlyChild).map((item) => [item.row.id, item.childCount])).toEqual([
      ["parent", 0],
      ["child", 0],
    ]);
    const onlyParent = (row: { id: string }) => row.id !== "child";
    expect(visibleRunTree(rows, new Set(["parent"]), "", always, onlyParent).map((item) => [item.row.id, item.childCount])).toEqual([
      ["parent", 0],
      ["other", 0],
    ]);
  });

  it("counts warnings and errors on parent runs", () => {
    expect(runNoticeCounts([
      { status: "succeeded", alerts: [{ level: "warning" }] },
      { status: "succeeded", alerts: [{ level: "warning" }] },
      { status: "failed", alerts: [{ level: "error" }] },
      { owner_run_id: "parent", status: "succeeded", alerts: [{ level: "warning" }] },
      { status: "cancelled", alerts: [] },
    ])).toEqual({ warnings: 2, errors: 1 });
  });

  it("keeps the queue sentence out of the timeline", () => {
    expect(queueLine("queued", 3)).toBe("排队中，前面还有 3 个");
    expect(queueLine("queued", 0)).toBe("排队中");
    expect(queueLine("running", 2)).toBeNull();
    expect(holdingLine("queued", 0, false, false)).toBe("排队中");
    expect(holdingLine("running", null, false, false)).toBe("正在处理");
    expect(holdingLine("running", null, false, true)).toBe("正在撰写回复");
    expect(holdingLine("waiting_for_tasks", null, false, false)).toBe("正在执行任务");
    expect(holdingLine("running", null, true, false)).toBeNull();
  });

  it("reads a run trace as the step list", () => {
    expect(stepsFromTrace([
      { id: "step_b", name: "echo", status: "succeeded", step_index: 2 },
      { id: "step_a", name: "model", status: "running", step_index: 1 },
      { id: "step_c", name: "", status: "failed", step_index: 3 },
      { id: "step_d", name: "send_email", status: "failed", step_index: 4 },
    ])).toEqual([
      { id: "step_a", title: "model", detail: "", state: "running" },
      { id: "step_b", title: "echo", detail: "", state: "done" },
      { id: "step_d", title: "send_email", detail: "失败", state: "failed" },
    ]);
    expect(stepsFromTrace([{
      id: "step_plan",
      name: "model",
      status: "succeeded",
      step_index: 1,
      input_json: { status_id: "plan", title: "Planning", detail: "正在判断" },
      output_json: { title: "Planning", detail: "直接回答" },
    }])).toEqual([
      { id: "step_plan", title: "Planning", detail: "直接回答", state: "done" },
    ]);
    expect(stepsFromTrace(null)).toEqual([]);
  });
});

function fact(metric: string, sku: string, value: number, period: string) {
  return {
    fact_type: "sales",
    metric_key: metric,
    numeric_value: value,
    currency: "USD",
    period_start: period,
    sku,
    entity: sku,
    channel: null,
  };
}
