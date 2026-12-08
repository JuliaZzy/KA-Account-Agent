export class ApiError extends Error {
  code: string | null;
  status: number;
  retryAfter: number | null;

  constructor(message: string, code: string | null = null, status = 0, retryAfter: number | null = null) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

async function readError(res: Response): Promise<{ message: string; code: string | null }> {
  const text = await res.text();
  try {
    const body = JSON.parse(text) as { detail?: unknown; error?: { message?: unknown; code?: unknown } };
    const code = typeof body.error?.code === "string" ? body.error.code : null;
    if (typeof body.detail === "string") return { message: body.detail, code };
    if (typeof body.error?.message === "string") return { message: body.error.message, code };
  } catch {
    /* 非 JSON 响应保留文本。 */
  }
  return { message: text || res.statusText, code: null };
}

/** 列表接口单页上限。桌面一页一页翻，不把整张表一次拉进浏览器。 */
export const RUN_LIST_PAGE = 100;

export async function listRunsPage<T>(
  userId: string,
  offset: number,
  signal?: AbortSignal,
): Promise<{ rows: T[]; total: number }> {
  const res = await fetch(`/api/runs?limit=${RUN_LIST_PAGE}&offset=${offset}`, {
    headers: { "X-User-Id": userId },
    signal,
  });
  if (!res.ok) {
    const parsed = await readError(res);
    throw new ApiError(parsed.message, parsed.code, res.status, retryAfterMs(res.headers.get("Retry-After")));
  }
  const total = Number(res.headers.get("X-Total-Count"));
  const rows = await res.json() as T[];
  return { rows, total: Number.isFinite(total) ? total : rows.length };
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) {
    const parsed = await readError(res);
    throw new ApiError(parsed.message, parsed.code, res.status, retryAfterMs(res.headers.get("Retry-After")));
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export function postJson<T>(path: string, body: unknown): Promise<T> {
  return api<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** 桌面请求必须附带当前用户，后端据此校验所属经销商。 */
export function withUser(path: string, userId: string): string {
  const join = path.includes("?") ? "&" : "?";
  return `${path}${join}user_id=${encodeURIComponent(userId)}`;
}

export function postForm<T>(path: string, file: File, fields: Record<string, string>): Promise<T> {
  const body = new FormData();
  body.append("file", file);
  for (const [key, value] of Object.entries(fields)) body.append(key, value);
  return api<T>(path, { method: "POST", body });
}

export function resumeRun(
  runId: string,
  orgId: string,
  userId: string,
  input: { message: string; decision: "confirm" | "skip" },
): Promise<AgentRun> {
  return api<AgentRun>(`/api/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Org-Id": orgId,
      "X-User-Id": userId,
    },
    body: JSON.stringify({ input }),
  });
}

export function cancelRun(runId: string, orgId: string, userId: string): Promise<void> {
  return api<void>(`/api/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
    headers: { "X-Org-Id": orgId, "X-User-Id": userId },
  });
}

export type AgentRun = {
  id: string;
  status: string;
  queue_ahead?: number | null;
  output_json?: {
    text?: string;
    generation_id?: string;
    quota_exhausted?: string;
    quota_message?: string;
  } | null;
  error_json?: { message?: string; kind?: string; code?: string; scope?: string } | null;
};

export function getRun(runId: string, orgId: string, userId: string): Promise<AgentRun> {
  return api<AgentRun>(`/api/runs/${encodeURIComponent(runId)}`, {
    headers: { "X-Org-Id": orgId, "X-User-Id": userId },
  });
}

export function getTimeline(runId: string, userId: string): Promise<import("./timeline").TimelineBody> {
  return api(`/api/runs/${encodeURIComponent(runId)}/timeline`, {
    headers: { "X-User-Id": userId },
  });
}

export function getSpanDetail(runId: string, spanId: string, userId: string): Promise<import("./timeline").SpanDetail> {
  return api(`/api/runs/${encodeURIComponent(runId)}/spans/${encodeURIComponent(spanId)}`, {
    headers: { "X-User-Id": userId },
  });
}

export function getRunTrace(runId: string, orgId: string, userId: string): Promise<RunTrace> {
  return api<RunTrace>(`/api/runs/${encodeURIComponent(runId)}/trace`, {
    headers: { "X-Org-Id": orgId, "X-User-Id": userId },
  });
}

export type RunTrace = {
  run: AgentRun;
  steps: unknown;
  events?: { event_type: string; payload_json?: { tool_name?: string } }[];
};

export type RunEvent = {
  sequence: number;
  event_type: string;
  payload_json?: {
    tool_name?: string;
    display?: string;
    text?: string;
    reasoning?: string;
    generation_id?: string;
  };
};

const RUN_SETTLED = new Set(["succeeded", "failed", "cancelled", "waiting_for_user"]);
const EVENT_STATUS: Record<string, string> = {
  "run.completed": "succeeded",
  "run.failed": "failed",
  "run.cancelled": "cancelled",
  "run.waiting_for_user": "waiting_for_user",
  "run.waiting_for_tasks": "waiting_for_tasks",
  "run.started": "running",
};
const POLL_MS = 800;
const POLL_QUIET_MS = 5_000;

function authHeaders(orgId: string, userId: string): HeadersInit {
  return { "X-Org-Id": orgId, "X-User-Id": userId };
}

export function getRunEvents(runId: string, orgId: string, userId: string, after = 0): Promise<RunEvent[]> {
  const query = after > 0 ? `?after=${after}` : "";
  return api<RunEvent[]>(`/api/runs/${encodeURIComponent(runId)}/events${query}`, {
    headers: authHeaders(orgId, userId),
  });
}

function parseSse(chunk: string): RunEvent | null {
  let sequence = 0;
  let eventType = "";
  let data = "";
  for (const line of chunk.split("\n")) {
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("id:")) sequence = Number(line.slice(3).trim());
    else if (line.startsWith("event:")) eventType = line.slice(6).trim();
    else if (line.startsWith("data:")) data = line.slice(5).trim();
  }
  if (!eventType || !Number.isInteger(sequence) || sequence <= 0) return null;
  let payload: RunEvent["payload_json"] = {};
  if (data) {
    try {
      const parsed = JSON.parse(data) as RunEvent["payload_json"];
      if (parsed && typeof parsed === "object") payload = parsed;
    } catch {
      payload = {};
    }
  }
  return { sequence, event_type: eventType, payload_json: payload };
}

/** 先拉一次 run 和已有事件，再用 SSE 跟到终态。

事件和正文走 SSE。轮询只补状态、排队名次和 output_json（空 generation 不写事件）。
流还活着、且不是在排队时，轮询放慢到 5 秒。终态事件会立刻叫醒轮询，但只在 GET /runs
确认终态后返回。
*/
export function retryAfterMs(value: string | null): number | null {
  if (!value?.trim()) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds)) return seconds >= 0 ? seconds * 1000 : null;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - Date.now()) : null;
}

export function reconnectDelay(failures: number, retryAfter: number | null = null): number {
  const cap = Math.min(30_000, 1000 * 2 ** Math.min(failures, 5));
  return Math.max(cap * (0.8 + Math.random() * 0.2), retryAfter ?? 0);
}

function permanent(error: unknown): boolean {
  return error instanceof ApiError && error.status >= 400 && error.status < 500
    && error.status !== 408 && error.status !== 429;
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) { resolve(); return; }
    const until = Date.now() + ms;
    let timer: ReturnType<typeof setTimeout>;
    const done = () => { clearTimeout(timer); signal.removeEventListener("abort", done); resolve(); };
    const tick = () => {
      const remaining = until - Date.now();
      if (remaining <= 0) { done(); return; }
      // 浏览器计时器有整数上限，长 Retry-After 分段等待，不能溢出成立即重连。
      timer = setTimeout(tick, Math.min(remaining, 2_147_483_647));
    };
    signal.addEventListener("abort", done, { once: true });
    tick();
  });
}

export async function followRun(
  runId: string,
  orgId: string,
  userId: string,
  signal?: AbortSignal,
  onUpdate?: (events: RunEvent[], run: AgentRun) => void,
): Promise<AgentRun> {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const local = new AbortController();
  const stop = () => local.abort();
  signal?.addEventListener("abort", stop, { once: true });
  const seen: RunEvent[] = [];
  const known = new Set<number>();
  let after = 0;
  let run: AgentRun;
  let streamLive = false;
  let wakePoll: (() => void) | null = null;
  const headers = authHeaders(orgId, userId);
  const base = `/api/runs/${encodeURIComponent(runId)}`;

  function shownRun(): AgentRun {
    if (RUN_SETTLED.has(run.status)) return run;
    for (let index = seen.length - 1; index >= 0; index -= 1) {
      const status = EVENT_STATUS[seen[index].event_type];
      if (status) return status === run.status ? run : { ...run, status };
    }
    return run;
  }

  function poke() {
    const wake = wakePoll;
    wakePoll = null;
    wake?.();
  }

  function add(events: RunEvent[]) {
    for (const event of events) {
      if (!Number.isInteger(event.sequence) || known.has(event.sequence)) continue;
      known.add(event.sequence); seen.push(event); after = Math.max(after, event.sequence);
    }
    seen.sort((left, right) => left.sequence - right.sequence);
  }

  async function poll(): Promise<AgentRun> {
    let failures = 0;
    while (!local.signal.aborted) {
      try {
        run = await api<AgentRun>(base, { headers, signal: local.signal });
        if (RUN_SETTLED.has(run.status)) {
          add(await api<RunEvent[]>(`${base}/events?after=${after}`, { headers, signal: local.signal }));
          onUpdate?.(seen, shownRun());
          return run;
        }
        failures = 0;
        onUpdate?.(seen, shownRun());
        const quiet = streamLive && run.status !== "queued";
        await Promise.race([
          pause(quiet ? POLL_QUIET_MS : POLL_MS, local.signal),
          new Promise<void>((resolve) => { wakePoll = resolve; }),
        ]);
        poke();
      } catch (error) {
        if (local.signal.aborted || permanent(error)) throw error;
        await pause(reconnectDelay(failures++, error instanceof ApiError ? error.retryAfter : null), local.signal);
      }
    }
    throw new DOMException("Aborted", "AbortError");
  }

  async function stream(): Promise<never> {
    let failures = 0;
    while (!local.signal.aborted) {
      let retryAfter: number | null = null;
      try {
        const res = await fetch(`${base}/events/stream?after=${after}`, { headers, signal: local.signal });
        retryAfter = retryAfterMs(res.headers.get("Retry-After"));
        if (!res.ok) {
          const error = await readError(res);
          throw new ApiError(error.message, error.code, res.status, retryAfter);
        }
        if (!res.body) throw new Error("事件流没有响应正文");
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        streamLive = true;
        try {
          for (;;) {
            const { done, value } = await reader.read();
            if (local.signal.aborted) break;
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            buf = buf.replace(/\r\n/g, "\n");
            const chunks = buf.split("\n\n");
            buf = chunks.pop() ?? "";
            const before = seen.length;
            let settled = false;
            for (const chunk of chunks) {
              const event = parseSse(chunk);
              if (!event) continue;
              add([event]);
              if (EVENT_STATUS[event.event_type] && RUN_SETTLED.has(EVENT_STATUS[event.event_type])) settled = true;
            }
            // 收到事件或心跳才表示连接健康，空连接反复关闭不能重置退避。
            if (chunks.length) failures = 0;
            if (seen.length !== before) onUpdate?.(seen, shownRun());
            if (settled) poke();
          }
        } finally {
          streamLive = false;
          poke();
          await reader.cancel().catch(() => undefined);
          reader.releaseLock();
        }
      } catch (error) {
        if (local.signal.aborted || permanent(error)) throw error;
      }
      await pause(reconnectDelay(failures++, retryAfter), local.signal);
    }
    throw new DOMException("Aborted", "AbortError");
  }

  try {
    run = await api<AgentRun>(base, { headers, signal: local.signal });
    add(await api<RunEvent[]>(`${base}/events`, { headers, signal: local.signal }));
    onUpdate?.(seen, run);
    if (RUN_SETTLED.has(run.status)) return run;
    // 任一路遇到鉴权等永久错误都结束监听，并取消另一条请求与等待计时器。
    return await Promise.race([poll(), stream()]);
  } finally {
    local.abort();
    signal?.removeEventListener("abort", stop);
  }
}

export function createChatRun(
  sid: string,
  userId: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<{ run_id: string }> {
  return api<{ run_id: string }>(withUser(`/api/sessions/${sid}/message`, userId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
}
