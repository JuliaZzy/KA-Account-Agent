import { describe, expect, it } from "vitest";

import { layoutPie, pieFrame } from "./chart-layout";

const long = "Céréales Extra Pépites Chocolat Noisettes";

function option() {
  return {
    legend: { orient: "vertical", right: 0, top: "middle" },
    series: [{
      type: "pie",
      radius: ["42%", "70%"],
      center: ["50%", "50%"],
      data: [
        { name: "Rice Krispies", value: 25 },
        { name: long, value: 17 },
        { name: "Coco Pops", value: 17 },
      ],
    }],
  };
}

describe("pie legend layout", () => {
  it("puts the legend beside a full-size pie when the panel is wide enough", () => {
    const height = pieFrame(option(), 760)!;
    const laid = layoutPie(option(), 760, height);
    const legend = laid.legend as { orient: string; left: number; top: string };
    const series = laid.series as { center: number[]; radius: number[] }[];
    expect(height).toBeGreaterThanOrEqual(160);
    expect(legend.orient).toBe("vertical");
    expect(legend.top).toBe("middle");
    expect(legend.left).toBeGreaterThan(400);
    expect(series[0].radius[1]).toBeGreaterThanOrEqual(80);
    expect(series[0].radius[1]).toBeLessThan(180);
  });

  it("grows the frame and keeps the pie at two thirds when the legend moves underneath", () => {
    const height = pieFrame(option(), 460)!;
    const laid = layoutPie(option(), 460, height);
    const legend = laid.legend as { top: number; left: number };
    const series = laid.series as { center: number[]; radius: number[] }[];
    const full = (460 - 72 * 2) / 2 - 4;
    expect(legend.left).toBe(0);
    expect(series[0].center[1]).toBeLessThan(legend.top);
    expect(series[0].radius[1]).toBeGreaterThanOrEqual(Math.round(full * 0.6));
    expect(series[0].radius[1]).toBeLessThanOrEqual(Math.round(full * 0.75));
  });

  it("leaves a line chart where the model placed it", () => {
    const line = { series: [{ type: "line", data: [1, 2] }] };
    expect(pieFrame(line, 400)).toBeNull();
    expect(layoutPie(line, 400, 240)).toBe(line);
  });
});
