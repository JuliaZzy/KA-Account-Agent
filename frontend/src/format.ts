/** 桌面展示格式，价格与规则由后端计算。 */

const FAILED_EVENTS = new Set(["step.failed", "model.failed", "tool.failed", "run.failed"]);

export function cellText(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}

function filledObject(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  return Object.keys(record).length ? record : null;
}

/** 这一行是不是一次失败写入。质量门槛失败不算，修复决定里带上的 error 也不算。
 * 已经成功的行上残留的排队错误码不是这次的结果。 */
export function isFailedRow(row: Record<string, unknown>): boolean {
  const status = String(row.status || "").toLowerCase();
  if (status === "failed") return true;
  if (FAILED_EVENTS.has(String(row.event_type || ""))) return true;
  if (status !== "succeeded" && (filledObject(row.error_json) || (typeof row.error_json === "string" && row.error_json.trim()))) return true;
  if (filledObject(row.last_error_json)) return true;
  const payload = filledObject(row.payload_json);
  if (payload && String(payload.status || "") === "failed") return true;
  const result = filledObject(row.result_json);
  return result?.ok === false;
}

/** 失败行上已经写下的内容。不另编一句原因。 */
export function failureReason(row: Record<string, unknown>): string {
  for (const key of ["error_json", "last_error_json"]) {
    const error = row[key];
    if (typeof error === "string" && error.trim()) return error.trim();
    if (filledObject(error)) return JSON.stringify(error);
  }
  const payload = filledObject(row.payload_json);
  if (payload) {
    if (typeof payload.error === "string" && payload.error.trim()) return payload.error.trim();
    if (payload.error != null && payload.error !== "") return JSON.stringify(payload.error);
    if (payload.message != null && String(payload.message).trim()) return String(payload.message);
  }
  const result = filledObject(row.result_json);
  if (result) {
    if (typeof result.error === "string" && result.error.trim()) return result.error.trim();
    if (result.error != null && result.error !== "") return JSON.stringify(result.error);
  }
  return String(row.event_type || row.status || "");
}

export function columnChoices(rows: Record<string, unknown>[], key: string): string[] {
  const seen = new Set<string>();
  for (const row of rows) seen.add(cellText(row[key]));
  return [...seen].sort((left, right) => left.localeCompare(right));
}

/** 只出现在失败行上的取值。成功行也有的值（比如同一条 run_id）不标红。 */
export function failedChoiceValues(rows: Record<string, unknown>[], key: string): string[] {
  const failed = new Set<string>();
  const ok = new Set<string>();
  for (const row of rows) {
    const text = cellText(row[key]);
    if (isFailedRow(row)) failed.add(text);
    else ok.add(text);
  }
  return [...failed].filter((text) => !ok.has(text)).sort((left, right) => left.localeCompare(right));
}

export function rowMatchesFilters(row: Record<string, unknown>, filters: Record<string, string[]>): boolean {
  for (const [key, selected] of Object.entries(filters)) {
    if (!selected.length) continue;
    if (!selected.includes(cellText(row[key]))) return false;
  }
  return true;
}

export type RunTreeItem<T> = { row: T; depth: number; childCount: number };

/** 父 run 在前。展开后把子 run 插在它下面；搜索命中子 run 时，父 run 也留下并带出命中的子 run。
 * `accepts` 是列筛选。父 run 被筛掉、子 run 还在时，父行留下并把命中的子 run 带出来。 */
export function visibleRunTree<T extends { id: string; ownerRunId: string }>(
  rows: T[],
  expanded: ReadonlySet<string>,
  query: string,
  matches: (row: T, query: string) => boolean,
  accepts: (row: T) => boolean = () => true,
): RunTreeItem<T>[] {
  const filtering = query.trim().length > 0;
  const children = new Map<string, T[]>();
  const parents: T[] = [];
  const parentIds = new Set<string>();
  for (const row of rows) {
    if (row.ownerRunId) continue;
    parents.push(row);
    parentIds.add(row.id);
  }
  for (const row of rows) {
    if (!row.ownerRunId || !parentIds.has(row.ownerRunId)) continue;
    const list = children.get(row.ownerRunId);
    if (list) list.push(row);
    else children.set(row.ownerRunId, [row]);
  }
  const out: RunTreeItem<T>[] = [];
  for (const parent of parents) {
    const kids = (children.get(parent.id) ?? []).filter(accepts);
    const kidHits = filtering ? kids.filter((kid) => matches(kid, query)) : [];
    if (filtering && !matches(parent, query) && kidHits.length === 0) continue;
    if (!accepts(parent) && (filtering ? kidHits : kids).length === 0) continue;
    const pinned = !accepts(parent);
    out.push({ row: parent, depth: 0, childCount: pinned ? 0 : kids.length });
    const showAllKids = (pinned || expanded.has(parent.id)) && (!filtering || matches(parent, query));
    const shown = showAllKids ? kids : kidHits;
    for (const kid of shown) out.push({ row: kid, depth: 1, childCount: 0 });
  }
  return out;
}

/** 只数父 run。工具、MCP、step 或模型调用失败记成 warning；run 自己失败记成 error。 */
export function runNoticeCounts(runs: { owner_run_id?: string | null; status?: string; alerts?: { level?: string }[] }[]): { warnings: number; errors: number } {
  let warnings = 0;
  let errors = 0;
  for (const run of runs) {
    if (run.owner_run_id) continue;
    const alerts = run.alerts ?? [];
    if (run.status === "failed" || alerts.some((alert) => alert.level === "error")) errors += 1;
    if (alerts.some((alert) => alert.level === "warning")) warnings += 1;
  }
  return { warnings, errors };
}

export type Activity = {
  id: string;
  title: string;
  detail: string;
  state: "running" | "done" | "failed";
};

function textField(raw: unknown, key: string): string {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return "";
  const value = (raw as Record<string, unknown>)[key];
  return typeof value === "string" ? value : "";
}

/** 排队名次只出现在时间线顶部，不进树。`ahead` 是排在前面的个数。 */
export function queueLine(status: string | undefined, ahead: number | null | undefined): string | null {
  if (status !== "queued" || ahead == null || ahead < 0) return null;
  return ahead === 0 ? "排队中" : `排队中，前面还有 ${ahead} 个`;
}

/** 还没有可画的 span 时留一句，避免排队行消失后卡片被卸掉。有活动后改由时间线自己写摘要。 */
export function holdingLine(
  status: string | undefined,
  ahead: number | null | undefined,
  hasActivity: boolean,
  live: boolean,
): string | null {
  if (hasActivity) return null;
  const queued = queueLine(status, ahead);
  if (queued) return queued;
  if (status === "waiting_for_tasks") return "正在执行任务";
  if (status === "running" || status === "queued") return live ? "正在撰写回复" : "正在处理";
  return null;
}

/** 读取执行轨迹中的步骤，使用保存的展示名称，跳过缺少 ID 或名称的记录。 */
export function stepsFromTrace(raw: unknown): Activity[] {
  if (!Array.isArray(raw)) return [];
  const rows = raw.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const row = item as {
      id?: unknown;
      name?: unknown;
      status?: unknown;
      step_index?: unknown;
      input_json?: unknown;
      output_json?: unknown;
    };
    const id = String(row.id ?? "").trim();
    const name = String(row.name ?? "").trim();
    if (!id || !name) return [];
    const index = Number(row.step_index);
    const status = String(row.status ?? "");
    const title = textField(row.output_json, "title") || textField(row.input_json, "title") || name;
    const detail = textField(row.output_json, "detail") || textField(row.input_json, "detail")
      || (status === "failed" ? "失败" : "");
    return [{
      id,
      title,
      detail,
      index: Number.isInteger(index) ? index : 0,
      state: status === "running" ? "running" as const : status === "failed" ? "failed" as const : "done" as const,
    }];
  });
  rows.sort((a, b) => a.index - b.index);
  return rows.map((row) => ({ id: row.id, title: row.title, detail: row.detail, state: row.state }));
}

export type Partnership = {
  id: string;
  brand_id: string;
  distributor_id: string;
  brand_name: string;
  distributor_name: string;
  ship_to_country: string | null;
  currency: string;
};

export type HistoryMessage = { role: string; content?: string };

export type Citation = { n: number; source: string };

export type DataQueryMark = { logId: number; feedback?: "good" | "bad" };

/** 品牌回答下方的文件名和页码，跳过无效引用。 */
export function citationSources(raw: unknown): Citation[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const sources = raw.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const row = item as { n?: unknown; source?: unknown };
    const n = Number(row.n);
    const source = String(row.source ?? "").trim();
    return Number.isInteger(n) && source ? [{ n, source }] : [];
  });
  return sources.length ? sources : undefined;
}

export type ReportChart = {
  id: string;
  title: string;
  subtitle: string;
  option: Record<string, unknown>;
};

/** 只保留含有效 ECharts 配置的图。 */
export function reportCharts(raw: unknown): ReportChart[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const charts: ReportChart[] = [];
  for (const item of raw) {
    if (charts.length >= 4) break;
    if (!item || typeof item !== "object") continue;
    const row = item as { id?: unknown; title?: unknown; subtitle?: unknown; echarts_option?: unknown };
    const title = String(row.title ?? "").trim();
    const option = row.echarts_option;
    if (!title || !option || typeof option !== "object" || Array.isArray(option)) continue;
    const given = String(row.id ?? "").trim();
    const used = new Set(charts.map((chart) => chart.id));
    let id = given;
    if (!id || used.has(id)) {
      let n = 1;
      while (used.has(`chart_${String(n).padStart(3, "0")}`)) n += 1;
      id = `chart_${String(n).padStart(3, "0")}`;
    }
    charts.push({ id, title, subtitle: String(row.subtitle ?? "").trim(), option: option as Record<string, unknown> });
  }
  return charts.length ? charts : undefined;
}

export type ContractFiling = {
  contract_id?: string;
  title?: string | null;
  file_name?: string | null;
  contract_type?: string | null;
  payment_terms?: string | null;
  incoterms?: string | null;
  shipping_method?: string | null;
  term_quotes?: Record<string, string>;
  term_start_date?: string | null;
  term_end_date?: string | null;
  auto_renewal?: boolean | null;
  exclusivity_type?: string | null;
  territory_text?: string | null;
  discount_rules?: {
    title?: string | null;
    section_reference?: string | null;
    applies_per?: string | null;
    basis?: string | null;
    source_clause_text?: string | null;
    tiers?: {
      from_container?: number | null;
      to_container?: number | null;
      discount_percent?: number | null;
      notes?: string | null;
    }[];
  }[];
  moqs?: Record<string, unknown>[];
  territories?: { country_code?: string; kind?: string }[];
  price_list?: Record<string, unknown>[];
  derived_rules?: { name?: string; rule_type?: string; severity?: string; rule_config?: Record<string, unknown> }[];
  skipped?: string[];
  pending_id?: string;
  confirmed?: boolean;
};

/** 从历史对话恢复合同表单，忽略空对象。 */
export function contractFiling(raw: unknown): ContractFiling | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const row = raw as ContractFiling;
  const named = String(row.title || row.file_name || row.contract_id || "").trim();
  const hasTerms = Array.isArray(row.discount_rules) || Array.isArray(row.moqs) || Array.isArray(row.derived_rules);
  if (!named && !hasTerms) return undefined;
  return row;
}

export type ResultPane =
  | { id: string; kind: "order"; label: string; pending?: boolean }
  | { id: string; kind: "report"; label: string; text: string; charts?: ReportChart[]; pending?: boolean }
  | { id: string; kind: "contract"; label: string; filing: ContractFiling | null; pending?: boolean }
  | { id: string; kind: "charts"; label: string; charts: GalleryChart[] };

export type GalleryChart = ReportChart & { historyIndex?: number };

/** 单独查询的图表与月报内图表分开显示。 */
export function galleryCharts(turns: {
  historyIndex?: number;
  reportDraft?: boolean;
  charts?: ReportChart[];
  queryCharts?: ReportChart[];
}[]): GalleryChart[] {
  return turns.flatMap((turn) => {
    const pictures = turn.queryCharts ?? (turn.reportDraft ? [] : (turn.charts ?? []));
    return pictures.map((chart) => ({ ...chart, historyIndex: turn.historyIndex }));
  });
}

function numbered(name: string, index: number, count: number): string {
  return count > 1 ? `${name} ${index + 1}` : name;
}

/** 每份结果占一个标签页，进行中的任务排在同类末尾。 */
export function resultPanes(input: {
  hasOrder: boolean;
  reports: { id: string; text: string; charts?: ReportChart[] }[];
  contracts: { id: string; filing: ContractFiling }[];
  charts?: GalleryChart[];
  live: { kind: "report" | "contract" | "po"; text: string } | null;
  pending?: ("po" | "report" | "contract")[];
}): ResultPane[] {
  const waiting = new Set(input.pending ?? []);
  const reports = [...input.reports];
  if (input.live?.kind === "report") reports.push({ id: "report-live", text: input.live.text });
  else if (waiting.has("report")) reports.push({ id: "report-live", text: "" });
  const contracts = [...input.contracts];
  const pendingContract = input.live?.kind === "contract" || waiting.has("contract");
  const pendingOrder = (input.live?.kind === "po" || waiting.has("po")) && !input.hasOrder;
  const panes: ResultPane[] = [];
  if (input.hasOrder || pendingOrder) {
    panes.push({ id: pendingOrder ? "order-live" : "order", kind: "order", label: "采购单", pending: pendingOrder });
  }
  reports.forEach((report, index) => {
    panes.push({
      id: report.id,
      kind: "report",
      label: numbered("报告", index, reports.length),
      text: report.text,
      charts: report.charts,
      pending: report.id === "report-live" && !report.text,
    });
  });
  contracts.forEach((contract, index) => {
    panes.push({
      id: contract.id,
      kind: "contract",
      label: numbered("合同", index, contracts.length + (pendingContract ? 1 : 0)),
      filing: contract.filing,
    });
  });
  if (pendingContract) {
    panes.push({
      id: "contract-live",
      kind: "contract",
      label: numbered("合同", contracts.length, contracts.length + 1),
      filing: null,
      pending: true,
    });
  }
  if (input.charts?.length) {
    panes.push({ id: "charts", kind: "charts", label: "图表", charts: input.charts });
  }
  return panes;
}

/**
 * 右侧月报正文。它和左侧那句短回复是两段文字；正文被清空后仍是正文，
 * 不能退回短回复，否则编辑框会跳回原文。
 */
const EVIDENCE_ANNOTATION = /\[\[\s*([\d,]+(?:\.\d+)?%?)\s*=\s*[^[\]]+?\s*\]\]/g;

export function stripEvidenceAnnotations(text: string): string {
  return text.replace(EVIDENCE_ANNOTATION, "$1");
}

export function reportPaneText(turn: { reportBody?: string; text: string }): string {
  return stripEvidenceAnnotations(turn.reportBody ?? turn.text);
}

/**
 * 编辑写回正文所在的字段。写到另一边时，输入框的值不变，光标会被弹到文末，这一下也存不住。
 */
export function reportTextPatch(
  turn: { reportBody?: string },
  text: string,
): { reportBody: string } | { text: string } {
  return turn.reportBody != null ? { reportBody: text } : { text };
}

/**
 * 第一次入库是 Confirm。已经入库之后只有标题或正文和上次保存的不同，才是可点的 Update。
 * 没有差别时不能再点，避免同一份内容存很多次。
 */
export function reportSaveAction(input: {
  saved: boolean;
  title: string;
  text: string;
  baselineTitle?: string;
  baselineText?: string;
}): { label: "Confirm" | "Update"; enabled: boolean } {
  const label = input.saved ? "Update" : "Confirm";
  if (!input.text.trim()) return { label, enabled: false };
  if (!input.saved) return { label, enabled: true };
  const changed = input.title !== (input.baselineTitle ?? "") || input.text !== (input.baselineText ?? "");
  return { label, enabled: changed };
}

const CONTRACT_SERVER_KEYS = new Set([
  "contract_id", "file_name", "derived_rules", "skipped", "pending_id", "confirmed", "unread_files",
]);

/** 面板能改的条款。服务端回写的字段不参与比较，否则存完会被当成又改过。 */
function contractTerms(filing: ContractFiling): string {
  const terms: Record<string, unknown> = {};
  for (const key of Object.keys(filing).sort()) {
    if (CONTRACT_SERVER_KEYS.has(key)) continue;
    const value = filing[key as keyof ContractFiling];
    if (value !== undefined) terms[key] = value;
  }
  return JSON.stringify(terms);
}

/**
 * 第一次归档是 Confirm。已经归档之后只有条款和上次保存的不同，才是可点的 Update。
 * 没有差别时不能再点，避免同一份协议存很多次。
 */
export function contractSaveAction(input: {
  saved: boolean;
  filing: ContractFiling;
  baseline?: ContractFiling;
}): { label: "Confirm" | "Update"; enabled: boolean } {
  const label = input.saved ? "Update" : "Confirm";
  if (!input.saved) return { label, enabled: true };
  if (!input.baseline) return { label, enabled: false };
  return { label, enabled: contractTerms(input.filing) !== contractTerms(input.baseline) };
}

/** 聊天气泡中指向结果的短标题。 */
export function resultLink(label: string): string {
  const match = /^(采购单|报告|合同|图表)(?:\s+(\d+))?$/.exec(label);
  if (!match) return `查看${label}`;
  const name = match[1] === "采购单" ? "查看采购单" : match[1] === "图表" ? "查看图表" : `查看生成的${match[1]}`;
  return match[2] ? `${name} ${match[2]}` : name;
}

/** 生成回复时参考的公开页面标题。 */
export function webNotes(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const notes = raw.map((item) => String(item ?? "").trim()).filter(Boolean).slice(0, 4);
  return notes.length ? notes : undefined;
}

/** 可评价的查询，跳过无效编号。 */
export function dataQueryMark(raw: unknown): DataQueryMark | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const row = raw as { log_id?: unknown; feedback?: unknown };
  const logId = Number(row.log_id);
  if (!Number.isInteger(logId) || logId <= 0) return undefined;
  const feedback = row.feedback === "good" || row.feedback === "bad" ? row.feedback : undefined;
  return { logId, feedback };
}

const SKIP_HISTORY = new Set(["(message)", "(confirm)"]);
const TAG_LABEL: Record<string, string> = {
  po: "PO",
  contract: "CONTRACT",
  report: "REPORT",
  brand: "BRAND",
  data: "DATA",
};

export function money(currency: string | null | undefined, n: number | null | undefined): string {
  if (n == null || Number.isNaN(n)) return "—";
  const formatted = n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${currency ?? ""} ${formatted}`.trim();
}

export function trimNum(n: number): string {
  if (Number.isInteger(n)) return String(n);
  return String(n);
}

export function shortDate(ts: string | null | undefined): string {
  if (!ts) return "—";
  return ts.slice(0, 10);
}

export function clip(text: string, n: number): string {
  const flat = text.replace(/\n/g, " ");
  return flat.length > n ? `${flat.slice(0, n)}…` : flat;
}

export function greeting(p: Pick<Partnership, "distributor_name" | "brand_name">): string {
  return `Hi — I can place an order for ${p.distributor_name} with ${p.brand_name}. What would you like, and how many cases?`;
}

export function tagLabel(tags: string[] | null | undefined): string {
  return (tags ?? []).filter(Boolean).map((t) => TAG_LABEL[t] ?? t.toUpperCase()).join(" · ");
}

export function chatTitle(
  session: { title?: string | null; history?: HistoryMessage[] },
  turns?: { role: string; text?: string }[],
): string {
  const titled = (session.title || "").trim();
  if (titled) return clip(titled, 40);
  for (const t of turns ?? []) {
    const text = (t.text || "").trim();
    if (t.role === "user" && text) return clip(text, 36);
  }
  for (const m of session.history ?? []) {
    const text = String(m.content || "").trim();
    if (m.role === "user" && text && !SKIP_HISTORY.has(text)) return clip(text, 36);
  }
  return "New chat";
}

export const sourceLabels: Record<string, string> = {
  partnership: "合作关系", brand_settings: "品牌配置", contract: "合同约定",
  calculated: "按履约周期估算", customer: "本单确认", catalog: "产品目录",
};

const TERM_VALUES: Record<string, string> = {
  "50_50": "50/50",
  "100_prepaid": "100% prepaid",
  net_30: "Net 30",
  net_60: "Net 60",
  sea: "Sea", air: "Air", express: "Express", land: "Land",
};

export function termText(value: string | null | undefined) {
  return value ? TERM_VALUES[value] ?? value : "待确认";
}

export type DraftLine = {
  name: string;
  sku: string | null;
  reference: string;
  cases: number;
  case_price: number | null;
  line_total: number | null;
  price_source?: string | null;
  price_evidence?: string | null;
  moq_cases: number | null;
  ambiguous: boolean;
  unresolved: boolean;
  below_moq: boolean;
  missing_price: boolean;
  partial_layer: boolean;
  cases_to_full_layer: number | null;
};

export function draftCasesText(line: Pick<DraftLine, "cases" | "below_moq" | "moq_cases">): string {
  if (!line.cases) return "待确认";
  return line.below_moq && line.moq_cases
    ? `${line.cases}（最少 ${line.moq_cases} 箱）`
    : String(line.cases);
}

export function lineFlag(line: DraftLine): string {
  if (line.ambiguous) return "which one?";
  if (line.unresolved) return "not found";
  if (line.missing_price) return "no price";
  if (line.partial_layer && !line.below_moq) return `+${line.cases_to_full_layer} = full layer`;
  return "";
}

export type Discount = { kind: string; value?: number | null; source?: string | null } | null;

export function discountText(discount: Discount, currency: string): string {
  if (!discount) return "not yet decided";
  let text = "none";
  if (discount.kind !== "none") {
    text = discount.kind === "percent" ? `${trimNum(discount.value ?? 0)}%` : money(currency, discount.value);
  }
  if (discount.source === "contract") text += " · per contract";
  return text;
}

export function lastMonth(today = new Date()): string {
  const first = new Date(today.getFullYear(), today.getMonth(), 1);
  const prev = new Date(first.getFullYear(), first.getMonth() - 1, 1);
  return `${prev.getFullYear()}-${String(prev.getMonth() + 1).padStart(2, "0")}`;
}

export type Fact = {
  fact_type: string;
  metric_key: string;
  numeric_value: number | null;
  currency: string | null;
  period_start: string | null;
  sku: string | null;
  entity: string | null;
  channel: string | null;
};

export function liveSummary(facts: Fact[], fallbackCurrency: string) {
  const sales = facts.filter((f) => f.fact_type === "sales");
  const revenue = sales.filter((f) => f.metric_key === "revenue");
  const units = sales.filter((f) => f.metric_key === "units_sold");
  const months = new Set(facts.map((f) => (f.period_start || "").slice(0, 7)).filter(Boolean));
  const skus = new Set(sales.map((f) => f.sku).filter(Boolean));
  const sum = (rows: Fact[]) => rows.reduce((acc, f) => acc + (f.numeric_value || 0), 0);
  return {
    currency: revenue.map((f) => f.currency).find(Boolean) || fallbackCurrency,
    revenue: revenue.length ? sum(revenue) : null,
    units: units.length ? sum(units) : null,
    months: months.size,
    skus: skus.size,
    revenueRows: revenue,
    unitRows: units,
    stockRows: facts.filter((f) => f.metric_key === "stock_on_hand"),
  };
}

export function sumBy(rows: Fact[], key: (f: Fact) => string): { label: string; value: number }[] {
  const map = new Map<string, number>();
  for (const f of rows) {
    const label = key(f);
    if (!label) continue;
    map.set(label, (map.get(label) || 0) + (f.numeric_value || 0));
  }
  return [...map.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([label, value]) => ({ label, value }));
}

export type OrderItem = { sku: string; quantity: number; case_pack: number | null; product_name: string };

export function orderedVsSold(orders: { items: OrderItem[] }[], units: Fact[]) {
  const ordered = new Map<string, number>();
  const names = new Map<string, string>();
  for (const order of orders) {
    for (const item of order.items) {
      ordered.set(item.sku, (ordered.get(item.sku) || 0) + item.quantity * (item.case_pack || 1));
      names.set(item.sku, item.product_name);
    }
  }
  const sold = new Map<string, number>();
  const entity = new Map<string, string>();
  for (const fact of units) {
    if (!fact.sku) continue;
    sold.set(fact.sku, (sold.get(fact.sku) || 0) + (fact.numeric_value || 0));
    if (fact.entity) entity.set(fact.sku, fact.entity);
  }
  if (ordered.size === 0 || units.length === 0) return [];
  return [...new Set([...ordered.keys(), ...sold.keys()])].sort().map((sku) => {
    const placed = ordered.get(sku) || 0;
    const moved = sold.get(sku) || 0;
    return {
      sku,
      product: names.get(sku) || entity.get(sku) || "",
      ordered: placed,
      sold: moved,
      sellThrough: placed ? moved / placed : null,
    };
  });
}

export function revenueLabel(summary: { currency: string; revenue: number | null }): string {
  if (summary.revenue == null) return "—";
  return `${summary.currency} ${summary.revenue.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
}

export function unitsLabel(n: number | null): string {
  if (n == null) return "—";
  return n.toLocaleString("en-US", { maximumFractionDigits: 0 });
}
