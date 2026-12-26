import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import * as echarts from "echarts";

import { layoutPie, pieFrame } from "./chart-layout";
import type { ReportChart } from "./format";

const TONE: Record<string, string> = {
  active: "ok",
  approved: "ok",
  confirmed: "ok",
  submitted: "ok",
  distilled: "ok",
  completed: "ok",
  succeeded: "ok",
  draft: "wait",
  queued: "wait",
  running: "wait",
  waiting_for_tasks: "wait",
  waiting_for_user: "wait",
  uploaded: "wait",
  gathering: "wait",
  confirm: "wait",
  pending_approval: "wait",
  superseded: "mute",
  archived: "mute",
  failed: "bad",
  cancelled: "bad",
};

export function Badge({ status }: { status: string | null | undefined }) {
  return <span className={`badge ${TONE[status || ""] || "info"}`}>{status || "—"}</span>;
}

export function Metrics({ items }: { items: { label: string; value: string; hint?: string }[] }) {
  return (
    <div className="metrics">
      {items.map((item) => (
        <div className="metric" key={item.label} title={item.hint}>
          <div className="metric-label">{item.label}</div>
          <div className="metric-value">{item.value}</div>
        </div>
      ))}
    </div>
  );
}

export function Tabs({
  labels,
  marks,
  value,
  onChange,
}: {
  labels: string[];
  marks?: number[];
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="tabs" role="tablist">
      {labels.map((label, index) => {
        const mark = marks?.[index] ?? 0;
        return (
          <button
            key={label}
            type="button"
            role="tab"
            aria-selected={value === label}
            className={value === label ? "tab on" : "tab"}
            onClick={() => onChange(label)}
          >
            {label}
            {mark > 0 && <span className="tab-fail">{mark}</span>}
          </button>
        );
      })}
    </div>
  );
}

function choiceLabel(value: string): string {
  const text = value || "空";
  return text.length > 48 ? `${text.slice(0, 48)}…` : text;
}

function ColumnSelect({
  label,
  options,
  failed,
  selected,
  onChange,
}: {
  label: string;
  options: string[];
  failed: ReadonlySet<string>;
  selected: string[];
  onChange: (values: string[]) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [present, setPresent] = useState(false);
  const [shown, setShown] = useState(false);
  const [place, setPlace] = useState({ top: 0, left: 0, width: 180, maxHeight: 240 });

  function measure() {
    const rect = root.current?.getBoundingClientRect();
    if (!rect) return;
    const top = rect.bottom + 4;
    setPlace({
      top,
      left: Math.max(8, Math.min(rect.left, window.innerWidth - 220)),
      width: Math.max(rect.width, 180),
      maxHeight: Math.max(96, Math.min(240, window.innerHeight - top - 8)),
    });
  }

  useEffect(() => {
    if (open) {
      setPresent(true);
      let second = 0;
      const first = requestAnimationFrame(() => {
        second = requestAnimationFrame(() => setShown(true));
      });
      return () => {
        cancelAnimationFrame(first);
        cancelAnimationFrame(second);
      };
    }
    setShown(false);
    const timer = window.setTimeout(() => setPresent(false), 180);
    return () => window.clearTimeout(timer);
  }, [open]);

  useEffect(() => {
    if (!present) return;
    function close(event: MouseEvent) {
      const target = event.target as Node;
      if (root.current?.contains(target) || menuRef.current?.contains(target)) return;
      setOpen(false);
    }
    function follow() {
      measure();
    }
    document.addEventListener("mousedown", close);
    window.addEventListener("resize", follow);
    window.addEventListener("scroll", follow, true);
    return () => {
      document.removeEventListener("mousedown", close);
      window.removeEventListener("resize", follow);
      window.removeEventListener("scroll", follow, true);
    };
  }, [present]);

  function toggleOpen() {
    measure();
    setOpen((current) => !current);
  }

  function toggleValue(option: string) {
    onChange(selected.includes(option) ? selected.filter((item) => item !== option) : [...selected, option]);
  }

  const allOn = options.length > 0 && options.every((option) => selected.includes(option));
  const someOn = selected.length > 0 && !allOn;

  return (
    <div className="col-select" ref={root}>
      <button
        type="button"
        className={selected.length ? "col-select-btn on" : "col-select-btn"}
        aria-label={`筛选 ${label}`}
        aria-expanded={open}
        onClick={toggleOpen}
      />
      {present && createPortal(
        <div
          ref={menuRef}
          className={shown ? "col-select-menu open" : "col-select-menu"}
          style={{ top: place.top, left: place.left, minWidth: place.width, maxHeight: place.maxHeight }}
          role="listbox"
          aria-multiselectable="true"
        >
          <label className="opt-all">
            <input
              type="checkbox"
              checked={allOn}
              ref={(node) => {
                if (node) node.indeterminate = someOn;
              }}
              onChange={() => onChange(allOn ? [] : [...options])}
            />
            <span>全选</span>
          </label>
          {options.map((option) => (
            <label key={option || "空"} className={failed.has(option) ? "opt-fail" : undefined}>
              <input
                type="checkbox"
                checked={selected.includes(option)}
                onChange={() => toggleValue(option)}
              />
              <span title={option || "空"}>{choiceLabel(option)}</span>
            </label>
          ))}
        </div>,
        document.body,
      )}
    </div>
  );
}

export function DataTable<T>({
  columns,
  rows,
  filters,
  options,
  failedOptions,
  onFilter,
  rowClass,
}: {
  columns: { key: string; label: string; wrap?: boolean; render?: (row: T) => ReactNode }[];
  rows: T[];
  filters?: Record<string, string[]>;
  options?: Record<string, string[]>;
  failedOptions?: Record<string, string[]>;
  onFilter?: (key: string, values: string[]) => void;
  rowClass?: (row: T) => string | undefined;
}) {
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column.key} className={column.wrap ? "wrap" : ""}>
                <div className="col-head">
                  <span className="col-name">{column.label}</span>
                  {onFilter && (
                    <ColumnSelect
                      label={column.label}
                      options={options?.[column.key] ?? []}
                      failed={new Set(failedOptions?.[column.key] ?? [])}
                      selected={filters?.[column.key] ?? []}
                      onChange={(values) => onFilter(column.key, values)}
                    />
                  )}
                </div>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index} className={rowClass?.(row)}>
              {columns.map((column) => (
                <td key={column.key} className={column.wrap ? "wrap" : ""}>
                  {column.render ? column.render(row) : formatCell((row as Record<string, unknown>)[column.key])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function formatCell(value: unknown): ReactNode {
  if (value == null || value === "") return "—";
  if (Array.isArray(value)) return value.join(", ") || "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function PageHead({ title, caption }: { title: string; caption?: string }) {
  return (
    <header className="page-head">
      <h1>{title}</h1>
      {caption && <p>{caption}</p>}
    </header>
  );
}

function floatingTooltip(option: Record<string, unknown>): echarts.EChartsOption {
  const lift = (tip: unknown) => {
    const base = tip && typeof tip === "object" && !Array.isArray(tip) ? tip as Record<string, unknown> : {};
    const extra = [base.extraCssText, "z-index:40"].filter(Boolean).join(";");
    return { ...base, appendTo: "body", appendToBody: true, confine: false, extraCssText: extra };
  };
  const raw = option.tooltip;
  return { ...option, tooltip: Array.isArray(raw) ? raw.map(lift) : lift(raw) } as echarts.EChartsOption;
}

/** 图的内容指纹。父组件重渲染会换对象，内容没变就不能重画。 */
export function reportChartPaintKey(chart: ReportChart): string {
  return `${chart.id}\0${JSON.stringify(chart.option)}`;
}

export function ReportFigure({ chart, onRemove }: { chart: ReportChart; onRemove?: () => void }) {
  const node = useRef<HTMLDivElement>(null);
  const chartRef = useRef(chart);
  chartRef.current = chart;
  const paintKey = reportChartPaintKey(chart);
  useEffect(() => {
    const el = node.current;
    if (!el) return;
    const view = echarts.init(el);
    const host = el.parentElement ?? el;
    let frame = 0;
    let painted = "";
    let laid = 0;
    let started = false;
    let entrance = true;
    let needsLayout = false;
    const finishEntrance = () => {
      entrance = false;
      if (!needsLayout) return;
      needsLayout = false;
      painted = "";
      paint(host.clientWidth);
    };
    // 入场动画结束前不要再 setOption，否则侧栏展开时的改尺寸会把画线动画掐掉。
    view.on("finished", finishEntrance);
    const paint = (width: number) => {
      const current = chartRef.current;
      const box = Math.round(width);
      if (box < 40) return;
      // Chrome 的滚动条大约 8px。只窄了这么一点就沿用上次宽度，避免高度一缩滚动条消失、宽度弹回。
      const used = laid > 0 && box < laid && laid - box <= 16 ? laid : box;
      const wanted = pieFrame(current.option, used);
      if (wanted == null) {
        if (el.style.height) el.style.height = "";
        if (el.style.aspectRatio) el.style.aspectRatio = "";
      } else {
        // 高度已经写死后还留着 aspect-ratio，Chrome 会按比例反推最小宽度，把气泡撑出屏幕。
        el.style.aspectRatio = "auto";
        const next = `${wanted}px`;
        if (el.style.height !== next) el.style.height = next;
      }
      const height = wanted ?? Math.round(el.clientHeight);
      const key = `${used}x${height}`;
      if (key === painted || height < 40) return;
      painted = key;
      laid = used;
      view.resize({ width: used, height });
      if (started && entrance) {
        needsLayout = true;
        return;
      }
      const option = floatingTooltip(layoutPie(current.option, used, height));
      // 只有第一次画出来才播动画。之后改尺寸只重排，不再重播一遍。
      view.setOption(started ? { ...option, animation: false } : option, { replaceMerge: ["legend", "series"] });
      started = true;
    };
    paint(host.clientWidth);
    const observer = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width ?? 0;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => paint(width));
    });
    observer.observe(host);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      view.off("finished", finishEntrance);
      view.dispose();
    };
  }, [paintKey]);
  return (
    <figure className="chart-block">
      <figcaption className={onRemove ? "chart-caption" : undefined}>
        <span>
          {chart.title}
          {chart.subtitle ? <span className="chart-sub">{chart.subtitle}</span> : null}
        </span>
        {onRemove ? (
          <button type="button" className="chart-remove" aria-label="删除这张图" onClick={onRemove}>
            <span className="material-symbols-outlined" aria-hidden="true">delete</span>
          </button>
        ) : null}
      </figcaption>
      <div className="chart-echarts" ref={node} />
    </figure>
  );
}

export function Bars({ rows }: { rows: { label: string; value: number }[] }) {
  const max = Math.max(1, ...rows.map((row) => row.value));
  return (
    <div className="bars">
      {rows.map((row) => (
        <div className="bar-row" key={row.label}>
          <span>{row.label}</span>
          <div className="bar-track"><div className="bar-fill" style={{ width: `${(row.value / max) * 100}%` }} /></div>
          <span>{row.value.toLocaleString("en-US")}</span>
        </div>
      ))}
    </div>
  );
}
