type Loose = Record<string, unknown>;

const SCALE = 2 / 3;
const MIN_OUTER = 80;
const LABEL_PAD = 28;
const LABEL_EDGE = 72;
const LEGEND_GAP = 16;
const LEGEND_ROW = 22;
const MIN_SPAN = Math.round((MIN_OUTER * 2 + 8) / SCALE);

function objects(value: unknown): Loose[] {
  if (Array.isArray(value)) return value.filter((item): item is Loose => Boolean(item) && typeof item === "object");
  if (value && typeof value === "object") return [value as Loose];
  return [];
}

function labelWidth(text: string): number {
  let width = 28;
  for (const ch of text) width += ch.charCodeAt(0) > 255 ? 13 : 7;
  return width;
}

function pieSeries(option: Loose): Loose[] {
  return objects(option.series).filter((item) => item.type === "pie");
}

function pieNames(option: Loose, series: Loose[]): string[] {
  const listed = objects(option.legend)[0]?.data;
  if (Array.isArray(listed) && listed.length) {
    return listed.flatMap((item) => {
      const name = typeof item === "string" ? item : String((item as Loose)?.name ?? "");
      return name ? [name] : [];
    });
  }
  const names: string[] = [];
  for (const item of series) {
    if (!Array.isArray(item.data)) continue;
    for (const point of item.data) {
      const name = point && typeof point === "object" ? String((point as Loose).name ?? "") : "";
      if (name && !names.includes(name)) names.push(name);
    }
  }
  return names;
}

function legendRest(raw: unknown): Loose {
  const item = objects(raw)[0] ?? {};
  const { left: _left, right: _right, top: _top, bottom: _bottom, orient: _orient, width: _width, height: _height, type: _type, ...rest } = item;
  return rest;
}

function radiusOf(original: unknown, outer: number): number | [number, number] {
  if (Array.isArray(original) && original.length === 2) {
    const inner = Number(original[0]);
    const out = Number(original[1]);
    const ratio = out > inner && inner > 0 && out <= 100 ? inner / out : 0.62;
    return [Math.round(outer * ratio), Math.round(outer)];
  }
  return Math.round(outer);
}

function legendNeed(option: Loose, series: Loose[]): number {
  const names = pieNames(option, series);
  return Math.max(120, ...names.map(labelWidth), 0);
}

function legendBlock(option: Loose, series: Loose[]): number {
  return Math.max(1, pieNames(option, series).length) * LEGEND_ROW + 16;
}

function fitsBeside(width: number, needed: number): boolean {
  return width - needed - LABEL_EDGE - LEGEND_GAP >= MIN_SPAN;
}

function outerRadius(span: number): number {
  const full = Math.max(0, span / 2 - 4);
  return Math.max(MIN_OUTER, Math.round(full * SCALE));
}

function plotFor(outer: number): number {
  return outer * 2 + LABEL_PAD * 2;
}

/**
 * 饼图要占的画布高度。环比铺满时小三分之一，图例放不下就加高画布。
 * 不是饼图时返回 null，沿用原来的比例。
 */
export function pieFrame(option: Loose, width: number): number | null {
  const series = pieSeries(option);
  if (!series.length || width < 40) return null;
  const needed = legendNeed(option, series);
  if (fitsBeside(width, needed)) {
    const span = width - LABEL_PAD - needed - LEGEND_GAP;
    return plotFor(outerRadius(span));
  }
  const span = Math.max(40, width - LABEL_EDGE * 2);
  return plotFor(outerRadius(span)) + legendBlock(option, series);
}

/**
 * 宽得下就左图右例，窄了就把图例放到图下面。环取铺满尺寸的三分之二。
 */
export function layoutPie(option: Loose, width: number, height: number): Loose {
  const series = objects(option.series);
  const pies = series.filter((item) => item.type === "pie");
  if (!pies.length || width < 40 || height < 40) return option;
  const needed = legendNeed(option, pies);
  const side = fitsBeside(width, needed);
  const rows = legendBlock(option, pies);
  const legendW = side ? needed : Math.max(0, width - 8);
  const edge = side ? LABEL_PAD : LABEL_EDGE;
  const pieLeft = edge;
  const pieRight = side ? width - legendW - LEGEND_GAP : width - edge;
  const pieW = Math.max(40, pieRight - pieLeft);
  const plot = side ? height : Math.max(plotFor(MIN_OUTER), height - rows);
  const outer = Math.max(MIN_OUTER, Math.min(outerRadius(pieW), plot / 2 - LABEL_PAD));
  const centerX = pieLeft + pieW / 2;
  const centerY = plot / 2;
  const legend = side
    ? { ...legendRest(option.legend), orient: "vertical", left: width - legendW, top: "middle", width: legendW }
    : {
      ...legendRest(option.legend),
      orient: "vertical",
      left: 0,
      top: plot,
      height: Math.max(LEGEND_ROW, height - plot),
      width: legendW,
    };
  return {
    ...option,
    legend,
    series: series.map((item) => (
      item.type === "pie"
        ? { ...item, center: [centerX, centerY], radius: radiusOf(item.radius, outer) }
        : item
    )),
  };
}
