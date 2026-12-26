import { describe, expect, it } from "vitest";

import { reportChartPaintKey } from "./ui";

describe("report chart paint key", () => {
  const option = { series: [{ type: "line", data: [1, 2, 3] }] };

  it("stays the same when a parent rerender rebuilds the chart object", () => {
    const first = { id: "chart_001", title: "采购趋势", subtitle: "", option };
    const again = { id: "chart_001", title: "采购趋势", subtitle: "新副标题", option: { ...option } };
    expect(reportChartPaintKey(again)).toBe(reportChartPaintKey(first));
  });

  it("changes when the plotted numbers change", () => {
    const first = { id: "chart_001", title: "采购趋势", subtitle: "", option };
    const next = {
      id: "chart_001",
      title: "采购趋势",
      subtitle: "",
      option: { series: [{ type: "line", data: [1, 2, 9] }] },
    };
    expect(reportChartPaintKey(next)).not.toBe(reportChartPaintKey(first));
  });
});
