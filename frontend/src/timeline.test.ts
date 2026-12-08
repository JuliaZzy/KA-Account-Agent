import { describe, expect, it } from "vitest";

import {
  clampBar,
  defaultExpanded,
  filterSpans,
  layoutWaterfall,
  type Span,
} from "./timeline";

function span(partial: Partial<Span> & Pick<Span, "id">): Span {
  return {
    parentId: null,
    depth: 0,
    runId: "run",
    kind: "run",
    name: partial.id,
    status: "ok",
    rawStatus: "succeeded",
    startedAt: "2026-12-03T07:40:00.000Z",
    endedAt: "2026-12-03T07:40:10.000Z",
    durationMs: 10_000,
    approx: false,
    errorCode: null,
    attrs: {},
    hasDetail: true,
    ...partial,
  };
}

const NOW = "2026-12-03T07:40:20.000Z";

describe("layoutWaterfall", () => {
  it("places a span by its share of the axis and keeps a minimum width", () => {
    const bars = layoutWaterfall([
      span({ id: "long", startedAt: "2026-12-03T07:40:00.000Z", endedAt: "2026-12-03T07:40:10.000Z" }),
      span({ id: "tiny", startedAt: "2026-12-03T07:40:10.000Z", endedAt: "2026-12-03T07:40:10.001Z" }),
    ], NOW);
    const tiny = bars.bars.find((bar) => bar.id === "tiny");
    expect(tiny?.widthPct).toBeGreaterThanOrEqual(0.4);
    expect(bars.bars.every((bar) => bar.offsetPct >= 0)).toBe(true);
    expect(bars.ticks.length).toBeGreaterThan(0);
  });

  it("clamps a negative offset", () => {
    expect(clampBar(-12, 0.1)).toEqual({ offsetPct: 0, widthPct: 0.4 });
  });

  it("extends a running span to serverNow", () => {
    const laid = layoutWaterfall([
      span({
        id: "live",
        startedAt: "2026-12-03T07:40:00.000Z",
        endedAt: null,
        status: "running",
      }),
    ], NOW);
    expect(laid.bars[0].running).toBe(true);
    expect(laid.horizon).toBe(Date.parse(NOW));
  });

  it("reframes the axis around a focused subtree", () => {
    const whole = layoutWaterfall([
      span({ id: "root", startedAt: "2026-12-03T07:40:00.000Z", endedAt: "2026-12-03T07:42:00.000Z" }),
      span({
        id: "child",
        parentId: "root",
        depth: 1,
        startedAt: "2026-12-03T07:41:00.000Z",
        endedAt: "2026-12-03T07:41:10.000Z",
      }),
    ], NOW);
    const focused = layoutWaterfall([
      span({ id: "root", startedAt: "2026-12-03T07:40:00.000Z", endedAt: "2026-12-03T07:42:00.000Z" }),
      span({
        id: "child",
        parentId: "root",
        depth: 1,
        startedAt: "2026-12-03T07:41:00.000Z",
        endedAt: "2026-12-03T07:41:10.000Z",
      }),
    ], NOW, "child");
    expect(focused.bars.map((bar) => bar.id)).toEqual(["child"]);
    expect(focused.horizon - focused.origin).toBeLessThan(whole.horizon - whole.origin);
  });

  it("marks a child that starts before its parent", () => {
    const laid = layoutWaterfall([
      span({ id: "root", startedAt: "2026-12-03T07:40:10.000Z", endedAt: "2026-12-03T07:40:20.000Z" }),
      span({
        id: "early",
        parentId: "root",
        startedAt: "2026-12-03T07:40:00.000Z",
        endedAt: "2026-12-03T07:40:05.000Z",
      }),
    ], NOW);
    expect(laid.bars.find((bar) => bar.id === "early")?.skew).toBe(true);
  });
});

describe("filterSpans", () => {
  const spans = [
    span({ id: "root" }),
    span({ id: "child", parentId: "root", depth: 1, kind: "run" }),
    span({ id: "tool", parentId: "child", depth: 2, kind: "tool", status: "error", durationMs: 5 }),
    span({ id: "model", parentId: "root", depth: 1, kind: "model", durationMs: 50 }),
  ];

  it("keeps ancestors of a failed span", () => {
    const ids = filterSpans(spans, { failedOnly: true }).map((item) => item.id);
    expect(ids).toEqual(["root", "child", "tool"]);
  });

  it("keeps the child run but hides its subtree when collapsing", () => {
    const ids = filterSpans(spans, { collapseChildren: true }).map((item) => item.id);
    expect(ids).toContain("child");
    expect(ids).not.toContain("tool");
  });
});

describe("defaultExpanded", () => {
  it("opens the first two levels and the ancestors of a failure", () => {
    const open = defaultExpanded([
      span({ id: "root", depth: 0 }),
      span({ id: "mid", parentId: "root", depth: 1 }),
      span({ id: "deep", parentId: "mid", depth: 2, status: "error" }),
      span({ id: "other", parentId: "mid", depth: 2 }),
    ]);
    expect(open.has("root")).toBe(true);
    expect(open.has("mid")).toBe(true);
    expect(open.has("deep")).toBe(false);
  });
});
