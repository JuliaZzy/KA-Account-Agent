import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";

import { api, listRunsPage, RUN_LIST_PAGE } from "../api";
import { DeadLetterActions, type DeadLetter } from "../dead-letters";
import { useDesk } from "../desk";
import { clip, columnChoices, failedChoiceValues, failureReason, isFailedRow, rowMatchesFilters, runNoticeCounts, visibleRunTree } from "../format";
import { RunTimeline } from "./RunTimeline";
import { Badge, DataTable, PageHead, Tabs } from "../ui";

type RunAlert = {
  code: string;
  message: string;
  tool_name: string | null;
  run_id: string;
  step_id?: string | null;
  level?: "warning" | "error";
};

type RunRow = {
  id: string;
  org_id: string;
  user_id: string;
  run_type: string;
  status: string;
  owner_run_id: string | null;
  created_at: string;
  ended_at: string | null;
  input_json: Record<string, unknown> | null;
  error_json?: Record<string, unknown> | null;
  alerts?: RunAlert[];
};

type ListedRun = {
  id: string;
  status: string;
  runType: string;
  sessionId: string;
  sessionName: string;
  taskId: string;
  taskName: string;
  orgName: string;
  userName: string;
  createdAt: string;
  createdLabel: string;
  endedLabel: string;
  ownerRunId: string;
  alerts: RunAlert[];
};

type Trace = {
  run: Record<string, unknown>;
  steps: Record<string, unknown>[];
  events: Record<string, unknown>[];
  model_calls: Record<string, unknown>[];
  tool_calls: Record<string, unknown>[];
  checkpoints: Record<string, unknown>[];
  usage_records: Record<string, unknown>[];
  audit_logs: Record<string, unknown>[];
  outbox: Record<string, unknown>[];
  dead_letters: Record<string, unknown>[];
};

const TAB_META = [
  { label: "agent_runs", rows: (trace: Trace) => [trace.run] },
  { label: "agent_steps", rows: (trace: Trace) => trace.steps },
  { label: "run_events", rows: (trace: Trace) => trace.events },
  { label: "checkpoints", rows: (trace: Trace) => trace.checkpoints },
  { label: "model_calls", rows: (trace: Trace) => trace.model_calls },
  { label: "tool_calls", rows: (trace: Trace) => trace.tool_calls },
  { label: "usage_records", rows: (trace: Trace) => trace.usage_records ?? [] },
  { label: "audit_logs", rows: (trace: Trace) => trace.audit_logs ?? [] },
  { label: "outbox_jobs", rows: (trace: Trace) => trace.outbox },
  { label: "dead_letter_jobs", rows: (trace: Trace) => trace.dead_letters },
] as const;

const COLUMN_ORDER = [
  "id",
  "run_id",
  "sequence",
  "step_index",
  "checkpoint_index",
  "status",
  "event_type",
  "step_type",
  "name",
  "tool_name",
  "model",
  "job_type",
  "created_at",
];

function headers(userId: string): HeadersInit {
  return { "X-User-Id": userId };
}

function textOf(raw: unknown): string {
  return typeof raw === "string" ? raw.trim() : "";
}

function nestedInput(input: Record<string, unknown>): Record<string, unknown> | null {
  const nested = input.input;
  if (!nested || typeof nested !== "object" || Array.isArray(nested)) return null;
  return nested as Record<string, unknown>;
}

function sessionName(input: Record<string, unknown>, titles: Map<string, string>): string {
  const titled = titles.get(textOf(input.session_id));
  if (titled) return titled;
  return textOf(input.provisional_title) || textOf(input.message);
}

function taskName(input: Record<string, unknown>): string {
  const nested = nestedInput(input);
  if (nested) {
    const question = textOf(nested.question) || textOf(nested.query);
    if (question) return question;
    const product = textOf(nested.product_name);
    if (product) return product;
  }
  return textOf(input.name) || textOf(input.tool_name);
}

function stamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function listRun(
  run: RunRow,
  titles: Map<string, string>,
  orgName: string,
  userName: string,
): ListedRun {
  const input = run.input_json ?? {};
  return {
    id: run.id,
    status: run.status,
    runType: run.run_type,
    sessionId: textOf(input.session_id),
    sessionName: sessionName(input, titles),
    taskId: textOf(input.task_id),
    taskName: taskName(input),
    orgName: orgName || run.org_id,
    userName: userName || run.user_id,
    createdAt: run.created_at,
    createdLabel: stamp(run.created_at),
    endedLabel: stamp(run.ended_at),
    ownerRunId: run.owner_run_id ?? "",
    alerts: Array.isArray(run.alerts) ? run.alerts : [],
  };
}

function sortKeys(keys: string[]): string[] {
  const rank = new Map(COLUMN_ORDER.map((key, index) => [key, index]));
  return [...keys].sort((left, right) => {
    const leftRank = rank.get(left) ?? 100;
    const rightRank = rank.get(right) ?? 100;
    if (leftRank !== rightRank) return leftRank - rightRank;
    return left.localeCompare(right);
  });
}

function isJsonColumn(key: string): boolean {
  return key.endsWith("_json") || key === "state_json";
}

function cellValue(value: unknown): ReactNode {
  if (value == null || value === "") return "—";
  if (typeof value === "object") {
    return <pre className="json-cell">{JSON.stringify(value, null, 2)}</pre>;
  }
  return String(value);
}

function tableColumns(rows: Record<string, unknown>[]) {
  const keys = new Set<string>();
  for (const row of rows) {
    for (const key of Object.keys(row)) keys.add(key);
  }
  return sortKeys([...keys]).map((key) => ({
    key,
    label: key,
    wrap: isJsonColumn(key),
    render: (row: Record<string, unknown>) => cellValue(row[key]),
  }));
}

function AlertList({ alerts, onOpen }: { alerts: RunAlert[]; onOpen: (id: string) => void }) {
  if (!alerts.length) return "—";
  return (
    <div className="run-alerts">
      {alerts.map((alert) => (
        <button
          key={`${alert.run_id}:${alert.step_id ?? ""}:${alert.code}:${alert.tool_name ?? ""}`}
          type="button"
          className={alert.level === "error" ? "badge bad" : "badge warn"}
          title={alert.message}
          onClick={() => onOpen(alert.run_id)}
        >
          {alert.message && alert.message !== alert.code ? `${alert.code} · ${alert.message}` : alert.code}
          {alert.tool_name ? ` · ${alert.tool_name}` : ""}
        </button>
      ))}
    </div>
  );
}

const LIST_KEYS = [
  "id", "status", "alerts", "runType", "sessionId", "sessionName", "orgName", "userName", "createdLabel", "endedLabel",
] as const;

function alertFilterText(alerts: RunAlert[]): string {
  if (!alerts.length) return "";
  return alerts.map((alert) => {
    const body = alert.message && alert.message !== alert.code ? `${alert.code} · ${alert.message}` : alert.code;
    return alert.tool_name ? `${body} · ${alert.tool_name}` : body;
  }).join("\n");
}

function listRecord(row: ListedRun): Record<string, unknown> {
  const failed = row.status === "failed" || row.alerts.some((alert) => alert.level === "error");
  return {
    id: row.id,
    status: row.status,
    alerts: alertFilterText(row.alerts),
    runType: row.runType,
    sessionId: row.sessionId,
    sessionName: row.sessionName,
    orgName: row.orgName,
    userName: row.userName,
    createdLabel: row.createdLabel,
    endedLabel: row.endedLabel,
    // 沿用表内筛选的标红：只出现在失败行上的取值标红。
    error_json: failed ? { failed: true } : null,
  };
}

function matches(row: ListedRun, query: string): boolean {
  if (!query) return true;
  const haystack = [
    row.id,
    row.status,
    row.runType,
    row.sessionId,
    row.sessionName,
    row.taskId,
    row.taskName,
    row.orgName,
    row.userName,
    row.ownerRunId,
    ...row.alerts.flatMap((alert) => [alert.code, alert.message, alert.tool_name ?? ""]),
  ].join(" ").toLowerCase();
  return haystack.includes(query);
}

export function RunDataPage() {
  const desk = useDesk();
  const userId = desk.user?.id ?? "";
  const [search, setSearch] = useSearchParams();
  const [runs, setRuns] = useState<RunRow[]>([]);
  const [revision, setRevision] = useState(0);
  const [trace, setTrace] = useState<Trace | null>(null);
  const [tab, setTab] = useState<string>(TAB_META[0].label);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [cursor, setCursor] = useState({ userId: "", offset: 0 });
  const [total, setTotal] = useState(0);
  const offset = cursor.userId === userId ? cursor.offset : 0;
  const [query, setQuery] = useState("");
  const [openParents, setOpenParents] = useState<Set<string>>(new Set());
  const [filters, setFilters] = useState<Record<string, string[]>>({});
  const [listFilters, setListFilters] = useState<Record<string, string[]>>({});
  const runId = search.get("run_id") ?? "";
  const view = search.get("view") === "timeline" ? "timeline" : "tables";

  useEffect(() => {
    if (!userId) return;
    const controller = new AbortController();
    setError(null);
    setLoading(true);
    listRunsPage<RunRow>(userId, offset, controller.signal)
      .then(({ rows, total: count }) => {
        if (controller.signal.aborted) return;
        setRuns(rows);
        setTotal(count);
      })
      .catch((err: Error) => {
        if (!controller.signal.aborted) setError(err.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [userId, offset]);

  useEffect(() => {
    if (!userId || !runId || view === "timeline") {
      setTrace(null);
      return;
    }
    let cancel = false;
    setError(null);
    api<Trace>(`/api/runs/${encodeURIComponent(runId)}/trace`, { headers: headers(userId) })
      .then((next) => {
        if (!cancel) setTrace(next);
      })
      .catch((err: Error) => {
        if (!cancel) setError(err.message);
      });
    return () => {
      cancel = true;
    };
  }, [userId, runId, revision, view]);

  const titles = useMemo(() => {
    const map = new Map<string, string>();
    for (const session of desk.sessions) {
      if (session.title) map.set(session.id, session.title);
    }
    return map;
  }, [desk.sessions]);

  const userNames = useMemo(() => {
    const map = new Map<string, string>();
    for (const person of desk.users) map.set(person.id, person.name);
    return map;
  }, [desk.users]);

  const mapped = useMemo(() => {
    const orgName = desk.distributor?.name ?? "";
    return runs.map((run) => listRun(run, titles, orgName, userNames.get(run.user_id) ?? ""));
  }, [runs, titles, userNames, desk.distributor?.name]);
  const needle = query.trim().toLowerCase();
  const listed = useMemo(
    () => visibleRunTree(
      mapped,
      openParents,
      needle,
      matches,
      (row) => rowMatchesFilters(listRecord(row), listFilters),
    ),
    [mapped, openParents, needle, listFilters],
  );
  const searched = useMemo(() => {
    const opened = new Set(mapped.filter((row) => !row.ownerRunId).map((row) => row.id));
    return visibleRunTree(mapped, opened, needle, matches);
  }, [mapped, needle]);
  const listRows = useMemo(() => searched.map((item) => listRecord(item.row)), [searched]);
  const listOptions = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const key of LIST_KEYS) map[key] = columnChoices(listRows, key);
    return map;
  }, [listRows]);
  const listFailed = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const key of LIST_KEYS) map[key] = failedChoiceValues(listRows, key);
    return map;
  }, [listRows]);
  const listFiltering = Object.values(listFilters).some((selected) => selected.length > 0);

  const notices = runNoticeCounts(listed.map((item) => ({
    owner_run_id: item.row.ownerRunId || null,
    status: item.row.status,
    alerts: item.row.alerts,
  })));
  const activeTab = TAB_META.find((item) => item.label === tab) ?? TAB_META[0];
  const rows = useMemo(() => (trace ? activeTab.rows(trace) : []), [trace, activeTab]);
  const columns = useMemo(() => tableColumns(rows), [rows]);
  const tabMarks = useMemo(
    () => TAB_META.map((item) => (trace ? item.rows(trace).filter(isFailedRow).length : 0)),
    [trace],
  );
  const reasons = useMemo(
    () => rows.filter(isFailedRow).map(failureReason),
    [rows],
  );
  const options = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const column of columns) map[column.key] = columnChoices(rows, column.key);
    return map;
  }, [columns, rows]);
  const failedOptions = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const column of columns) map[column.key] = failedChoiceValues(rows, column.key);
    return map;
  }, [columns, rows]);
  const visible = useMemo(
    () => rows.filter((row) => rowMatchesFilters(row, filters)),
    [rows, filters],
  );
  const filtering = Object.values(filters).some((selected) => selected.length > 0);

  function chooseRun(id: string) {
    const next = new URLSearchParams(search);
    if (id) next.set("run_id", id);
    else {
      next.delete("run_id");
      next.delete("view");
    }
    setSearch(next, { replace: true });
    setTab(TAB_META[0].label);
    setFilters({});
  }

  function setView(nextView: "tables" | "timeline") {
    const next = new URLSearchParams(search);
    if (nextView === "timeline") next.set("view", "timeline");
    else next.delete("view");
    setSearch(next, { replace: true });
  }

  function toggleParent(id: string) {
    setOpenParents((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function runIdCell(item: (typeof listed)[number]) {
    const { row, depth, childCount } = item;
    return (
      <span className={depth ? "run-id child" : "run-id"}>
        {childCount > 0 && (
          <button
            type="button"
            className={openParents.has(row.id) ? "run-twist open" : "run-twist"}
            aria-label={openParents.has(row.id) ? "收起子 run" : "展开子 run"}
            aria-expanded={openParents.has(row.id)}
            onClick={() => toggleParent(row.id)}
          />
        )}
        <button type="button" className="id-link" onClick={() => chooseRun(row.id)}>
          {row.id}
        </button>
      </span>
    );
  }

  return (
    <>
      <PageHead
        title="Run 表数据"
        caption={runId ? undefined : "对话 run 写成 succeeded 只说明回复写完了。子 run 里失败的 step、模型调用、工具和 MCP 记在告警列，点进去打开那条 run。表名右侧的数字是这张表里的失败行。"}
      />
      {error && <div className="error">{error}</div>}
      {!userId && <div className="empty">先在左侧选一个用户。</div>}
      {userId && !runId && (
        <>
          <div className="filters">
            <label className="field grow">
              搜索
              <input
                aria-label="搜索 run"
                value={query}
                placeholder="run id、会话、用户、任务"
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          </div>
          <p className="muted">
            {listFiltering
              ? `${listed.filter((item) => item.depth === 0).length} / ${searched.filter((item) => item.depth === 0).length} 条`
              : `${listed.filter((item) => item.depth === 0).length} 条`}
            {" · "}{notices.warnings} 条警告 · {notices.errors} 条报错
            {loading ? " · 正在加载…" : ""}
            {" · 搜索和筛选只看当前页"}
          </p>
          {!loading && searched.length === 0 && <p className="empty">没有匹配的 run。</p>}
          {searched.length > 0 && listed.length === 0 && <p className="empty">没有匹配的 run。</p>}
          {searched.length > 0 && (
            <DataTable
              columns={[
                { key: "id", label: "Run ID", render: (item: (typeof listed)[number]) => runIdCell(item) },
                { key: "status", label: "状态", render: (item: (typeof listed)[number]) => <Badge status={item.row.status} /> },
                {
                  key: "alerts",
                  label: "告警",
                  wrap: true,
                  render: (item: (typeof listed)[number]) => <AlertList alerts={item.row.alerts} onOpen={chooseRun} />,
                },
                { key: "runType", label: "类型", render: (item: (typeof listed)[number]) => item.row.runType },
                {
                  key: "sessionId",
                  label: "会话 ID",
                  render: (item: (typeof listed)[number]) => item.row.sessionId ? <span className="mono">{item.row.sessionId}</span> : "—",
                },
                {
                  key: "sessionName",
                  label: "会话名称",
                  wrap: true,
                  render: (item: (typeof listed)[number]) => clip(item.row.sessionName, 80) || "—",
                },
                { key: "orgName", label: "经销商", render: (item: (typeof listed)[number]) => item.row.orgName },
                { key: "userName", label: "用户", render: (item: (typeof listed)[number]) => item.row.userName },
                {
                  key: "createdLabel",
                  label: "创建时间",
                  render: (item: (typeof listed)[number]) => <span title={item.row.createdAt}>{item.row.createdLabel}</span>,
                },
                { key: "endedLabel", label: "结束时间", render: (item: (typeof listed)[number]) => item.row.endedLabel },
              ]}
              rows={listed}
              filters={listFilters}
              options={listOptions}
              failedOptions={listFailed}
              onFilter={(key, values) => setListFilters((current) => ({ ...current, [key]: values }))}
              rowClass={(item) => item.depth ? "run-child" : undefined}
            />
          )}
          <div className="pager">
            <button
              className="btn"
              type="button"
              disabled={loading || offset <= 0}
              onClick={() => setCursor({ userId, offset: Math.max(0, offset - RUN_LIST_PAGE) })}
            >
              上一页
            </button>
            <span className="muted">
              {total === 0
                ? "0 条"
                : `${(offset + 1).toLocaleString("zh-CN")}–${Math.min(offset + runs.length, total).toLocaleString("zh-CN")} / ${total.toLocaleString("zh-CN")}`}
            </span>
            <button
              className="btn"
              type="button"
              disabled={loading || offset + runs.length >= total}
              onClick={() => setCursor({ userId, offset: offset + RUN_LIST_PAGE })}
            >
              下一页
            </button>
          </div>
        </>
      )}
      {userId && runId && (
        <>
          <div className="actions">
            <button type="button" className="btn" onClick={() => chooseRun("")}>返回列表</button>
            <button type="button" className={view === "tables" ? "btn on" : "btn"} onClick={() => setView("tables")}>数据表</button>
            <button type="button" className={view === "timeline" ? "btn on" : "btn"} onClick={() => setView("timeline")}>时间线</button>
          </div>
          {view === "timeline" && <RunTimeline userId={userId} runId={runId} />}
          {view === "tables" && !trace && !error && <p className="muted">加载中…</p>}
          {view === "tables" && trace && (
            <>
              <dl className="run-facts">
                <dt>run_id</dt>
                <dd className="mono">{String(trace.run.id)}</dd>
                <dt>status</dt>
                <dd className={`run-status ${String(trace.run.status || "")}`}>{String(trace.run.status || "—")}</dd>
                <dt>run_type</dt>
                <dd>{String(trace.run.run_type || "—")}</dd>
                <dt>user_id</dt>
                <dd className="mono">{String(trace.run.user_id || "—")}</dd>
                <dt>trace_id</dt>
                <dd className="mono">{String(trace.run.trace_id || "—")}</dd>
              </dl>
              <DeadLetterActions key={runId} jobs={trace.dead_letters as unknown as DeadLetter[]}
                userId={userId} onChange={() => setRevision((value) => value + 1)} />
              <Tabs
                labels={[...TAB_META.map((item) => item.label)]}
                marks={tabMarks}
                value={tab}
                onChange={(next) => {
                  setTab(next);
                  setFilters({});
                }}
              />
              {reasons.length > 0 && (
                <div className="trace-fails">
                  {reasons.map((reason, index) => <p key={`${index}:${reason}`}>{reason}</p>)}
                </div>
              )}
              <p className="muted">
                {filtering ? `${visible.length} / ${rows.length} 行` : `${rows.length} 行`}
              </p>
              {rows.length === 0 && <p className="empty">No Items.</p>}
              {rows.length > 0 && visible.length === 0 && <p className="empty">没有匹配的行。</p>}
              {visible.length > 0 && (
                <DataTable
                  columns={columns}
                  rows={visible}
                  filters={filters}
                  options={options}
                  failedOptions={failedOptions}
                  onFilter={(key, values) => setFilters((current) => ({ ...current, [key]: values }))}
                  rowClass={(row) => isFailedRow(row) ? "row-fail" : undefined}
                />
              )}
            </>
          )}
        </>
      )}
    </>
  );
}
