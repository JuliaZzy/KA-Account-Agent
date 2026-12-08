/** 开发者瀑布图的纯布局。时间轴不改 span 本身。 */

export type SpanStatus = "running" | "ok" | "error";

export type Span = {
  id: string;
  parentId: string | null;
  depth: number;
  runId: string;
  kind: string;
  name: string;
  label?: string | null;
  status: SpanStatus;
  rawStatus: string;
  startedAt: string;
  endedAt: string | null;
  durationMs: number | null;
  approx: boolean;
  errorCode: string | null;
  attrs: Record<string, unknown>;
  hasDetail: boolean;
};

export type TimelineBody = {
  rootRunId: string;
  requestedRunId: string;
  serverNow: string;
  truncated: boolean;
  summary: {
    runCount: number;
    spanCount: number;
    errorCount: number;
    durationMs: number | null;
  };
  spans: Span[];
};

export type SpanDetail = {
  spanId: string;
  runId: string;
  kind: string;
  detail: Record<string, unknown>;
  truncated: boolean;
  bytes: number;
};

export type WaterfallBar = {
  id: string;
  offsetPct: number;
  widthPct: number;
  running: boolean;
  skew: boolean;
};

export type WaterfallTick = {
  offsetPct: number;
  label: string;
};

export type Waterfall = {
  bars: WaterfallBar[];
  ticks: WaterfallTick[];
  origin: number;
  horizon: number;
};

export type SpanFilter = {
  failedOnly?: boolean;
  slowest?: number;
  collapseChildren?: boolean;
};

function stamp(value: string | null | undefined): number | null {
  if (!value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 把负偏移钳到 0，并给过短的条留出最小宽度。 */
export function clampBar(offsetPct: number, widthPct: number): { offsetPct: number; widthPct: number } {
  const offset = Math.max(0, offsetPct);
  const width = Math.max(0.4, widthPct);
  const room = Math.max(0.4, 100 - offset);
  return { offsetPct: Math.min(offset, 99.6), widthPct: Math.min(width, room) };
}

export function layoutWaterfall(spans: Span[], serverNow: string, focusId?: string): Waterfall {
  const now = stamp(serverNow) ?? 0;
  const visible = focusId ? subtree(spans, focusId) : spans;
  let origin = Number.POSITIVE_INFINITY;
  let horizon = Number.NEGATIVE_INFINITY;
  for (const span of visible) {
    const start = stamp(span.startedAt) ?? now;
    const end = stamp(span.endedAt) ?? now;
    origin = Math.min(origin, start);
    horizon = Math.max(horizon, end, start);
  }
  if (!Number.isFinite(origin) || !Number.isFinite(horizon) || horizon <= origin) {
    origin = now;
    horizon = now + 1;
  }
  const spanMs = horizon - origin;
  const byId = new Map(spans.map((span) => [span.id, span]));
  const bars = visible.map((span) => {
    const start = stamp(span.startedAt) ?? origin;
    const running = span.endedAt == null;
    const end = running ? Math.max(now, start) : (stamp(span.endedAt) ?? start);
    const rawOffset = ((Math.max(start, origin) - origin) / spanMs) * 100;
    const rawWidth = ((Math.max(end, start) - Math.max(start, origin)) / spanMs) * 100;
    const placed = clampBar(rawOffset, rawWidth);
    const parent = span.parentId ? byId.get(span.parentId) : undefined;
    const parentStart = parent ? stamp(parent.startedAt) : null;
    return {
      id: span.id,
      offsetPct: placed.offsetPct,
      widthPct: placed.widthPct,
      running,
      skew: parentStart != null && start < parentStart - 50,
    };
  });
  return { bars, ticks: ticks(origin, horizon), origin, horizon };
}

export function filterSpans(spans: Span[], options: SpanFilter): Span[] {
  const byId = new Map(spans.map((span) => [span.id, span]));
  let hit = new Set(spans.map((span) => span.id));
  if (options.failedOnly) {
    hit = withAncestors(spans.filter((span) => span.status === "error").map((span) => span.id), byId);
  }
  if (options.slowest != null && options.slowest >= 0) {
    const ranked = spans
      .filter((span) => span.kind === "model" || span.kind === "tool")
      .filter((span) => hit.has(span.id))
      .sort((left, right) => (right.durationMs ?? 0) - (left.durationMs ?? 0) || left.id.localeCompare(right.id));
    hit = withAncestors(ranked.slice(0, options.slowest).map((span) => span.id), byId);
  }
  if (options.collapseChildren) {
    const hidden = new Set<string>();
    for (const span of spans) {
      if (span.kind === "run" && span.depth > 0) {
        for (const child of subtree(spans, span.id)) {
          if (child.id !== span.id) hidden.add(child.id);
        }
      }
    }
    hit = new Set([...hit].filter((id) => !hidden.has(id)));
    hit = withAncestors([...hit], byId);
  }
  return spans.filter((span) => hit.has(span.id));
}

/** 展开到第 2 层，失败 span 的祖先也展开。 */
export function defaultExpanded(spans: Span[]): Set<string> {
  const byId = new Map(spans.map((span) => [span.id, span]));
  const open = new Set<string>();
  for (const span of spans) {
    if (span.depth < 2) open.add(span.id);
  }
  for (const span of spans) {
    if (span.status !== "error") continue;
    let parent = span.parentId;
    while (parent) {
      open.add(parent);
      parent = byId.get(parent)?.parentId ?? null;
    }
  }
  return open;
}

function subtree(spans: Span[], rootId: string): Span[] {
  const children = new Map<string, Span[]>();
  for (const span of spans) {
    const key = span.parentId ?? "";
    const list = children.get(key) ?? [];
    list.push(span);
    children.set(key, list);
  }
  const keep = new Set<string>();
  const walk = (id: string) => {
    if (keep.has(id)) return;
    keep.add(id);
    for (const child of children.get(id) ?? []) walk(child.id);
  };
  if (spans.some((span) => span.id === rootId)) walk(rootId);
  return spans.filter((span) => keep.has(span.id));
}

function withAncestors(ids: string[], byId: Map<string, Span>): Set<string> {
  const hit = new Set<string>();
  for (const id of ids) {
    let current: string | null = id;
    while (current) {
      if (hit.has(current)) break;
      hit.add(current);
      current = byId.get(current)?.parentId ?? null;
    }
  }
  return hit;
}

function ticks(origin: number, horizon: number): WaterfallTick[] {
  const span = Math.max(1, horizon - origin);
  const step = niceStep(span);
  const unit = tickUnit(span);
  const first = Math.ceil(origin / step) * step;
  const marks: WaterfallTick[] = [];
  for (let at = first; at <= horizon + step * 0.001; at += step) {
    const offset = at - origin;
    marks.push({
      offsetPct: (offset / span) * 100,
      label: formatTick(offset, unit),
    });
    if (marks.length > 8) break;
  }
  return marks;
}

function niceStep(span: number): number {
  const rough = span / 6;
  if (rough <= 0) return 1;
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  for (const multiplier of [1, 2, 5, 10]) {
    const step = multiplier * magnitude;
    if (span / step <= 7) return step;
  }
  return 10 * magnitude;
}

function tickUnit(span: number): { div: number; suffix: string } {
  if (span >= 120_000) return { div: 60_000, suffix: "min" };
  if (span >= 2_000) return { div: 1_000, suffix: "s" };
  return { div: 1, suffix: "ms" };
}

function formatTick(offset: number, unit: { div: number; suffix: string }): string {
  const value = offset / unit.div;
  const shown = unit.div === 1 ? Math.round(value) : Math.round(value * 10) / 10;
  return `${shown}${unit.suffix}`;
}
