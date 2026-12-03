import { describe, expect, it } from "vitest";

import {
  buildTimeline,
  timelineSummary,
  type ActivityPayload,
  type TimelineNode,
} from "./activity";

const REPORT = "tool:report_2025";

function act(
  sequence: number,
  eventType: string,
  activity: ActivityPayload,
): { sequence: number; event_type: string; payload_json: { activity: ActivityPayload } } {
  return { sequence, event_type: eventType, payload_json: { activity } };
}

function tool(
  sequence: number,
  id: string,
  status: "running" | "done" | "failed",
  label: string,
  noun: string,
  kind: string,
  parent: string | null,
  ts: number,
): ReturnType<typeof act> {
  const eventType = status === "running" ? "tool.started" : status === "failed" ? "tool.failed" : "tool.completed";
  return act(sequence, eventType, {
    span_id: id,
    parent_span_id: parent,
    run_id: "run-report",
    kind,
    status,
    label,
    noun,
    ts,
  });
}

/** 2026-11-26 样本的派发顺序：查、搜、查、搜、查、搜，然后三连查。三次检索都失败。 */
function reportSample() {
  const events = [
    tool(1, REPORT, "running", "正在生成报告", "生成报告", "tool", null, 1_000),
    tool(2, "tool:q1", "running", "正在查询", "数据查询", "query", REPORT, 2_000),
    tool(3, "tool:s1", "running", "正在联网检索", "联网检索", "search", REPORT, 3_000),
    tool(4, "tool:q2", "running", "正在查询", "数据查询", "query", REPORT, 4_000),
    tool(5, "tool:s2", "running", "正在联网检索", "联网检索", "search", REPORT, 5_000),
    tool(6, "tool:q3", "running", "正在查询", "数据查询", "query", REPORT, 6_000),
    tool(7, "tool:s3", "running", "正在联网检索", "联网检索", "search", REPORT, 7_000),
    tool(8, "tool:q4", "running", "正在查询", "数据查询", "query", REPORT, 8_000),
    tool(9, "tool:q5", "running", "正在查询", "数据查询", "query", REPORT, 9_000),
    tool(10, "tool:q6", "running", "正在查询", "数据查询", "query", REPORT, 10_000),
    tool(11, "tool:q1", "done", "已查询", "数据查询", "query", REPORT, 11_000),
    tool(12, "tool:s2", "failed", "联网检索未成功（服务暂不可用）", "联网检索", "search", REPORT, 12_000),
    tool(13, "tool:s1", "failed", "联网检索未成功（服务暂不可用）", "联网检索", "search", REPORT, 13_000),
    tool(14, "tool:s3", "failed", "联网检索未成功（服务暂不可用）", "联网检索", "search", REPORT, 14_000),
    tool(15, "tool:q2", "done", "已查询", "数据查询", "query", REPORT, 15_000),
    tool(16, "tool:q3", "done", "已查询", "数据查询", "query", REPORT, 16_000),
    tool(17, "tool:q4", "done", "已查询", "数据查询", "query", REPORT, 17_000),
    tool(18, "tool:q5", "done", "已查询", "数据查询", "query", REPORT, 18_000),
    tool(19, "tool:q6", "done", "已查询", "数据查询", "query", REPORT, 19_000),
    tool(20, REPORT, "done", "已生成报告", "生成报告", "tool", null, 20_000),
    { sequence: 21, event_type: "run.completed", payload_json: { display: "回复结束" } },
  ];
  return events;
}

function labels(nodes: TimelineNode[]): string[] {
  return nodes.map((node) => node.label);
}

describe("activity timeline", () => {
  it("hangs the sample queries and searches under the report and merges them", () => {
    const timeline = buildTimeline(reportSample(), { status: "succeeded", now: 21_000 });
    expect(timeline.running).toBe(false);
    expect(labels(timeline.nodes)).toEqual(["已生成报告"]);
    const report = timeline.nodes[0];
    expect(report.id).toBe(REPORT);
    expect(labels(report.children)).toEqual([
      "已查询",
      "联网检索未成功（服务暂不可用） ×3",
      "数据查询 ×5",
    ]);
    const failed = report.children[1];
    expect(failed.status).toBe("failed");
    expect(failed.children.map((node) => node.id)).toEqual(["tool:s1", "tool:s2", "tool:s3"]);
    expect(report.children[2].children.map((node) => node.id)).toEqual([
      "tool:q2", "tool:q3", "tool:q4", "tool:q5", "tool:q6",
    ]);
    expect(timeline.taskCount).toBe(10);
    expect(timelineSummary(timeline, 21_000)).toBe("已生成报告 · 10 个任务 · 19 秒");
  });

  it("keeps code.fix failures and successes on separate rows", () => {
    const events = [1, 2, 3, 4].map((index) => {
      const failed = index % 2 === 1;
      return act(index, failed ? "model.failed" : "model.completed", {
        span_id: `model:c${index}`,
        parent_span_id: null,
        run_id: "run-fix",
        kind: "fix",
        status: failed ? "failed" : "done",
        label: failed ? "修复代码未成功（调用失败）" : "已修复代码",
        noun: "修复代码",
        ts: index * 1000,
      });
    });
    const timeline = buildTimeline(events, { status: "succeeded" });
    expect(labels(timeline.nodes)).toEqual([
      "修复代码未成功（调用失败） ×2",
      "修复代码 ×2",
    ]);
    expect(timeline.nodes[0].children).toHaveLength(2);
    expect(timeline.nodes[1].children).toHaveLength(2);
  });

  it("does not merge successes across a failure or a running span", () => {
    const events = [
      tool(1, "tool:a", "done", "已查询", "数据查询", "query", null, 1),
      tool(2, "tool:b", "running", "正在查询", "数据查询", "query", null, 2),
      tool(3, "tool:c", "done", "已查询", "数据查询", "query", null, 3),
    ];
    expect(labels(buildTimeline(events).nodes)).toEqual(["已查询", "正在查询", "已查询"]);
  });

  it("closes every running span when the run ends, and only the same run on retry", () => {
    const open = act(1, "model.started", {
      span_id: "model:a", parent_span_id: null, run_id: "run-a", kind: "write",
      status: "running", label: "正在撰写月报", noun: "撰写月报", ts: 1,
    });
    const ended = buildTimeline([
      open,
      { sequence: 2, event_type: "run.completed", payload_json: {} },
    ]);
    expect(ended.running).toBe(false);
    expect(ended.nodes[0].status).toBe("done");

    const other = act(2, "model.started", {
      span_id: "model:b", parent_span_id: null, run_id: "run-b", kind: "think",
      status: "running", label: "正在分析数据", noun: "数据分析", ts: 2,
    });
    const retried = buildTimeline([
      open,
      other,
      act(3, "run.retry_scheduled", {
        span_id: "retry:run-a:1", parent_span_id: null, run_id: "run-a", kind: "retry",
        status: "done", label: "模型服务繁忙，约 8 秒后自动重试", noun: "自动重试", ts: 3,
      }),
    ]);
    const byId = new Map(retried.nodes.map((node) => [node.id, node]));
    expect(byId.get("model:a")?.status).toBe("done");
    expect(byId.get("model:b")?.status).toBe("running");
    expect(retried.running).toBe(true);
  });

  it("ignores events without activity except the four legacy lines", () => {
    const timeline = buildTimeline([
      { sequence: 1, event_type: "model.started", payload_json: { display: "正在思考" } },
      { sequence: 2, event_type: "run.started", payload_json: { display: "正在运行" } },
      { sequence: 3, event_type: "tool.failed", payload_json: { display: "authentication HTTP 403 from bocha web-search", tool_name: "web_search" } },
      { sequence: 4, event_type: "run.failed", payload_json: { display: "这次没有完成" } },
      { sequence: 5, event_type: "run.waiting_for_user", payload_json: { display: "等待确认" } },
    ]);
    expect(labels(timeline.nodes)).toEqual(["这次没有完成", "等待确认"]);
    expect(JSON.stringify(timeline)).not.toContain("HTTP");
    expect(JSON.stringify(timeline)).not.toContain("正在思考");
  });

  it("does not show a purchase draft as if the order was placed", () => {
    const timeline = buildTimeline([
      tool(1, "tool:po", "done", "确认并下达采购单", "起草采购单", "tool", null, 1_000),
    ], { status: "succeeded", now: 2_000 });
    expect(labels(timeline.nodes)).toEqual(["已起草采购单"]);
  });

  it("rebuilds the same tree from a reordered or duplicated event list", () => {
    const events = reportSample();
    const once = buildTimeline(events, { status: "succeeded", now: 21_000 });
    const reversed = buildTimeline([...events].reverse(), { status: "succeeded", now: 21_000 });
    const duplicated = buildTimeline([...events, ...events], { status: "succeeded", now: 21_000 });
    const resumed = buildTimeline(
      [...events.slice(10), ...events.slice(0, 10)],
      { status: "succeeded", now: 21_000 },
    );
    expect(reversed).toEqual(once);
    expect(duplicated).toEqual(once);
    expect(resumed).toEqual(once);
  });
});
