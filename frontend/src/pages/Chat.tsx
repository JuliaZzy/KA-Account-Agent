import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";
import { Link } from "react-router-dom";

import { ActivityTimeline } from "../ActivityTimeline";
import { ApiError, api, cancelRun, createChatRun, followRun, getRunEvents, postJson, resumeRun, withUser, type AgentRun, type RunEvent } from "../api";
import { buildTimeline, EMPTY_TIMELINE, hasTimeline, type Timeline } from "../activity";
import { CHAT_DOC_EXTS, CHAT_IMAGE_EXTS, clipAttachedFiles, fileExt } from "../chat-files";
import {
  flightOf, isChatBusy, isForgotten, liveReply, onForgetChat,
  patchFlight, setActiveChat, useFlight,
} from "../chat-live";
import { NeedPartnership, useDesk } from "../desk";
import {
  citationSources,
  contractFiling,
  contractSaveAction,
  dataQueryMark,
  discountText,
  greeting,
  draftCasesText,
  lineFlag,
  money,
  holdingLine,
  sourceLabels,
  termText,
  trimNum,
  galleryCharts,
  reportCharts,
  reportPaneText,
  reportSaveAction,
  reportTextPatch,
  resultLink,
  resultPanes,
  webNotes,
  type ContractFiling,
  type DataQueryMark,
  type DraftLine,
  type ReportChart,
} from "../format";
import { Markdown } from "../markdown-view";
import { quotaLocked, quotaNotice } from "../quota";
import { DataTable, ReportFigure, Tabs } from "../ui";

type Turn = {
  role: "user" | "assistant";
  text: string;
  images?: string[];
  files?: string[];
  warnings?: string[];
  sources?: { n: number; source: string }[];
  dataQuery?: DataQueryMark;
  charts?: ReportChart[];
  /** 单独查询的图表，和月报草稿分开显示。 */
  queryCharts?: ReportChart[];
  /** 历史中的消息位置，欢迎语不占位置。 */
  historyIndex?: number;
  webNotes?: string[];
  reportDraft?: boolean;
  reportBody?: string;
  reportPendingId?: string;
  reportId?: string;
  reportTitle?: string;
  /** 上次写入报告页的标题和正文。第一次确认之前没有。 */
  reportBaselineTitle?: string;
  reportBaselineText?: string;
  contract?: ContractFiling;
  /** 上次写入合同页的条款。第一次确认之前没有。 */
  contractBaseline?: ContractFiling;
  order?: boolean;
  combined?: boolean;
  /** 重载时据此读取当前回复的轨迹。 */
  runId?: string;
  activity?: Timeline;
};

type Gap = { kind?: string; message: string; candidates?: { name: string; sku: string }[] };

type Draft = {
  currency: string;
  lines: DraftLine[];
  payment_terms: string | null;
  incoterms: string | null;
  shipping_method: string | null;
  ship_to_country?: string | null;
  requested_date?: string | null;
  sources?: Record<string, string>;
  evidence?: Record<string, string>;
  proposals?: Record<string, string>;
  gaps?: Gap[];
  subtotal: number;
  eta_date: string | null;
  discount: { kind: string; value?: number | null; source?: string | null } | null;
  notes?: string | null;
  total: number | null;
};

type Snap = {
  turns: Turn[];
  draft: Draft | null;
  gaps: Gap[];
  stage: string;
  confirmToken: string | null;
  route: string;
  title: string | null;
  tags: string[];
};

type SessionRow = {
  id: string;
  stage?: string;
  title?: string | null;
  tags?: string[];
  confirm_token?: string | null;
  history?: {
    role: string;
    content?: string;
    sources?: { n: number; source: string }[];
    data_query?: unknown;
    charts?: unknown;
    query_charts?: unknown;
    web_notes?: unknown;
    report_draft?: boolean;
    report_pending_id?: string;
    report_id?: string;
    report_title?: string;
    contract?: unknown;
    order?: boolean;
    order_draft?: unknown;
    report_body?: string;
    combined?: boolean;
    run_id?: string;
  }[];
};

const snaps = new Map<string, Snap>();
onForgetChat((id) => snaps.delete(id));
const SKIP = new Set(["(message)", "(confirm)"]);

function failedLine(run: AgentRun): string {
  if (run.error_json?.code === "QUOTA_EXCEEDED") {
    const message = (run.error_json.message || "").replace(/\s+/g, " ").trim();
    if (message) return message;
  }
  const message = (run.error_json?.message || "").replace(/\s+/g, " ").trim();
  if (!message || message.includes("Traceback")) return "这次没有完成。";
  if (message.startsWith("这次没有完成")) return message;
  return `这次没有完成。${message}`;
}

function waitingToolName(events: RunEvent[]): string | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    if (events[i].event_type !== "run.waiting_for_user") continue;
    const name = events[i].payload_json?.tool_name;
    if (typeof name === "string" && name) return name;
  }
  return null;
}

function paneIndex(id: string, prefix: string): number | null {
  if (!id.startsWith(prefix)) return null;
  const n = Number(id.slice(prefix.length));
  return Number.isInteger(n) ? n : null;
}

function readDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function withoutChart(turn: Turn, chartId: string): Turn {
  const kept = (charts?: ReportChart[]) => charts?.filter((chart) => chart.id !== chartId);
  if (turn.queryCharts) return { ...turn, queryCharts: kept(turn.queryCharts) };
  return { ...turn, charts: kept(turn.charts) };
}

function orderDraft(raw: unknown): Draft | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const row = raw as Draft;
  return Array.isArray(row.lines) ? row : null;
}

function fromSession(session: SessionRow, hello: string): Snap {
  const turns: Turn[] = [{ role: "assistant", text: hello }];
  const latestOrder = session.history?.slice().reverse().find(message => message.role === "assistant" && (message.order || message.order_draft));
  const draft = orderDraft(latestOrder?.order_draft);
  (session.history ?? []).forEach((message, historyIndex) => {
    const text = String(message.content ?? "");
    if ((message.role === "user" || message.role === "assistant") && !SKIP.has(text)) {
      const sources = message.role === "assistant" ? citationSources(message.sources) : undefined;
      const dataQuery = message.role === "assistant" ? dataQueryMark(message.data_query) : undefined;
      const charts = message.role === "assistant" ? reportCharts(message.charts) : undefined;
      const queryCharts = message.role === "assistant" ? reportCharts(message.query_charts) : undefined;
      const notes = message.role === "assistant" ? webNotes(message.web_notes) : undefined;
      const reportDraft = message.role === "assistant" && message.report_draft === true;
      const reportBody = message.role === "assistant" && message.report_body ? message.report_body : undefined;
      const reportPendingId = message.role === "assistant" && message.report_pending_id ? message.report_pending_id : undefined;
      const reportId = message.role === "assistant" && message.report_id ? message.report_id : undefined;
      const reportTitle = message.role === "assistant" && message.report_title
        ? message.report_title.trim() || undefined
        : undefined;
      const contract = message.role === "assistant" ? contractFiling(message.contract) : undefined;
      const order = message.role === "assistant" && message.order === true;
      const combined = message.role === "assistant" && message.combined === true;
      const runId = message.role === "assistant" && message.run_id ? message.run_id : undefined;
      const savedBody = reportId ? reportPaneText({ reportBody, text }) : undefined;
      turns.push({
        role: message.role, text, sources, dataQuery, charts, queryCharts, webNotes: notes,
        reportDraft, reportBody, reportPendingId, reportId, reportTitle,
        reportBaselineTitle: reportId ? (reportTitle ?? "") : undefined,
        reportBaselineText: savedBody,
        contract,
        contractBaseline: contract?.confirmed ? contract : undefined,
        order, combined, runId,
        historyIndex,
      });
    }
  });
  // 旧草稿未保存条款来源，下一次对话由后端根据会话槽位重新核对。
  const legacy = draft !== null && !draft.sources && session.stage !== "submitted";
  const stage = legacy ? "gathering" : session.stage || "gathering";
  return {
    turns,
    draft,
    gaps: legacy
      ? [{ message: "旧草稿需要重新核对条款，请在对话中补充本单要求。" }]
      : draft?.gaps ?? [],
    stage,
    confirmToken: legacy ? null : session.confirm_token ?? null,
    route: "",
    title: session.title ?? null,
    tags: session.tags ?? [],
  };
}

function StopIcon() {
  return (
    <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
      <circle cx="12" cy="12" r="8.25" fill="none" stroke="currentColor" strokeWidth="1.75" />
      <rect x="8.25" y="8.25" width="7.5" height="7.5" fill="currentColor" />
    </svg>
  );
}

function personMark(name: string | undefined): string {
  const trimmed = (name || "You").trim();
  const parts = trimmed.split(/\s+/).filter(Boolean);
  if (parts.length >= 2) return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  return trimmed.slice(-2) || "?";
}

export function Chat() {
  return (
    <NeedPartnership>
      <ChatDesk />
    </NeedPartnership>
  );
}

function ChatDesk() {
  const desk = useDesk();
  const partnership = desk.partnership!;
  const userId = desk.user?.id ?? "";
  const [sid, setSid] = useState<string | null>(null);
  const [snap, setSnap] = useState<Snap | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);
  const [attachNote, setAttachNote] = useState<string | null>(null);
  const [orgQuota, setOrgQuota] = useState(false);
  const [turnQuota, setTurnQuota] = useState<string | null>(null);
  const [quotaMessage, setQuotaMessage] = useState<string | null>(null);
  const threadRef = useRef<HTMLDivElement>(null);
  // 只在读者停留于底部时跟随新进展，避免打断历史阅读。
  const stickToBottom = useRef(true);
  const scrollingSelf = useRef(false);
  const seenScrollTop = useRef(0);
  const seenSid = useRef<string | null>(null);
  const seenTurns = useRef(0);
  const bootKey = useRef("");
  const sidRef = useRef<string | null>(null);
  const openSeq = useRef(0);
  // 输入法选词期间，回车只确认候选。
  const composing = useRef(false);
  const stops = useRef(new Map<string, AbortController>());
  const flight = useFlight(sid);
  const traceSteps = flight.steps;
  sidRef.current = sid;
  const pendingKinds = flight.tasks;
  const liveKind = pendingKinds.length > 1
    ? null
    : flight.task === "report" || flight.task === "contract" || flight.task === "po" ? flight.task : null;
  const liveTask = liveKind ? { kind: liveKind, text: flight.live } : null;
  const panes = resultPanes({
    hasOrder: Boolean(snap?.draft),
    reports: (snap?.turns ?? []).flatMap((turn, index) => (
      turn.reportDraft ? [{ id: `report-${index}`, text: reportPaneText(turn), charts: turn.charts }] : []
    )),
    contracts: (snap?.turns ?? []).flatMap((turn, index) => (
      turn.contract ? [{ id: `contract-${index}`, filing: turn.contract }] : []
    )),
    charts: galleryCharts(snap?.turns ?? []),
    live: liveTask,
    pending: pendingKinds.length > 1 ? pendingKinds : [],
  });
  const paneKey = panes.map((pane) => pane.id).join("|");
  const [picked, setPicked] = useState<string | null>(null);
  const [panelOpen, setPanelOpen] = useState(true);
  const panelWanted = panelOpen && panes.length > 0;
  const panelMountedRef = useRef(false);
  const [panelMounted, setPanelMounted] = useState(false);
  const [panelShown, setPanelShown] = useState(false);
  const [panelAnim, setPanelAnim] = useState(false);
  useLayoutEffect(() => {
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (panelWanted) {
      panelMountedRef.current = true;
      setPanelMounted(true);
      if (reduce) {
        setPanelShown(true);
        setPanelAnim(false);
        return;
      }
      setPanelAnim(true);
      const frame = window.setTimeout(() => setPanelShown(true), 32);
      const done = window.setTimeout(() => setPanelAnim(false), 420);
      return () => {
        window.clearTimeout(frame);
        window.clearTimeout(done);
      };
    }
    setPanelShown(false);
    if (reduce || !panelMountedRef.current) {
      panelMountedRef.current = false;
      setPanelMounted(false);
      setPanelAnim(false);
      return;
    }
    setPanelAnim(true);
    const done = window.setTimeout(() => {
      panelMountedRef.current = false;
      setPanelMounted(false);
      setPanelAnim(false);
    }, 400);
    return () => window.clearTimeout(done);
  }, [panelWanted]);
  const panelWidthRef = useRef(480);
  const [panelWidth, setPanelWidth] = useState(() => {
    const saved = Number(localStorage.getItem("ka_account.panelWidth"));
    const width = Number.isFinite(saved) && saved >= 300 ? Math.round(saved) : 480;
    panelWidthRef.current = width;
    return width;
  });
  const seenPanes = useRef("");
  const seenChat = useRef<string | null>(null);
  useEffect(() => {
    if (seenChat.current !== sid) {
      seenChat.current = sid;
      seenPanes.current = "";
      setPanelOpen(true);
    }
    const ids = paneKey ? paneKey.split("|") : [];
    const previous = seenPanes.current ? seenPanes.current.split("|") : [];
    const added = ids.filter((id) => !previous.includes(id));
    seenPanes.current = paneKey;
    if (added.length) {
      setPicked(added[added.length - 1]);
      setPanelOpen(true);
    } else setPicked((current) => (current && ids.includes(current) ? current : ids.at(-1) ?? null));
  }, [paneKey, sid]);
  const activePane = panes.find((pane) => pane.id === picked) ?? panes.at(-1) ?? null;

  function openResult(id: string) {
    setPicked(id);
    setPanelOpen(true);
  }

  function focus(nextSid: string, next: Snap) {
    if (isForgotten(nextSid)) return;
    snaps.set(nextSid, next);
    sidRef.current = nextSid;
    setSid(nextSid);
    setSnap(next);
    setActiveChat(nextSid);
  }

  function commitSnap(id: string, next: Snap) {
    if (isForgotten(id)) return;
    snaps.set(id, next);
    if (sidRef.current === id) setSnap(next);
  }

  async function keepFailedTurn(
    chatId: string, ended: AgentRun, steps: Timeline, title: string | null, tags: string[],
  ) {
    const session = await api<SessionRow>(withUser(`/api/sessions/${chatId}`, userId));
    const next = fromSession(session, greeting(partnership));
    const saved = next.turns.some((turn) => turn.runId === ended.id);
    if (saved) {
      const last = [...next.turns].reverse().find((turn) => turn.runId === ended.id);
      if (last && hasTimeline(steps)) last.activity = steps;
    } else {
      const base = snaps.get(chatId);
      next.turns = [
        ...(base?.turns ?? next.turns),
        { role: "assistant", text: failedLine(ended), runId: ended.id, activity: steps },
      ];
    }
    commitSnap(chatId, {
      ...next,
      title: next.title ?? title,
      tags: next.tags.length ? next.tags : tags,
    });
  }

  async function withSavedTraces(turns: Turn[]): Promise<Turn[]> {
    if (!userId) return turns;
    const orgId = partnership.id;
    return Promise.all(turns.map(async (turn) => {
      if (turn.role !== "assistant" || !turn.runId) return turn;
      try {
        const events = await getRunEvents(turn.runId, orgId, userId);
        const steps = buildTimeline(events);
        return hasTimeline(steps) ? { ...turn, activity: steps } : turn;
      } catch {
        return turn;
      }
    }));
  }

  async function openExisting(id: string, seq: number) {
    const cached = snaps.get(id);
    if (cached) {
      if (seq === openSeq.current) focus(id, cached);
      return;
    }
    const session = await api<SessionRow>(withUser(`/api/sessions/${id}`, userId));
    if (seq !== openSeq.current) return;
    if (snaps.has(id)) {
      focus(id, snaps.get(id)!);
      return;
    }
    const next = fromSession(session, greeting(partnership));
    const turns = await withSavedTraces(next.turns);
    if (seq !== openSeq.current) return;
    focus(id, { ...next, turns });
  }

  async function startNew(seq: number) {
    if (!userId) throw new Error("先在左侧选一个用户。");
    const session = await postJson<SessionRow>("/api/sessions", {
      partnership_id: partnership.id,
      user_id: userId,
    });
    if (seq !== openSeq.current) return;
    const fresh: Snap = {
      turns: [{ role: "assistant", text: greeting(partnership) }],
      draft: null, gaps: [], stage: "gathering", confirmToken: null, route: "", title: null, tags: [],
    };
    focus(session.id, fresh);
    await desk.reloadSessions();
  }

  useEffect(() => onForgetChat((id) => {
    if (sidRef.current !== id) return;
    sidRef.current = null;
    setSid(null);
    setSnap(null);
  }), []);

  useEffect(() => {
    const jump = desk.jump;
    const key = `${partnership.id}:${userId}:${jump.n}:${jump.sid}`;
    if (bootKey.current === key) return;
    bootKey.current = key;
    const seq = ++openSeq.current;
    setBootError(null);
    const run = async () => {
      if (jump.n > 0 && jump.sid === "new") {
        // 先显示会话切换，避免网络耗时使点击看起来失效。
        sidRef.current = null;
        setSid(null);
        setActiveChat(null);
        setSnap({
          turns: [{ role: "assistant", text: "Opening…" }],
          draft: null, gaps: [], stage: "gathering", confirmToken: null, route: "", title: null, tags: [],
        });
        await startNew(seq);
        return;
      }
      if (jump.n > 0 && jump.sid) {
        await openExisting(jump.sid, seq);
        return;
      }
      if (!userId) throw new Error("先在左侧选一个用户。");
      const params = new URLSearchParams({ partnership_id: partnership.id, user_id: userId });
      const rows = await api<{ id: string }[]>(`/api/sessions?${params}`);
      if (seq !== openSeq.current) return;
      if (rows[0]) await openExisting(rows[0].id, seq);
      else await startNew(seq);
    };
    run().catch((err: Error) => {
      if (seq === openSeq.current) setBootError(err.message);
    });
    // 由跳转触发，使用当前合作关系。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [partnership.id, userId, desk.jump]);

  function onThreadScroll() {
    const el = threadRef.current;
    if (!el) return;
    if (scrollingSelf.current) {
      seenScrollTop.current = el.scrollTop;
      return;
    }
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (el.scrollTop < seenScrollTop.current - 1) stickToBottom.current = false;
    else if (distance < 48) stickToBottom.current = true;
    seenScrollTop.current = el.scrollTop;
  }

  useEffect(() => {
    const el = threadRef.current;
    if (!el) return;
    if (seenSid.current !== sid) {
      seenSid.current = sid;
      stickToBottom.current = true;
      seenTurns.current = 0;
    }
    const turns = snap?.turns;
    const count = turns?.length ?? 0;
    if (count > seenTurns.current && turns?.[count - 1]?.role === "user") stickToBottom.current = true;
    seenTurns.current = count;
    if (!stickToBottom.current) return;
    scrollingSelf.current = true;
    el.scrollTo({ top: el.scrollHeight });
    seenScrollTop.current = el.scrollTop;
    scrollingSelf.current = false;
  }, [sid, snap?.turns, flight.live, traceSteps]);

  useEffect(() => {
    const orgId = partnership.distributor_id;
    let cancelled = false;
    api<{ exhausted: boolean; message?: string | null }>(`/api/quota?org_id=${encodeURIComponent(orgId)}`)
      .then((body) => {
        if (cancelled) return;
        setOrgQuota(Boolean(body.exhausted));
        if (body.exhausted && body.message) setQuotaMessage(body.message);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [partnership.distributor_id]);

  const quotaSignal = { exhausted: orgQuota, scope: turnQuota, message: quotaMessage };
  const quotaText = quotaNotice(quotaSignal);
  const sendLocked = quotaLocked(quotaSignal);

  function noteQuota(run: AgentRun) {
    const scope = run.output_json?.quota_exhausted || run.error_json?.scope || null;
    const code = run.error_json?.code || null;
    const message = (run.error_json?.message || run.output_json?.quota_message || "").trim();
    if (message) setQuotaMessage(message);
    if (scope === "org" || (code === "QUOTA_EXCEEDED" && scope !== "run" && scope !== "route")) setOrgQuota(true);
    if (scope === "run" || scope === "route" || scope === "org") setTurnQuota(scope);
  }

  async function send(message: string, attached?: File[]) {
    const chatId = sidRef.current;
    const baseSnap = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !baseSnap || isChatBusy(chatId) || sendLocked) return;
    const chosen = attached ?? flightOf(chatId).files;
    const trimmed = message.trim();
    if (!trimmed && chosen.length === 0) return;
    const stop = new AbortController();
    stops.current.set(chatId, stop);
    setAttachNote(null);
    patchFlight(chatId, {
      busy: true, streaming: true, runId: null, error: null, approvalTool: null,
      draft: "", files: [], live: "", generationId: null, task: null, tasks: [],
      steps: EMPTY_TIMELINE, queue: null,
    });
    const maxImages = desk.meta?.max_images;
    const images: string[] = [];
    const documents: { name: string; data: string }[] = [];
    for (const file of chosen) {
      const ext = fileExt(file.name);
      if (CHAT_IMAGE_EXTS.has(ext)) {
        if (maxImages != null && images.length < maxImages) images.push(await readDataUrl(file));
      } else if (CHAT_DOC_EXTS.has(ext) && documents.length < 2) {
        documents.push({ name: file.name, data: await readDataUrl(file) });
      }
    }
    const userTurn: Turn = { role: "user", text: trimmed, images, files: documents.map((d) => d.name) };
    const base: Snap = { ...baseSnap, turns: [...baseSnap.turns, userTurn] };
    commitSnap(chatId, base);
    let steps: Timeline = EMPTY_TIMELINE;
    let title = base.title;
    let tags = base.tags;
    let committed = false;
    let parkedTool: string | null = null;
    try {
      if (!userId) throw new Error("先在左侧选一个用户。");
      const created = await createChatRun(chatId, userId, {
        message: trimmed,
        images,
        attachments: documents.map((d) => d.name),
        files: documents,
      }, stop.signal);
      const runId = created.run_id;
      patchFlight(chatId, { runId });
      if (!runId || !userId) throw new Error("run was not created");
      const ended = await followRun(runId, partnership.id, userId, stop.signal, (events, run) => {
        steps = buildTimeline(events, { status: run.status, now: Date.now() });
        patchFlight(chatId, {
          steps,
          queue: holdingLine(
            run.status,
            run.queue_ahead,
            hasTimeline(steps),
            Boolean(run.output_json?.text),
          ),
          ...liveReply(flightOf(chatId), run.output_json, events),
        });
        parkedTool = waitingToolName(events) ?? parkedTool;
      });
      if (ended.status === "cancelled") {
        committed = true;
        return;
      }
      if (ended.status === "failed") {
        if (ended.error_json?.code === "QUOTA_EXCEEDED") noteQuota(ended);
        await keepFailedTurn(chatId, ended, steps, title, tags);
        committed = true;
        return;
      }
      if (ended.status === "waiting_for_user") {
        committed = true;
        patchFlight(chatId, { approvalTool: parkedTool ?? "这个工具" });
        return;
      }
      noteQuota(ended);
      const session = await api<SessionRow>(withUser(`/api/sessions/${chatId}`, userId));
      const next = fromSession(session, greeting(partnership));
      const last = next.turns[next.turns.length - 1];
      if (last?.role === "assistant" && hasTimeline(steps)) last.activity = steps;
      commitSnap(chatId, { ...next, title: next.title ?? title, tags: next.tags.length ? next.tags : tags });
      committed = true;
    } catch (err) {
      if (err instanceof ApiError && err.code === "QUOTA_EXCEEDED") {
        setOrgQuota(true);
        committed = true;
      }
      // 取消或离开页面时跳过发送失败提示。
      if (!committed && !(err instanceof Error && err.name === "AbortError")) {
        patchFlight(chatId, { error: err instanceof Error ? err.message : "send failed" });
      }
    } finally {
      stops.current.delete(chatId);
      patchFlight(chatId, { busy: false, streaming: false, live: "", generationId: null, task: null, tasks: [] });
    }
    void desk.reloadSessions().catch(() => undefined);
  }

  async function resumeApproval(decision: "confirm" | "skip") {
    const chatId = sidRef.current;
    if (!chatId || !userId) return;
    const current = flightOf(chatId);
    const runId = current.runId;
    if (!runId || current.busy) return;
    const stop = new AbortController();
    stops.current.set(chatId, stop);
    patchFlight(chatId, { busy: true, streaming: true, error: null });
    let steps: Timeline = current.steps;
    let parkedTool = current.approvalTool;
    let committed = false;
    try {
      await resumeRun(runId, partnership.id, userId, {
        message: decision === "skip" ? "跳过" : "确认",
        decision,
      });
      const ended = await followRun(runId, partnership.id, userId, stop.signal, (events, run) => {
        steps = buildTimeline(events, { status: run.status, now: Date.now() });
        patchFlight(chatId, {
          steps,
          queue: holdingLine(
            run.status,
            run.queue_ahead,
            hasTimeline(steps),
            Boolean(run.output_json?.text),
          ),
          ...liveReply(flightOf(chatId), run.output_json, events),
        });
        parkedTool = waitingToolName(events) ?? parkedTool;
      });
      if (ended.status === "cancelled") {
        committed = true;
        patchFlight(chatId, { approvalTool: null });
        return;
      }
      if (ended.status === "failed") {
        if (ended.error_json?.code === "QUOTA_EXCEEDED") noteQuota(ended);
        const base = snaps.get(chatId);
        await keepFailedTurn(chatId, ended, steps, base?.title ?? null, base?.tags ?? []);
        committed = true;
        patchFlight(chatId, { approvalTool: null });
        return;
      }
      if (ended.status === "waiting_for_user") {
        committed = true;
        patchFlight(chatId, { approvalTool: parkedTool ?? "这个工具" });
        return;
      }
      noteQuota(ended);
      const session = await api<SessionRow>(withUser(`/api/sessions/${chatId}`, userId));
      const next = fromSession(session, greeting(partnership));
      const last = next.turns[next.turns.length - 1];
      if (last?.role === "assistant" && hasTimeline(steps)) last.activity = steps;
      const base = snaps.get(chatId);
      commitSnap(chatId, {
        ...next,
        title: next.title ?? base?.title ?? null,
        tags: next.tags.length ? next.tags : (base?.tags ?? []),
      });
      committed = true;
      patchFlight(chatId, { approvalTool: null });
    } catch (err) {
      if (!committed && !(err instanceof Error && err.name === "AbortError")) {
        patchFlight(chatId, { error: err instanceof Error ? err.message : "send failed" });
      }
    } finally {
      stops.current.delete(chatId);
      patchFlight(chatId, { busy: false, streaming: false, live: "", generationId: null, task: null, tasks: [] });
    }
    void desk.reloadSessions().catch(() => undefined);
  }

  async function cancelTurn() {
    const chatId = sidRef.current;
    if (!chatId) return;
    const runId = flightOf(chatId).runId;
    if (runId && userId) {
      try {
        await cancelRun(runId, partnership.id, userId);
      } catch (err) {
        patchFlight(chatId, { error: err instanceof Error ? err.message : "cancel failed" });
      }
    }
    stops.current.get(chatId)?.abort();
  }

  async function confirm() {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !current?.confirmToken || isChatBusy(chatId)) return;
    patchFlight(chatId, { busy: true, error: null });
    try {
      const result = await postJson<{ state: string; message?: string; draft?: Draft | null; po_id?: string }>(
        withUser(`/api/sessions/${chatId}/confirm`, userId),
        { token: current.confirmToken },
      );
      const placed = result.state === "submitted" || (result.state === "done" && Boolean(result.po_id));
      const textOut = placed || result.state === "changed"
        ? (result.message ?? "")
        : `Confirm: ${result.state}.`;
      const next: Snap = {
        ...current,
        turns: [...current.turns, { role: "assistant", text: textOut }],
        stage: placed ? "submitted" : result.state === "changed" ? "gathering" : current.stage,
        draft: placed || result.state === "changed" ? (result.draft ?? null) : current.draft,
        gaps: placed || result.state === "changed" ? result.draft?.gaps ?? [] : current.gaps,
        confirmToken: null,
      };
      commitSnap(chatId, next);
      await desk.reloadSessions();
    } catch (err) {
      patchFlight(chatId, { error: err instanceof Error ? err.message : "confirm failed" });
    } finally {
      patchFlight(chatId, { busy: false });
    }
  }

  function updateTurn(index: number, patch: Partial<Turn>) {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !current || !current.turns[index]) return;
    commitSnap(chatId, {
      ...current,
      turns: current.turns.map((turn, i) => (i === index ? { ...turn, ...patch } : turn)),
    });
  }

  async function removeChart(historyIndex: number, chartId: string) {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !current || !userId) return;
    const previous = current.turns;
    commitSnap(chatId, {
      ...current,
      turns: current.turns.map((turn) => (
        turn.historyIndex === historyIndex ? withoutChart(turn, chartId) : turn
      )),
    });
    try {
      await postJson(withUser(`/api/sessions/${chatId}/charts/drop`, userId), {
        history_index: historyIndex,
        chart_id: chartId,
      });
    } catch (err) {
      const latest = snaps.get(chatId);
      if (latest) commitSnap(chatId, { ...latest, turns: previous });
      patchFlight(chatId, { error: err instanceof Error ? err.message : "could not remove the chart" });
    }
  }

  async function confirmContract(filing: ContractFiling) {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !current || !filing.pending_id || isChatBusy(chatId)) return;
    const turn = current.turns.find((item) => item.contract?.pending_id === filing.pending_id);
    const action = contractSaveAction({
      saved: Boolean(filing.confirmed),
      filing,
      baseline: turn?.contractBaseline,
    });
    if (!action.enabled) return;
    patchFlight(chatId, { busy: true, error: null });
    try {
      const result = await postJson<{ contract_id: string; contract: ContractFiling; message: string }>(
        withUser(`/api/sessions/${chatId}/confirm-contract`, userId),
        { pending_id: filing.pending_id, filing },
      );
      const saved = contractFiling(result.contract) ?? filing;
      const latest = snaps.get(chatId) ?? current;
      commitSnap(chatId, {
        ...latest,
        turns: [
          ...latest.turns.map((turn) => (
            turn.contract?.pending_id === filing.pending_id
              ? { ...turn, contract: saved, contractBaseline: saved }
              : turn
          )),
          { role: "assistant", text: result.message },
        ],
      });
    } catch (err) {
      patchFlight(chatId, { error: err instanceof Error ? err.message : "confirm failed" });
    } finally {
      patchFlight(chatId, { busy: false });
    }
  }

  async function confirmReport(index: number) {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    const turn = current?.turns[index];
    if (!chatId || !current || !turn?.reportPendingId || isChatBusy(chatId)) return;
    const text = reportPaneText(turn);
    const title = turn.reportTitle || "";
    const action = reportSaveAction({
      saved: Boolean(turn.reportId),
      title,
      text,
      baselineTitle: turn.reportBaselineTitle,
      baselineText: turn.reportBaselineText,
    });
    if (!action.enabled) return;
    const charts = (turn.charts ?? []).map((chart) => ({
      id: chart.id, title: chart.title, subtitle: chart.subtitle, echarts_option: chart.option,
    }));
    patchFlight(chatId, { busy: true, error: null });
    try {
      const result = await postJson<{ id: string; title: string; message: string }>(
        withUser(`/api/sessions/${chatId}/confirm-report`, userId),
        { pending_id: turn.reportPendingId, title, text, charts },
      );
      const latest = snaps.get(chatId) ?? current;
      commitSnap(chatId, {
        ...latest,
        turns: [
          ...latest.turns.map((item, i) => (
            i === index ? {
              ...item,
              text,
              reportTitle: result.title,
              reportId: result.id,
              reportBaselineTitle: result.title,
              reportBaselineText: text,
            } : item
          )),
          { role: "assistant", text: result.message },
        ],
      });
    } catch (err) {
      patchFlight(chatId, { error: err instanceof Error ? err.message : "confirm failed" });
    } finally {
      patchFlight(chatId, { busy: false });
    }
  }

  function markFeedback(logId: number, feedback: "good" | "bad") {
    const chatId = sidRef.current;
    const current = chatId ? snaps.get(chatId) : undefined;
    if (!chatId || !current) return;
    commitSnap(chatId, {
      ...current,
      turns: current.turns.map((turn) => (
        turn.dataQuery?.logId === logId ? { ...turn, dataQuery: { ...turn.dataQuery, feedback } } : turn
      )),
    });
  }

  const showPanel = panelMounted;
  const livePane = liveKind === "report"
    ? panes.find((pane) => pane.id === "report-live")
    : liveKind === "contract"
      ? panes.find((pane) => pane.id === "contract-live")
      : liveKind === "po"
        ? panes.find((pane) => pane.kind === "order")
        : undefined;
  const artifactIndex = activePane?.kind === "report" || activePane?.kind === "contract"
    ? paneIndex(activePane.id, activePane.kind === "report" ? "report-" : "contract-")
    : null;
  const artifactTurn = artifactIndex != null ? snap?.turns[artifactIndex] : undefined;
  const reportNotes = activePane?.kind === "report" ? artifactTurn?.webNotes : undefined;
  const reportTitle = artifactTurn?.reportTitle || "";
  const layoutStyle: CSSProperties | undefined = showPanel
    ? { "--result-width": `${panelWidth}px` } as CSSProperties
    : undefined;

  function startResize(event: ReactPointerEvent<HTMLDivElement>) {
    event.preventDefault();
    const layout = event.currentTarget.closest(".chat-stage");
    if (!(layout instanceof HTMLElement)) return;
    const startX = event.clientX;
    const startW = panelWidthRef.current;
    const max = Math.max(300, Math.round(layout.clientWidth * 0.72));
    const move = (ev: PointerEvent) => {
      const next = Math.round(Math.min(max, Math.max(300, startW + startX - ev.clientX)));
      panelWidthRef.current = next;
      setPanelWidth(next);
    };
    const stop = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
      localStorage.setItem("ka_account.panelWidth", String(panelWidthRef.current));
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  }

  const userName = desk.user?.name;
  return (
    <div className={`chat-layout${panelShown ? " with-result" : ""}${panelAnim ? " result-anim" : ""}`} style={layoutStyle}>
      <header className="context-strip">
        <div className="context-id">
          <span className="dot" aria-hidden="true" />
          <strong>{partnership.brand_name} · {partnership.distributor_name}</strong>
          <span className="chip">Ships to {partnership.ship_to_country || "—"}</span>
        </div>
        <div className="context-meta">
          {partnership.currency && (
            <span className="context-currency">
              <span className="material-symbols-outlined" aria-hidden="true">currency_exchange</span>
              {partnership.currency}
            </span>
          )}
          {userName && <span>{userName}</span>}
          {snap?.route && <span className="route">{snap.route}</span>}
        </div>
      </header>
      <div className="chat-stage">
      <section className="thread-col">
        {(bootError || flight.error) && <div className="error">{bootError || flight.error}</div>}
        <div className="thread" ref={threadRef} onScroll={onThreadScroll}>
          {snap?.turns.map((turn, index) => {
            const ownCharts = galleryCharts([turn]);
            const links = [
              turn.order ? panes.find((item) => item.kind === "order" && !item.pending) : undefined,
              turn.reportDraft ? panes.find((item) => item.id === `report-${index}`) : undefined,
              turn.contract ? panes.find((item) => item.id === `contract-${index}`) : undefined,
              ownCharts.length ? panes.find((item) => item.kind === "charts") : undefined,
            ].flatMap((item) => (item ? [item] : []));
            return (
            <div className={`turn ${turn.role}`} key={index}>
              {turn.role === "assistant" && (
                <div className="avatar bot" aria-hidden="true">
                  <span className="material-symbols-outlined">smart_toy</span>
                </div>
              )}
              <div className="bubble">
                <div className="bubble-meta">
                  <span className="bubble-who">{turn.role === "assistant" ? "KA Account" : (userName || "You")}</span>
                  {turn.role === "assistant" && turn.runId && (
                    <Link className="run-jump" to={`/run-data?run_id=${encodeURIComponent(turn.runId)}&view=timeline`}>时间线</Link>
                  )}
                </div>
                {hasTimeline(turn.activity) && turn.activity && (
                  <ActivityTimeline timeline={turn.activity} />
                )}
                {turn.role === "assistant"
                  ? (turn.text
                    ? <Markdown text={turn.text} charts={turn.reportBody ? turn.queryCharts : turn.charts} />
                    : null)
                  : <p>{turn.text}</p>}
                {links.map((pane) => (
                  <button type="button" className="result-link" key={pane.id} onClick={() => openResult(pane.id)}>{resultLink(pane.label)}</button>
                ))}
                {turn.webNotes && turn.webNotes.length > 0 && (
                  <div className="refs">
                    <div className="refs-label">参考资料：</div>
                    {turn.webNotes.map((note, noteIndex) => (
                      <div className="source" key={`${noteIndex}-${note}`}>[{noteIndex + 1}] {note}</div>
                    ))}
                  </div>
                )}
                {turn.files?.map((name) => <div className="who" key={name}>📎 {name}</div>)}
                {turn.images?.map((src) => <img key={src.slice(0, 32)} alt="" src={src} />)}
                {turn.sources?.map((source) => (
                  <div className="source" key={source.n}>[{source.n}] {source.source}</div>
                ))}
                {turn.warnings?.map((warning) => <div className="warn" key={warning}>⚠ {warning}</div>)}
                {turn.role === "assistant" && turn.dataQuery && sid && (
                  <DataRating
                    sid={sid}
                    userId={userId}
                    query={turn.dataQuery}
                    onSaved={(feedback) => markFeedback(turn.dataQuery!.logId, feedback)}
                  />
                )}
              </div>
              {turn.role === "user" && (
                <div className="avatar user" aria-hidden="true">{personMark(userName)}</div>
              )}
            </div>
            );
          })}
          {((flight.streaming && (hasTimeline(traceSteps) || flight.queue || flight.live || liveKind))
            || (!flight.streaming && Boolean(flight.error) && hasTimeline(traceSteps))) && (
            <div className="turn assistant">
              <div className="avatar bot" aria-hidden="true">
                <span className="material-symbols-outlined">smart_toy</span>
              </div>
              <div className="bubble">
                <div className="bubble-meta">
                  <span className="bubble-who">KA Account</span>
                  {flight.runId && (
                    <Link className="run-jump" to={`/run-data?run_id=${encodeURIComponent(flight.runId)}&view=timeline`}>时间线</Link>
                  )}
                </div>
                {(hasTimeline(traceSteps) || flight.queue) && (
                  <ActivityTimeline timeline={traceSteps} queue={flight.queue} />
                )}
                {flight.live ? <Markdown text={flight.live} /> : null}
                {livePane
                  ? <button type="button" className="result-link" onClick={() => openResult(livePane.id)}>{resultLink(livePane.label)}</button>
                  : null}
              </div>
            </div>
          )}
        </div>
        {flight.approvalTool && !flight.streaming && (
          <div className="confirm-bar">
            <span>要执行 {flight.approvalTool} 吗？</span>
            <button className="btn" type="button" disabled={flight.busy} onClick={() => void resumeApproval("skip")}>跳过</button>
            <button className="btn-primary" type="button" disabled={flight.busy} onClick={() => void resumeApproval("confirm")}>确认</button>
          </div>
        )}
        <form
          className="composer"
          onSubmit={(event) => {
            event.preventDefault();
            if (flight.approvalTool || sendLocked) return;
            void send(flight.draft);
          }}
        >
          <div className="composer-box">
          <textarea
            value={flight.draft}
            disabled={sendLocked}
            placeholder={sendLocked ? (quotaText || "") : "下单、提问，或附上协议（PDF / Word）…"}
            onCompositionStart={() => {
              composing.current = true;
            }}
            onCompositionEnd={() => {
              composing.current = false;
            }}
            onChange={(event) => {
              if (sid) patchFlight(sid, { draft: event.target.value });
            }}
            onKeyDown={(event) => {
              if (event.key !== "Enter" || event.shiftKey) return;
              // 兼容输入法回车事件在 Chrome 和 Safari 上的差异。
              const native = event.nativeEvent;
              if (native.isComposing || native.keyCode === 229 || composing.current || sendLocked) return;
              event.preventDefault();
              void send(flight.draft);
            }}
          />
          <div className="composer-tools">
            <div className="composer-tools-left">
            <label className="icon-btn" aria-label="Attach" title="Attach">
              <span className="material-symbols-outlined" aria-hidden="true">attach_file</span>
              <input
                type="file"
                multiple
                hidden
                disabled={sendLocked}
                accept=".png,.jpg,.jpeg,.webp,.pdf,.docx,.txt,.md"
                onChange={(event) => {
                  const picked = [...(event.target.files ?? [])];
                  event.target.value = "";
                  if (!sid) return;
                  const maxImages = desk.meta?.max_images;
                  if (maxImages == null) {
                    patchFlight(sid, { files: picked });
                    return;
                  }
                  const clipped = clipAttachedFiles(picked, maxImages);
                  setAttachNote(clipped.overflow ? `不能再上传图片了，一次最多 ${maxImages} 张` : null);
                  patchFlight(sid, { files: clipped.files });
                }}
              />
            </label>
            {flight.files.length > 0 && (
              <span className="file-chips">{flight.files.map((file) => file.name).join(", ")}</span>
            )}
            </div>
            {flight.streaming ? (
              <button className="btn-stop" type="button" aria-label="取消" onClick={() => void cancelTurn()}>
                <StopIcon />
              </button>
            ) : (
              <button className="btn-send" type="submit" aria-label="Send" disabled={sendLocked || flight.busy || !sid || Boolean(flight.approvalTool)}>
                <span className="material-symbols-outlined" aria-hidden="true">arrow_upward</span>
              </button>
            )}
          </div>
          </div>
          {quotaText && <div className="warn">{quotaText}</div>}
          {attachNote && <div className="warn">{attachNote}</div>}
        </form>
      </section>
      {showPanel && (
        <div className={`result-dock${panelShown ? " open" : ""}`} inert={panelShown ? undefined : true}>
        <div
          className="result-resize"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整侧栏宽度"
          onPointerDown={startResize}
        />
        <aside className="result-float" aria-hidden={panelShown ? undefined : true}>
          <div className="result-bar">
            <Tabs labels={panes.map((pane) => pane.label)} value={activePane?.label ?? ""} onChange={(label) => {
              const pane = panes.find((item) => item.label === label);
              if (pane) setPicked(pane.id);
            }} />
            <button type="button" className="result-close" aria-label="关闭" onClick={() => setPanelOpen(false)}>×</button>
          </div>
          <div className="panel">
            {activePane?.kind === "order" && (
              activePane.pending
                ? <p className="muted">正在整理采购单…</p>
                : (
                  <>
                    <DraftView draft={snap?.draft ?? null} submitted={snap?.stage === "submitted"} />
                    {snap?.gaps.filter(gap => !gap.kind || detailedGaps.has(gap.kind)).map((gap, index) => (
                      <div key={index}>
                        <div className="warn">{gap.message}</div>
                        <div className="actions">
                          {gap.candidates?.map((candidate) => (
                            <button key={candidate.sku} className="btn" type="button" onClick={() => void send(`I mean: ${candidate.name}`, [])}>
                              {candidate.name}
                            </button>
                          ))}
                        </div>
                      </div>
                    ))}
                    {snap?.stage === "confirm" && snap.confirmToken && (
                      <button className="btn-primary" type="button" disabled={flight.busy} onClick={() => void confirm()}>
                        确认下单
                      </button>
                    )}
                  </>
                )
            )}
            {activePane?.kind === "report" && (
              activePane.pending
                ? <p className="muted">正在写报告…</p>
                : (
                  <ReportEditor
                    paneId={activePane.id}
                    text={activePane.text}
                    title={reportTitle}
                    charts={activePane.charts}
                    notes={reportNotes}
                    saved={Boolean(artifactTurn?.reportId)}
                    baselineTitle={artifactTurn?.reportBaselineTitle}
                    baselineText={artifactTurn?.reportBaselineText}
                    canSave={Boolean(artifactTurn?.reportPendingId)}
                    busy={flight.busy}
                    onTitle={(title) => { if (artifactIndex != null) updateTurn(artifactIndex, { reportTitle: title }); }}
                    onText={(text) => {
                      if (artifactIndex == null) return;
                      const turn = snap?.turns[artifactIndex];
                      if (turn) updateTurn(artifactIndex, reportTextPatch(turn, text));
                    }}
                    onConfirm={() => { if (artifactIndex != null) void confirmReport(artifactIndex); }}
                  />
                )
            )}
            {activePane?.kind === "contract" && activePane.filing?.pending_id && (
              <ContractEditor
                filing={activePane.filing}
                baseline={artifactTurn?.contractBaseline}
                busy={flight.busy}
                onChange={(filing) => { if (artifactIndex != null) updateTurn(artifactIndex, { contract: filing }); }}
                onConfirm={() => { if (activePane.filing) void confirmContract(activePane.filing); }}
              />
            )}
            {activePane?.kind === "contract" && !activePane.filing?.pending_id && (
              <ContractResult filing={activePane.filing} pending={activePane.pending} />
            )}
            {activePane?.kind === "charts" && (
              <div className="result-doc">
                {activePane.charts.map((chart, index) => (
                  <ReportFigure
                    key={`${chart.historyIndex ?? "x"}-${index}-${chart.id}`}
                    chart={chart}
                    onRemove={chart.historyIndex == null ? undefined : () => { void removeChart(chart.historyIndex!, chart.id); }}
                  />
                ))}
              </div>
            )}
          </div>
        </aside>
        </div>
      )}
      </div>
    </div>
  );
}

function DataRating({
  sid, userId, query, onSaved,
}: {
  sid: string;
  userId: string;
  query: DataQueryMark;
  onSaved: (feedback: "good" | "bad") => void;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [sql, setSql] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (query.feedback) {
    return <div className="source">{query.feedback === "good" ? "Marked right" : "Marked wrong"}</div>;
  }

  async function send(feedback: "good" | "bad") {
    setBusy(true);
    setError(null);
    try {
      await postJson(withUser(`/api/sessions/${sid}/data-feedback`, userId), {
        log_id: query.logId,
        feedback,
        reason: feedback === "bad" ? reason : null,
        corrected_sql: feedback === "bad" ? sql : null,
      });
      onSaved(feedback);
    } catch (err) {
      setError(err instanceof Error ? err.message : "could not save");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rate">
      <button type="button" className="btn" disabled={busy} onClick={() => void send("good")}>Looks right</button>
      <button type="button" className="btn" disabled={busy} onClick={() => setOpen(true)}>Wrong</button>
      {open && (
        <>
          <textarea
            className="rate-note"
            value={reason}
            placeholder="What was wrong (optional)"
            onChange={(event) => setReason(event.target.value)}
          />
          <textarea
            className="rate-note"
            value={sql}
            placeholder="Corrected SQL (optional)"
            onChange={(event) => setSql(event.target.value)}
          />
          <button type="button" className="btn-primary" disabled={busy} onClick={() => void send("bad")}>Save</button>
        </>
      )}
      {error && <div className="warn">{error}</div>}
    </div>
  );
}

function ReportEditor({
  paneId, text, title, charts, notes, saved, baselineTitle, baselineText, canSave, busy, onTitle, onText, onConfirm,
}: {
  paneId: string;
  text: string;
  title: string;
  charts?: ReportChart[];
  notes?: string[];
  saved: boolean;
  baselineTitle?: string;
  baselineText?: string;
  canSave: boolean;
  busy: boolean;
  onTitle: (title: string) => void;
  onText: (text: string) => void;
  onConfirm: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const textRef = useRef<HTMLTextAreaElement>(null);
  useEffect(() => { setEditing(false); }, [paneId]);
  useLayoutEffect(() => {
    const el = textRef.current;
    if (!editing || !el) return;
    el.style.height = "0px";
    el.style.height = `${el.scrollHeight}px`;
  }, [editing, text, paneId]);
  const saveAction = reportSaveAction({ saved, title, text, baselineTitle, baselineText });
  const showTitle = Boolean(title) || canSave;
  return (
    <div className="result-doc">
      <div className="report-scroll">
        {showTitle && (
          <div className="report-head">
            {editing
              ? (
                <input
                  className="report-title"
                  value={title}
                  placeholder="报告标题"
                  disabled={busy}
                  onChange={(event) => onTitle(event.target.value)}
                />
              )
              : <h1 className="report-title">{title}</h1>}
            {canSave && (
              <button
                className="icon-btn report-edit-btn"
                type="button"
                aria-label={editing ? "完成修改" : "修改报告"}
                disabled={busy}
                onClick={() => setEditing((on) => !on)}
              >
                <span className="material-symbols-outlined" aria-hidden="true">{editing ? "check" : "edit"}</span>
              </button>
            )}
          </div>
        )}
        {editing
          ? (
            <textarea
              ref={textRef}
              className="report-edit"
              value={text}
              disabled={busy}
              onChange={(event) => onText(event.target.value)}
            />
          )
          : <Markdown text={text} charts={charts} prose />}
        {notes && notes.length > 0 && (
          <section className="report-refs">
            <h2>参考资料</h2>
            {notes.map((note, noteIndex) => (
              <p key={`${noteIndex}-${note}`}>[{noteIndex + 1}] {note}</p>
            ))}
          </section>
        )}
      </div>
      {canSave && (
        <div className="confirm-bar">
          <button className="btn-primary" type="button" disabled={busy || !saveAction.enabled} onClick={onConfirm}>
            {saveAction.label}
          </button>
        </div>
      )}
    </div>
  );
}

type DiscountRule = NonNullable<ContractFiling["discount_rules"]>[number];
type DiscountTier = NonNullable<NonNullable<DiscountRule["tiers"]>>[number];

function numOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

function ContractEditor({
  filing, baseline, busy, onChange, onConfirm,
}: {
  filing: ContractFiling;
  baseline?: ContractFiling;
  busy: boolean;
  onChange: (filing: ContractFiling) => void;
  onConfirm: () => void;
}) {
  const saveAction = contractSaveAction({ saved: Boolean(filing.confirmed), filing, baseline });
  const rules = filing.discount_rules ?? [];
  const moqs = filing.moqs ?? [];
  const prices = filing.price_list ?? [];
  const territories = filing.territories ?? [];
  const setRule = (index: number, patch: DiscountRule) => {
    onChange({ ...filing, discount_rules: rules.map((rule, i) => (i === index ? patch : rule)) });
  };
  return (
    <div className="result-doc contract-drawer">
      <div className="contract-scroll">
        <h2 className="contract-kicker">
          <span className="contract-dot" aria-hidden="true" />
          合同解析详情
          <span className="contract-badge">{filing.confirmed ? "已归档" : "待确认"}</span>
        </h2>
        <section className="contract-section">
          <h3>基本合同档案</h3>
          <div className="contract-card">
            <div className="contract-file">
              <span className="contract-file-mark">{fileMark(filing.file_name)}</span>
              <input
                className="contract-file-name"
                value={filing.title ?? ""}
                disabled={busy}
                aria-label="标题"
                onChange={(event) => onChange({ ...filing, title: event.target.value })}
              />
            </div>
            <div className="contract-meta">
              <label>协议类型
                <input value={filing.contract_type ?? ""} disabled={busy} onChange={(event) => onChange({ ...filing, contract_type: event.target.value })} />
              </label>
              <label>合作有效期
                <span className="edit-row">
                  <input value={filing.term_start_date ?? ""} disabled={busy} placeholder="YYYY-MM-DD" aria-label="开始" onChange={(event) => onChange({ ...filing, term_start_date: event.target.value })} />
                  <input value={filing.term_end_date ?? ""} disabled={busy} placeholder="YYYY-MM-DD" aria-label="结束" onChange={(event) => onChange({ ...filing, term_end_date: event.target.value })} />
                </span>
              </label>
              <label>自动续约
                <select
                  value={filing.auto_renewal === true ? "yes" : filing.auto_renewal === false ? "no" : ""}
                  disabled={busy}
                  onChange={(event) => onChange({
                    ...filing,
                    auto_renewal: event.target.value === "yes" ? true : event.target.value === "no" ? false : null,
                  })}
                >
                  <option value="">未知</option>
                  <option value="yes">自动续约</option>
                  <option value="no">不自动续约</option>
                </select>
              </label>
              <label>排他性
                <input value={filing.exclusivity_type ?? ""} disabled={busy} onChange={(event) => onChange({ ...filing, exclusivity_type: event.target.value })} />
              </label>
              {commercialFields.map(([key, label]) => filing[key] && (
                <label className="contract-span" key={key}>
                  {label}
                  <select disabled={busy} value={filing[key] ?? ""} onChange={() => onChange({ ...filing, [key]: null })}>
                    <option value={filing[key] ?? ""}>{termText(filing[key])}</option>
                    <option value="">移除此条款</option>
                  </select>
                  <small>{filing.term_quotes?.[key]}</small>
                </label>
              ))}
              <label className="contract-span">授权区域
                <textarea value={filing.territory_text ?? ""} disabled={busy} onChange={(event) => onChange({ ...filing, territory_text: event.target.value })} />
              </label>
            </div>
          </div>
          {filing.skipped && filing.skipped.length > 0 && <div className="warn">Skipped: {filing.skipped.join("; ")}</div>}
        </section>
        <section className="contract-section">
          <div className="contract-section-head">
            <h3>折扣梯度规则</h3>
            <span className="contract-count">{rules.length} 项方案</span>
            <button className="contract-add" type="button" disabled={busy} onClick={() => onChange({ ...filing, discount_rules: [...rules, { title: "", tiers: [blankTier()] }] })}>添加规则方案</button>
          </div>
          {rules.length === 0 && <p className="muted">没有提取到折扣。</p>}
          {rules.map((rule, index) => (
            <article className="contract-schedule" key={index}>
              <div className="contract-schedule-head">
                <label>方案
                  <input value={rule.title ?? ""} disabled={busy} onChange={(event) => setRule(index, { ...rule, title: event.target.value })} />
                </label>
                <label>条款定位
                  <input value={rule.section_reference ?? ""} disabled={busy} onChange={(event) => setRule(index, { ...rule, section_reference: event.target.value })} />
                </label>
                <label>适用范围
                  <input value={rule.applies_per ?? ""} disabled={busy} onChange={(event) => setRule(index, { ...rule, applies_per: event.target.value })} />
                </label>
                <label>计提基准
                  <input value={rule.basis ?? ""} disabled={busy} onChange={(event) => setRule(index, { ...rule, basis: event.target.value })} />
                </label>
              </div>
              <table>
                <thead>
                  <tr>
                    <th>起始</th>
                    <th>截止</th>
                    <th>折扣 %</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {(rule.tiers ?? []).map((tier, tierIndex) => (
                    <tr key={tierIndex}>
                      <td><input className="contract-cell" value={tier.from_container ?? ""} disabled={busy} aria-label="起始" onChange={(event) => setRule(index, { ...rule, tiers: replaceAt(rule.tiers, tierIndex, { ...tier, from_container: numOrNull(event.target.value) }) })} /></td>
                      <td><input className="contract-cell" value={tier.to_container ?? ""} disabled={busy} placeholder="∞" aria-label="截止" onChange={(event) => setRule(index, { ...rule, tiers: replaceAt(rule.tiers, tierIndex, { ...tier, to_container: numOrNull(event.target.value) }) })} /></td>
                      <td><input className="contract-cell" value={tier.discount_percent ?? ""} disabled={busy} aria-label="折扣" onChange={(event) => setRule(index, { ...rule, tiers: replaceAt(rule.tiers, tierIndex, { ...tier, discount_percent: numOrNull(event.target.value) }) })} /></td>
                      <td><button className="contract-remove" type="button" disabled={busy} onClick={() => setRule(index, { ...rule, tiers: (rule.tiers ?? []).filter((_, i) => i !== tierIndex) })}>移除</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <button className="contract-add" type="button" disabled={busy} onClick={() => setRule(index, { ...rule, tiers: [...(rule.tiers ?? []), blankTier()] })}>添加阶梯</button>
            </article>
          ))}
        </section>
        <section className="contract-section">
          <div className="contract-section-head">
            <h3>最低起订量</h3>
            <span className="contract-count">{moqs.length} 项</span>
            <button className="contract-add" type="button" disabled={busy} onClick={() => onChange({ ...filing, moqs: [...moqs, { quantity: null, unit: "", applies_per: "per_order" }] })}>新增规则</button>
          </div>
          {moqs.length === 0 ? <p className="muted">没有提取到起订量。</p> : (
            <div className="contract-table-card">
              <table className="contract-pair">
                <colgroup>
                  <col className="c1" />
                  <col className="c2" />
                  <col className="c3" />
                  <col className="c4" />
                  <col className="c5" />
                </colgroup>
                <thead>
                  <tr><th>SKU</th><th>适用</th><th>数量</th><th>单位</th><th /></tr>
                </thead>
                <tbody>
                  {moqs.map((row, index) => (
                    <tr key={index}>
                      <td><input className="contract-cell" value={String(row.sku ?? "")} disabled={busy} aria-label="SKU" onChange={(event) => onChange({ ...filing, moqs: replaceAt(moqs, index, { ...row, sku: event.target.value }) })} /></td>
                      <td><input className="contract-cell" value={String(row.applies_per ?? "")} disabled={busy} aria-label="适用" onChange={(event) => onChange({ ...filing, moqs: replaceAt(moqs, index, { ...row, applies_per: event.target.value }) })} /></td>
                      <td><input className="contract-cell" value={String(row.quantity ?? "")} disabled={busy} aria-label="数量" onChange={(event) => onChange({ ...filing, moqs: replaceAt(moqs, index, { ...row, quantity: numOrNull(event.target.value) }) })} /></td>
                      <td><input className="contract-cell" value={String(row.unit ?? "")} disabled={busy} aria-label="单位" onChange={(event) => onChange({ ...filing, moqs: replaceAt(moqs, index, { ...row, unit: event.target.value }) })} /></td>
                      <td><button className="contract-remove" type="button" disabled={busy} onClick={() => onChange({ ...filing, moqs: moqs.filter((_, i) => i !== index) })}>移除</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <section className="contract-section">
          <div className="contract-section-head">
            <h3>价目</h3>
            <span className="contract-count">{prices.length} 项</span>
            <button className="contract-add" type="button" disabled={busy} onClick={() => onChange({ ...filing, price_list: [...prices, { product_name: "", unit_price: null, currency: "" }] })}>新增价格</button>
          </div>
          {prices.length === 0 ? <p className="muted">没有提取到价格。</p> : (
            <div className="contract-table-card">
              <table className="contract-pair">
                <colgroup>
                  <col className="c1" />
                  <col className="c2" />
                  <col className="c3" />
                  <col className="c4" />
                  <col className="c5" />
                </colgroup>
                <thead>
                  <tr><th>产品</th><th>SKU</th><th>价格</th><th>币种</th><th /></tr>
                </thead>
                <tbody>
                  {prices.map((row, index) => (
                    <tr key={index}>
                      <td><input className="contract-cell" value={String(row.product_name ?? "")} disabled={busy} aria-label="产品" onChange={(event) => onChange({ ...filing, price_list: replaceAt(prices, index, { ...row, product_name: event.target.value }) })} /></td>
                      <td><input className="contract-cell" value={String(row.product_sku ?? "")} disabled={busy} aria-label="SKU" onChange={(event) => onChange({ ...filing, price_list: replaceAt(prices, index, { ...row, product_sku: event.target.value }) })} /></td>
                      <td><input className="contract-cell" value={String(row.unit_price ?? "")} disabled={busy} aria-label="价格" onChange={(event) => onChange({ ...filing, price_list: replaceAt(prices, index, { ...row, unit_price: numOrNull(event.target.value) }) })} /></td>
                      <td><input className="contract-cell" value={String(row.currency ?? "")} disabled={busy} aria-label="币种" onChange={(event) => onChange({ ...filing, price_list: replaceAt(prices, index, { ...row, currency: event.target.value }) })} /></td>
                      <td><button className="contract-remove" type="button" disabled={busy} onClick={() => onChange({ ...filing, price_list: prices.filter((_, i) => i !== index) })}>移除</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <section className="contract-section">
          <div className="contract-section-head">
            <h3>区域</h3>
            <button className="contract-add" type="button" disabled={busy} onClick={() => onChange({ ...filing, territories: [...territories, { country_code: "", kind: "allowed" }] })}>新增区域</button>
          </div>
          {territories.length === 0 ? <p className="muted">没有提取到区域。</p> : (
            <div className="contract-table-card">
              <table>
                <thead>
                  <tr><th>国家</th><th>类型</th><th /></tr>
                </thead>
                <tbody>
                  {territories.map((row, index) => (
                    <tr key={index}>
                      <td><input className="contract-cell" value={row.country_code ?? ""} disabled={busy} aria-label="国家" onChange={(event) => onChange({ ...filing, territories: replaceAt(territories, index, { ...row, country_code: event.target.value }) })} /></td>
                      <td>
                        <select
                          className="contract-cell"
                          value={row.kind === "excluded" ? "excluded" : "allowed"}
                          disabled={busy}
                          aria-label="类型"
                          onChange={(event) => onChange({ ...filing, territories: replaceAt(territories, index, { ...row, kind: event.target.value }) })}
                        >
                          <option value="allowed">允许</option>
                          <option value="excluded">排除</option>
                        </select>
                      </td>
                      <td><button className="contract-remove" type="button" disabled={busy} onClick={() => onChange({ ...filing, territories: territories.filter((_, i) => i !== index) })}>移除</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <section className="contract-section">
          <h3>采购规则</h3>
          {(filing.derived_rules ?? []).length === 0 ? <p className="muted">还没有派生规则。</p> : (
            <DataTable
              rows={filing.derived_rules ?? []}
              columns={[
                { key: "name", label: "规则" },
                { key: "rule_type", label: "类型" },
                { key: "severity", label: "严重程度" },
                { key: "rule_config", label: "配置", wrap: true, render: (row) => JSON.stringify(row.rule_config ?? {}) },
              ]}
            />
          )}
        </section>
        {!filing.confirmed && (
          <div className="contract-note">确认后才会写入合同页。采购单规则按这些条款重算。</div>
        )}
      </div>
      <div className="confirm-bar">
        <button className="btn-primary" type="button" disabled={busy || !saveAction.enabled} onClick={onConfirm}>
          {saveAction.label}
        </button>
      </div>
    </div>
  );
}

function fileMark(name: string | null | undefined): string {
  const ext = (name || "").split(".").pop()?.trim().toUpperCase() || "";
  return ext && ext.length <= 4 ? ext : "FILE";
}

function blankTier(): DiscountTier {
  return { from_container: null, to_container: null, discount_percent: null, notes: null };
}

function replaceAt<T>(rows: T[] | undefined, index: number, next: T): T[] {
  return (rows ?? []).map((row, i) => (i === index ? next : row));
}

function ContractResult({ filing, pending }: { filing: ContractFiling | null; pending?: boolean }) {
  if (pending || !filing) return <p className="muted">正在读取合同…</p>;
  const rules = filing.discount_rules ?? [];
  const moqs = filing.moqs ?? [];
  const prices = filing.price_list ?? [];
  const derived = filing.derived_rules ?? [];
  const caption = [
    filing.contract_type?.replaceAll("_", " "),
    filing.file_name,
    (filing.term_start_date || filing.term_end_date) ? `${filing.term_start_date || "?"} → ${filing.term_end_date || "?"}` : null,
    filing.auto_renewal === true ? "auto-renews" : filing.auto_renewal === false ? "no auto-renewal" : null,
    filing.exclusivity_type,
  ].filter(Boolean).join(" · ");
  return (
    <>
      {caption && <p className="muted">{caption}</p>}
      {commercialFields.map(([key, label]) => filing[key] && (
        <p key={key}><strong>{label}</strong> {termText(filing[key])}</p>
      ))}
      {filing.territory_text && <p><strong>Territory</strong> {filing.territory_text}</p>}
      {filing.territories && filing.territories.length > 0 && (
        <p>
          {filing.territories.map((territory) => (
            <span key={`${territory.kind}-${territory.country_code}`} className={`badge ${territory.kind === "allowed" ? "ok" : "bad"}`} style={{ marginRight: 6 }}>
              {territory.country_code}{territory.kind === "excluded" ? " excluded" : ""}
            </span>
          ))}
        </p>
      )}
      {filing.skipped && filing.skipped.length > 0 && <div className="warn">Skipped: {filing.skipped.join("; ")}</div>}
      <h3>Discount schedules</h3>
      {rules.length === 0 && <p className="muted">None extracted.</p>}
      {rules.map((rule, index) => (
        <div className="card" key={index}>
          <strong>{rule.title || "Discount rule"}</strong>
          {rule.section_reference ? ` · §${rule.section_reference}` : ""}
          <div className="muted">{(rule.applies_per || "").replaceAll("_", " ")} · {(rule.basis || "").replaceAll("_", " ")}</div>
          <DataTable
            rows={rule.tiers ?? []}
            columns={[
              { key: "containers", label: "Containers", render: (tier) => `${tier.from_container || 1} – ${tier.to_container ?? "∞"}` },
              { key: "discount", label: "Discount", render: (tier) => tier.discount_percent == null ? "—" : `${trimNum(tier.discount_percent)}%` },
            ]}
          />
        </div>
      ))}
      {moqs.length > 0 && (
        <>
          <h3>Minimum order quantities</h3>
          <DataTable rows={moqs} columns={Object.keys(moqs[0]).map((key) => ({ key, label: key }))} />
        </>
      )}
      {prices.length > 0 && (
        <>
          <h3>Price list</h3>
          <DataTable rows={prices} columns={Object.keys(prices[0]).map((key) => ({ key, label: key }))} />
        </>
      )}
      <h3>PO rules</h3>
      {derived.length === 0 ? <p className="muted">No rules derived.</p> : (
        <DataTable
          rows={derived}
          columns={[
            { key: "name", label: "Rule" },
            { key: "rule_type", label: "Type" },
            { key: "severity", label: "Severity" },
            { key: "rule_config", label: "Config", wrap: true, render: (row) => JSON.stringify(row.rule_config ?? {}) },
          ]}
        />
      )}
    </>
  );
}

// 表格和条款已标出常规缺项，单独展示需要解释的问题。
const detailedGaps = new Set(["term_conflict", "rule", "ambiguous_product", "implausible_quantity"]);

const commercialFields = [
  ["payment_terms", "付款条件"],
  ["incoterms", "贸易术语"],
  ["shipping_method", "运输方式"],
] as const;

function DraftView({ draft, submitted }: { draft: Draft | null; submitted: boolean }) {
  if (!draft) return <p className="muted">请在对话中提供商品及箱数。</p>;
  const cur = draft.currency;
  const verified = Boolean(draft.sources) || submitted;
  const discount = draft.discount;
  const priceFixed = discount && draft.total != null;
  const subtotalLabel = draft.lines.some(line => line.price_source === "contract") ? "折前小计" : "目录价小计";
  function field(key: string, label: string, value?: string | null) {
    const source = draft?.sources?.[key];
    const evidence = draft?.evidence?.[key];
    const suggestion = draft?.proposals?.[key];
    return (
      <div key={key}>
        <dt>{label}</dt>
        <dd>
          {value ? termText(value) : <span className="po-pending">待确认</span>}
          {source && <small>{sourceLabels[source]}</small>}
          {evidence && source !== "customer" && <div className="muted">{evidence}</div>}
          {!value && suggestion && <div className="muted">最近三单均为{termText(suggestion)}，可在对话中确认沿用</div>}
        </dd>
      </div>
    );
  }
  return (
    <>
      <div className="table-wrap">
        <table className="po-lines">
          <thead>
            <tr><th>商品 / SKU</th><th>箱数</th><th>箱价</th><th>小计</th></tr>
          </thead>
          <tbody>
            {draft.lines.map((line, index) => (
              <tr key={index}>
                <td>
                  {line.name || line.reference}
                  <div className="muted">{line.sku}</div>
                  {lineFlag(line) && <div className="po-pending">{lineFlag(line)}</div>}
                </td>
                <td className={line.below_moq ? "po-below-moq" : undefined}>{draftCasesText(line)}</td>
                <td>{money(cur, line.case_price)}</td>
                <td>{line.cases ? money(cur, line.line_total) : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <dl className="po-terms">
        {field("payment_terms", "Payment terms", verified ? draft.payment_terms : null)}
        {field("incoterms", "Incoterms", verified ? draft.incoterms : null)}
        {field("shipping_method", "Shipping method", verified ? draft.shipping_method : null)}
        {field("ship_to_country", "Ship-to country", draft.ship_to_country)}
        {(!draft.eta_date || draft.requested_date || !verified) && field("requested_date", "Requested date", draft.requested_date)}
        {verified && draft.eta_date && field("eta_date", "ETA", draft.eta_date)}
        {field("discount", "Discount", discount ? discountText({ ...discount, source: null }, cur) : null)}
        {draft.notes && field("notes", "Notes", draft.notes)}
      </dl>
      <h3>{priceFixed ? "合计" : subtotalLabel} {money(cur, priceFixed ? draft.total : draft.subtotal)}</h3>
    </>
  );
}
