import { useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";

import { getSpanDetail, getTimeline } from "../api";
import {
  defaultExpanded,
  filterSpans,
  layoutWaterfall,
  type Span,
  type SpanDetail,
  type TimelineBody,
} from "../timeline";

const KIND_ICON: Record<string, string> = {
  run: "account_tree",
  queue: "schedule",
  step: "linear_scale",
  wait: "hourglass_top",
  model: "psychology",
  tool: "build",
};

const POLL_MS = 2000;
const DETAIL_MIN = 240;
const TREE_MIN = 280;
const DETAIL_KEY = "ka_account.timelineDetailWidth";

function savedDetailWidth(): number {
  const saved = Number(localStorage.getItem(DETAIL_KEY));
  return Number.isFinite(saved) && saved >= DETAIL_MIN ? saved : 320;
}

export function RunTimeline({ userId, runId }: { userId: string; runId: string }) {
  const [body, setBody] = useState<TimelineBody | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [failedOnly, setFailedOnly] = useState(false);
  const [slowest, setSlowest] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [focusId, setFocusId] = useState<string | undefined>(undefined);
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<SpanDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [cache, setCache] = useState<Record<string, SpanDetail>>({});
  const detailWidthRef = useRef(320);
  const [detailWidth, setDetailWidth] = useState(() => {
    const width = savedDetailWidth();
    detailWidthRef.current = width;
    return width;
  });

  function resizeDetail(next: number) {
    detailWidthRef.current = next;
    setDetailWidth(next);
    localStorage.setItem(DETAIL_KEY, String(next));
  }

  function startResize(event: ReactPointerEvent<HTMLDivElement>) {
    event.preventDefault();
    const layout = event.currentTarget.parentElement;
    if (!(layout instanceof HTMLElement)) return;
    const startX = event.clientX;
    const startW = detailWidthRef.current;
    const max = Math.max(DETAIL_MIN, layout.clientWidth - TREE_MIN);
    const previousCursor = document.body.style.cursor;
    const previousSelect = document.body.style.userSelect;
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    const move = (ev: PointerEvent) => {
      const next = Math.round(Math.min(max, Math.max(DETAIL_MIN, startW + startX - ev.clientX)));
      detailWidthRef.current = next;
      setDetailWidth(next);
    };
    const stop = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
      document.body.style.cursor = previousCursor;
      document.body.style.userSelect = previousSelect;
      localStorage.setItem(DETAIL_KEY, String(detailWidthRef.current));
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  }

  useEffect(() => {
    let stop = false;
    let timer = 0;
    setBody(null);
    setSelected(null);
    setDetail(null);
    setCache({});
    setFocusId(undefined);

    const load = () => {
      const requested = runId;
      getTimeline(requested, userId)
        .then((next) => {
          if (stop || requested !== runId) return;
          setBody(next);
          setError(null);
          const live = next.spans.some((span) => span.kind === "run" && span.endedAt == null);
          if (live) timer = window.setTimeout(load, POLL_MS);
        })
        .catch((err: Error) => {
          if (!stop && requested === runId) setError(err.message);
        });
    };
    load();
    return () => {
      stop = true;
      window.clearTimeout(timer);
    };
  }, [runId, userId]);

  useEffect(() => {
    if (!body) return;
    setOpen(defaultExpanded(body.spans));
  }, [body?.rootRunId, body?.summary.spanCount]);

  const shown = useMemo(() => {
    if (!body) return [];
    return filterSpans(body.spans, {
      failedOnly,
      slowest: slowest ? 5 : undefined,
      collapseChildren: collapsed,
    });
  }, [body, failedOnly, slowest, collapsed]);

  const visible = useMemo(() => reveal(shown, open), [shown, open]);
  const laid = useMemo(
    () => (body ? layoutWaterfall(visible, body.serverNow, focusId) : null),
    [body, visible, focusId],
  );
  const byId = useMemo(() => new Map(shown.map((span) => [span.id, span])), [shown]);

  useEffect(() => {
    if (!selected || !body) return;
    const span = body.spans.find((item) => item.id === selected);
    if (!span?.hasDetail) {
      setDetail(null);
      return;
    }
    const cached = cache[span.id];
    if (cached) {
      setDetail(cached);
      return;
    }
    let stop = false;
    setDetail(null);
    setDetailError(null);
    getSpanDetail(span.runId, span.id, userId)
      .then((next) => {
        if (stop) return;
        setCache((current) => ({ ...current, [span.id]: next }));
        setDetail(next);
      })
      .catch((err: Error) => {
        if (!stop) setDetailError(err.message);
      });
    return () => {
      stop = true;
    };
  }, [selected, userId, body, cache]);

  function move(delta: number) {
    if (!visible.length) return;
    const index = visible.findIndex((span) => span.id === selected);
    const next = visible[Math.min(visible.length - 1, Math.max(0, (index < 0 ? 0 : index) + delta))];
    setSelected(next.id);
  }

  if (error) return <p className="error">{error}</p>;
  if (!body || !laid) return <p className="muted">加载时间线…</p>;
  const summary = body.summary;
  return (
    <div className="timeline-page">
      <div className="timeline-head">
        <span>总耗时 {formatMs(summary.durationMs)}</span>
        <span>{summary.runCount} 条 run</span>
        <span>{summary.spanCount} 个 span</span>
        <span>{summary.errorCount} 个失败</span>
        {body.truncated && <span className="timeline-note">这棵树超过上限，只显示了一部分</span>}
      </div>
      <div className="timeline-filters">
        <label><input type="checkbox" checked={failedOnly} onChange={(event) => setFailedOnly(event.target.checked)} /> 只看失败</label>
        <label><input type="checkbox" checked={slowest} onChange={(event) => setSlowest(event.target.checked)} /> 最慢 5 条</label>
        <label><input type="checkbox" checked={collapsed} onChange={(event) => setCollapsed(event.target.checked)} /> 折叠子任务</label>
        {focusId && <button type="button" className="btn" onClick={() => setFocusId(undefined)}>退出聚焦</button>}
      </div>
      <div className="timeline-body" style={{ "--timeline-detail": `${detailWidth}px` } as CSSProperties}>
        <div
          className="timeline-tree"
          tabIndex={0}
          onKeyDown={(event) => {
            if (event.key === "ArrowDown") {
              event.preventDefault();
              move(1);
            } else if (event.key === "ArrowUp") {
              event.preventDefault();
              move(-1);
            }
          }}
        >
          <div className="timeline-ruler" aria-hidden="true">
            {laid.ticks.map((tick) => (
              <span key={tick.label + tick.offsetPct} style={{ left: `${tick.offsetPct}%` }}>{tick.label}</span>
            ))}
          </div>
          {visible.map((span) => {
            const bar = laid.bars.find((item) => item.id === span.id);
            const hasChildren = shown.some((item) => item.parentId === span.id);
            return (
              <div
                key={span.id}
                className={`timeline-row ${span.status} ${selected === span.id ? "on" : ""}`}
                style={{ paddingLeft: `${span.depth * 16}px` }}
                onClick={() => setSelected(span.id)}
              >
                <div className="timeline-name">
                  {hasChildren ? (
                    <button
                      type="button"
                      className="timeline-twist"
                      aria-label={open.has(span.id) ? "折叠" : "展开"}
                      onClick={(event) => {
                        event.stopPropagation();
                        setOpen((current) => toggle(current, span.id));
                      }}
                    >
                      {open.has(span.id) ? "▾" : "▸"}
                    </button>
                  ) : <span className="timeline-twist" />}
                  <span className="material-symbols-outlined timeline-kind">{KIND_ICON[span.kind] || "radio_button_unchecked"}</span>
                  <span className="timeline-title">{span.label || span.name}</span>
                  {span.status === "error" && (
                    <span className="timeline-fail">{span.errorCode || "失败"}</span>
                  )}
                  <span className="timeline-dur">{span.durationMs == null ? "进行中" : formatMs(span.durationMs)}</span>
                  {(span.kind === "run" || span.kind === "step") && (
                    <button
                      type="button"
                      className="timeline-focus"
                      onClick={(event) => {
                        event.stopPropagation();
                        setFocusId(span.id);
                      }}
                    >
                      聚焦
                    </button>
                  )}
                </div>
                <div className="timeline-track">
                  {bar && (
                    <span
                      className={`timeline-bar ${span.status} ${span.approx ? "approx" : ""} ${bar.running ? "live" : ""}`}
                      style={{ left: `${bar.offsetPct}%`, width: `${bar.widthPct}%` }}
                      title={bar.skew ? "起点早于父 span" : undefined}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </div>
        <div
          className="timeline-split"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整详情宽度"
          aria-valuemin={DETAIL_MIN}
          aria-valuenow={detailWidth}
          tabIndex={0}
          onPointerDown={startResize}
          onKeyDown={(event) => {
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            const layout = event.currentTarget.parentElement;
            const max = layout instanceof HTMLElement ? Math.max(DETAIL_MIN, layout.clientWidth - TREE_MIN) : 720;
            const delta = event.key === "ArrowLeft" ? 24 : -24;
            resizeDetail(Math.round(Math.min(max, Math.max(DETAIL_MIN, detailWidthRef.current + delta))));
          }}
        />
        <aside className="timeline-detail">
          {selected && <Detail span={byId.get(selected) || body.spans.find((item) => item.id === selected)} detail={detail} error={detailError} />}
          {!selected && <p className="muted">点一条 span 看详情。</p>}
        </aside>
      </div>
    </div>
  );
}

function Detail({
  span,
  detail,
  error,
}: {
  span: Span | undefined;
  detail: SpanDetail | null;
  error: string | null;
}) {
  if (!span) return null;
  const attrs = span.attrs || {};
  return (
    <div>
      <h3>{span.label || span.name}</h3>
      <p className="muted">{span.kind} · {span.status === "error" ? "失败" : span.status === "running" ? "进行中" : "完成"}{span.approx ? " · 时间是估算" : ""}</p>
      {span.kind === "model" && (
        <dl className="run-facts">
          <dt>模型</dt><dd>{String(attrs.model || "—")}</dd>
          <dt>路由</dt><dd>{String(attrs.routeReason || attrs.routeDecision || "—")}</dd>
          <dt>token</dt><dd>{String(attrs.prompt_tokens ?? "—")} / {String(attrs.completion_tokens ?? "—")}</dd>
          <dt>费用</dt><dd>{attrs.costCents == null ? "—" : `${attrs.costCents} 分`}</dd>
          <dt>耗时</dt><dd>{formatMs(span.durationMs)}</dd>
        </dl>
      )}
      {span.kind === "run" && (
        <dl className="run-facts">
          <dt>run_id</dt><dd className="mono">{span.runId}</dd>
          {detail?.detail.traceId != null && (
            <>
              <dt>trace_id</dt>
              <dd className="mono">
                {String(detail.detail.traceId)}
                <button type="button" className="btn" onClick={() => navigator.clipboard.writeText(String(detail.detail.traceId))}>复制</button>
              </dd>
              <dt>owner</dt><dd className="mono">{String(detail.detail.ownerRunId || "—")}</dd>
            </>
          )}
        </dl>
      )}
      {span.errorCode && <p className="timeline-fail">错误码 {span.errorCode}</p>}
      {error && <p className="error">{error}</p>}
      {detail?.truncated && <p className="timeline-note">详情已截断，原始大约 {detail.bytes} 字节</p>}
      {detail && (
        <details>
          <summary>JSON</summary>
          <pre className="timeline-json">{JSON.stringify(detail.detail, null, 2)}</pre>
        </details>
      )}
    </div>
  );
}

function reveal(spans: Span[], open: Set<string>): Span[] {
  const byId = new Map(spans.map((span) => [span.id, span]));
  return spans.filter((span) => {
    let parent = span.parentId;
    while (parent) {
      if (!open.has(parent)) return false;
      parent = byId.get(parent)?.parentId ?? null;
    }
    return true;
  });
}

function toggle(current: Set<string>, id: string): Set<string> {
  const next = new Set(current);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

function formatMs(value: number | null): string {
  if (value == null) return "—";
  if (value < 1000) return `${value} ms`;
  if (value < 60_000) return `${(value / 1000).toFixed(1)} s`;
  return `${Math.floor(value / 60_000)} min`;
}
