/** 把公开事件收成一棵时间线。输入必须是这次回复的全量事件，不能增量补丁。 */

export type ActivityStatus = "running" | "done" | "failed";

export type ActivityPayload = {
  span_id?: string;
  parent_span_id?: string | null;
  run_id?: string;
  kind?: string;
  status?: string;
  label?: string;
  noun?: string;
  ts?: number;
};

export type TimelineNode = {
  id: string;
  label: string;
  noun: string;
  kind: string;
  status: ActivityStatus;
  startedAt: number | null;
  endedAt: number | null;
  runId: string | null;
  children: TimelineNode[];
  /** 合并行。展开后 children 是被合并的原始 span。 */
  merged: boolean;
  count: number;
};

export type Timeline = {
  nodes: TimelineNode[];
  /** 仍在进行的那一行；都结束了就用最后一行。 */
  current: string;
  taskCount: number;
  startedAt: number | null;
  endedAt: number | null;
  running: boolean;
};

export const EMPTY_TIMELINE: Timeline = {
  nodes: [],
  current: "",
  taskCount: 0,
  startedAt: null,
  endedAt: null,
  running: false,
};

type ActivityEvent = {
  sequence?: unknown;
  event_type?: unknown;
  payload_json?: unknown;
};

type Span = {
  id: string;
  parentId: string | null;
  runId: string | null;
  kind: string;
  status: ActivityStatus;
  label: string;
  noun: string;
  reason: string;
  startedAt: number;
  endedAt: number | null;
  seq: number;
  legacy: boolean;
};

const LEGACY_EVENTS = new Set([
  "run.failed",
  "run.cancelled",
  "run.waiting_for_user",
  "tool.manual_review",
]);

const TERMINAL_EVENTS = new Set(["run.completed", "run.failed", "run.cancelled"]);

const KIND_ICONS: Record<string, string> = {
  plan: "account_tree",
  think: "psychology",
  query: "database",
  search: "travel_explore",
  write: "edit_note",
  check: "fact_check",
  fix: "build",
  tool: "construction",
  wait: "hourglass_empty",
  retry: "refresh",
};

export function kindIcon(kind: string): string {
  return KIND_ICONS[kind] ?? "radio_button_unchecked";
}

export function formatDuration(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (minutes <= 0) return `${seconds} 秒`;
  if (rest === 0) return `${minutes} 分`;
  return `${minutes} 分 ${rest} 秒`;
}

export function elapsedMs(timeline: Timeline, now: number): number | null {
  if (timeline.startedAt == null) return null;
  const end = timeline.running ? now : (timeline.endedAt ?? timeline.startedAt);
  return Math.max(0, end - timeline.startedAt);
}

/** 收起时的那一行。排队文案来自 run，不进树。 */
export function timelineSummary(timeline: Timeline, now: number, queue?: string | null): string {
  if (queue) return queue;
  if (!timeline.nodes.length) return "";
  const parts = [timeline.current];
  if (timeline.taskCount > 0) parts.push(`${timeline.taskCount} 个任务`);
  const elapsed = elapsedMs(timeline, now);
  if (elapsed != null) parts.push(formatDuration(elapsed));
  return parts.filter(Boolean).join(" · ");
}

export function hasTimeline(timeline: Timeline | null | undefined): boolean {
  return Boolean(timeline && timeline.nodes.length > 0);
}

export function buildTimeline(
  raw: unknown,
  options: { status?: string | null; now?: number } = {},
): Timeline {
  const events = normalize(raw);
  const spans = new Map<string, Span>();
  let terminal: "succeeded" | "failed" | "cancelled" | null = null;
  for (const event of events) {
    const payload = record(event.payload_json);
    const activity = record(payload.activity);
    if (text(activity.span_id) && text(activity.label)) {
      const span = upsert(spans, event.sequence, activity);
      if (span && (event.event_type === "run.retry_scheduled" || event.event_type === "run.requeued_by_sweeper")) {
        closeRunning(spans, span.runId, span.endedAt ?? span.startedAt, "done");
      }
    } else if (LEGACY_EVENTS.has(event.event_type)) {
      const label = text(payload.display);
      if (label) spans.set(`legacy:${event.sequence}`, legacySpan(event.sequence, event.event_type, label));
    }
    if (TERMINAL_EVENTS.has(event.event_type)) terminal = terminalKind(event.event_type);
  }
  const fromStatus = terminalKind(options.status ?? "");
  if (fromStatus) terminal = fromStatus;
  if (terminal) closeRunning(spans, null, options.now ?? lastStamp(spans), terminal === "failed" ? "done" : "done");

  const byParent = new Map<string | null, Span[]>();
  const ids = new Set(spans.keys());
  for (const span of spans.values()) {
    const parent = span.parentId && ids.has(span.parentId) && span.parentId !== span.id ? span.parentId : null;
    const list = byParent.get(parent) ?? [];
    list.push(span);
    byParent.set(parent, list);
  }
  const nodes = mergeLevel(byParent.get(null) ?? [], byParent);
  return summarize(nodes, spans);
}

function normalize(raw: unknown): { sequence: number; event_type: string; payload_json: Record<string, unknown> }[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<number>();
  const rows: { sequence: number; event_type: string; payload_json: Record<string, unknown> }[] = [];
  for (const item of raw as ActivityEvent[]) {
    if (!item || typeof item !== "object") continue;
    const sequence = Number(item.sequence);
    if (!Number.isInteger(sequence) || sequence <= 0 || seen.has(sequence)) continue;
    seen.add(sequence);
    rows.push({
      sequence,
      event_type: typeof item.event_type === "string" ? item.event_type : "",
      payload_json: record(item.payload_json),
    });
  }
  rows.sort((left, right) => left.sequence - right.sequence);
  return rows;
}

function upsert(spans: Map<string, Span>, sequence: number, activity: Record<string, unknown>): Span | null {
  const id = text(activity.span_id);
  const status = asStatus(activity.status);
  const rawLabel = text(activity.label);
  const noun = text(activity.noun) ?? rawLabel ?? "";
  const label = rawLabel ? shownLabel(rawLabel, noun, status) : "";
  if (!id || !label) return null;
  const ts = typeof activity.ts === "number" && Number.isFinite(activity.ts) ? activity.ts : sequence;
  const parent = text(activity.parent_span_id);
  const existing = spans.get(id);
  if (!existing) {
    const created: Span = {
      id,
      parentId: parent && parent !== id ? parent : null,
      runId: text(activity.run_id),
      kind: text(activity.kind) ?? "tool",
      status,
      label,
      noun,
      reason: status === "failed" ? failureReason(label) : "",
      startedAt: ts,
      endedAt: status === "running" ? null : ts,
      seq: sequence,
      legacy: false,
    };
    spans.set(id, created);
    return created;
  }
  existing.status = status;
  existing.label = label;
  existing.noun = noun;
  existing.kind = text(activity.kind) ?? existing.kind;
  if (status === "failed") existing.reason = failureReason(label);
  if (parent && parent !== id) existing.parentId = parent;
  const runId = text(activity.run_id);
  if (runId) existing.runId = runId;
  if (ts < existing.startedAt) existing.startedAt = ts;
  if (status !== "running") existing.endedAt = Math.max(existing.endedAt ?? ts, ts);
  return existing;
}

function legacySpan(sequence: number, eventType: string, label: string): Span {
  const failed = eventType === "run.failed";
  const waiting = eventType === "run.waiting_for_user" || eventType === "tool.manual_review";
  return {
    id: `legacy:${sequence}`,
    parentId: null,
    runId: null,
    kind: waiting ? "wait" : "tool",
    status: failed ? "failed" : waiting ? "running" : "done",
    label,
    noun: label,
    reason: failed ? failureReason(label) : eventType,
    startedAt: sequence,
    endedAt: waiting ? null : sequence,
    seq: sequence,
    legacy: true,
  };
}

function closeRunning(
  spans: Map<string, Span>,
  runId: string | null,
  at: number,
  status: ActivityStatus,
): void {
  for (const span of spans.values()) {
    if (span.status !== "running") continue;
    if (runId != null && span.runId !== runId) continue;
    span.status = status;
    span.endedAt = span.endedAt ?? at;
  }
}

function mergeLevel(spans: Span[], byParent: Map<string | null, Span[]>): TimelineNode[] {
  const sorted = [...spans].sort((left, right) => left.startedAt - right.startedAt || left.seq - right.seq);
  const groups = new Map<string, Span[]>();
  for (const span of sorted) {
    if (span.status !== "failed") continue;
    const key = `${span.noun}\0${span.reason}`;
    const list = groups.get(key) ?? [];
    list.push(span);
    groups.set(key, list);
  }
  const placed = new Set<string>();
  const row: Array<Span | Span[]> = [];
  for (const span of sorted) {
    if (span.status === "failed") {
      const key = `${span.noun}\0${span.reason}`;
      const group = groups.get(key) ?? [span];
      if (group.length > 1) {
        if (placed.has(span.id)) continue;
        row.push(group);
        for (const item of group) placed.add(item.id);
      } else {
        row.push(span);
      }
      continue;
    }
    row.push(span);
  }
  const nodes: TimelineNode[] = [];
  let index = 0;
  while (index < row.length) {
    const item = row[index];
    if (Array.isArray(item)) {
      nodes.push(mergeFailed(item, byParent));
      index += 1;
      continue;
    }
    if (item.status === "done" && item.noun) {
      const batch = [item];
      let next = index + 1;
      while (next < row.length) {
        const candidate = row[next];
        if (Array.isArray(candidate) || candidate.status !== "done" || candidate.noun !== item.noun) break;
        batch.push(candidate);
        next += 1;
      }
      nodes.push(batch.length > 1 ? mergeDone(batch, byParent) : toNode(item, byParent));
      index = next;
      continue;
    }
    nodes.push(toNode(item, byParent));
    index += 1;
  }
  return nodes;
}

function toNode(span: Span, byParent: Map<string | null, Span[]>): TimelineNode {
  return {
    id: span.id,
    label: span.label,
    noun: span.noun,
    kind: span.kind,
    status: span.status,
    startedAt: span.startedAt,
    endedAt: span.endedAt,
    runId: span.runId,
    children: mergeLevel(byParent.get(span.id) ?? [], byParent),
    merged: false,
    count: 1,
  };
}

function mergeFailed(group: Span[], byParent: Map<string | null, Span[]>): TimelineNode {
  const first = group[0];
  const stamp = group.reduce((max, span) => Math.max(max, span.endedAt ?? span.startedAt), first.startedAt);
  return {
    id: `fail:${first.noun}:${first.reason}:${first.id}`,
    label: `${first.label} ×${group.length}`,
    noun: first.noun,
    kind: first.kind,
    status: "failed",
    startedAt: first.startedAt,
    endedAt: stamp,
    runId: first.runId,
    children: group.map((span) => toNode(span, byParent)),
    merged: true,
    count: group.length,
  };
}

function mergeDone(group: Span[], byParent: Map<string | null, Span[]>): TimelineNode {
  const first = group[0];
  const stamp = group.reduce((max, span) => Math.max(max, span.endedAt ?? span.startedAt), first.startedAt);
  return {
    id: `ok:${first.noun}:${first.id}`,
    label: `${first.noun} ×${group.length}`,
    noun: first.noun,
    kind: first.kind,
    status: "done",
    startedAt: first.startedAt,
    endedAt: stamp,
    runId: first.runId,
    children: group.map((span) => toNode(span, byParent)),
    merged: true,
    count: group.length,
  };
}

function summarize(nodes: TimelineNode[], spans: Map<string, Span>): Timeline {
  let taskCount = 0;
  let startedAt: number | null = null;
  let endedAt: number | null = null;
  let running = false;
  let current = "";
  let currentAt = -1;
  for (const span of spans.values()) {
    if (!span.legacy && span.kind !== "retry") taskCount += 1;
    if (startedAt == null || span.startedAt < startedAt) startedAt = span.startedAt;
    const end = span.endedAt ?? span.startedAt;
    if (endedAt == null || end > endedAt) endedAt = end;
    if (span.status === "running" && span.startedAt >= currentAt) {
      running = true;
      current = span.label;
      currentAt = span.startedAt;
    }
  }
  if (!current) current = nodes.length ? nodes[nodes.length - 1].label : "";
  return { nodes, current, taskCount, startedAt, endedAt: running ? null : endedAt, running };
}

/** 采购单这一步只起草。已经写下的「下达 / 下单」标题改回注册表说法。 */
function shownLabel(label: string, noun: string, status: ActivityStatus): string {
  if (noun !== "起草采购单" || !/下达|下单|入库|提交/.test(label)) return label;
  if (status === "running") return "正在起草采购单";
  if (status === "failed") return label;
  return "已起草采购单";
}

function failureReason(label: string): string {
  const match = /未成功（([^）]*)）/.exec(label);
  return match?.[1] ?? "";
}

function asStatus(value: unknown): ActivityStatus {
  if (value === "running" || value === "failed" || value === "done") return value;
  return "done";
}

function terminalKind(eventType: string): "succeeded" | "failed" | "cancelled" | null {
  if (eventType === "run.completed" || eventType === "succeeded") return "succeeded";
  if (eventType === "run.failed" || eventType === "failed") return "failed";
  if (eventType === "run.cancelled" || eventType === "cancelled") return "cancelled";
  return null;
}

function lastStamp(spans: Map<string, Span>): number {
  let stamp = 0;
  for (const span of spans.values()) stamp = Math.max(stamp, span.endedAt ?? span.startedAt);
  return stamp;
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return value as Record<string, unknown>;
}

function text(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed || null;
}
