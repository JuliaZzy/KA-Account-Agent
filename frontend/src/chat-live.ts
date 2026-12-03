import { useSyncExternalStore } from "react";

import { EMPTY_TIMELINE, type Timeline } from "./activity";

/** One chat's composer and the reply that is still coming in. Other chats keep their own. */
export type Flight = {
  busy: boolean;
  /** True only while a chat reply stream is open. Confirm and save stay busy without this. */
  streaming: boolean;
  /** Run id from the stream. The cancel click and the trace poll use it. */
  runId: string | null;
  live: string;
  /** Labels one model attempt. A new id means the previous live tokens are stale. */
  generationId: string | null;
  error: string | null;
  draft: string;
  files: File[];
  task: "po" | "report" | "contract" | null;
  tasks: ("po" | "report" | "contract")[];
  /** Tool name while the run is parked for confirm or skip. */
  approvalTool: string | null;
  /** 这一轮回复的时间线。另一个会话的轮询不能把它换掉。 */
  steps: Timeline;
  /** 排队文案。只在顶部摘要里，不进树。 */
  queue: string | null;
};

const EMPTY: Flight = {
  busy: false,
  streaming: false,
  runId: null,
  live: "",
  generationId: null,
  error: null,
  draft: "",
  files: [],
  task: null,
  tasks: [],
  approvalTool: null,
  steps: EMPTY_TIMELINE,
  queue: null,
};

const flights = new Map<string, Flight>();
const dropped = new Set<string>();
const forgetListeners = new Set<(id: string) => void>();
let activeId: string | null = null;
let presence: { activeId: string | null; busyIds: string[] } = { activeId, busyIds: [] };
const flightListeners = new Set<() => void>();
const presenceListeners = new Set<() => void>();

function emitFlight(): void {
  for (const listener of flightListeners) listener();
}

function emitPresence(): void {
  const busyIds: string[] = [];
  for (const [id, flight] of flights) {
    if (flight.busy) busyIds.push(id);
  }
  presence = { activeId, busyIds };
  for (const listener of presenceListeners) listener();
}

export function flightOf(sid: string | null): Flight {
  if (!sid) return EMPTY;
  return flights.get(sid) ?? EMPTY;
}

export function isForgotten(sid: string): boolean {
  return dropped.has(sid);
}

export function forgetChat(sid: string): void {
  dropped.add(sid);
  flights.delete(sid);
  if (activeId === sid) activeId = null;
  emitFlight();
  emitPresence();
  for (const listener of forgetListeners) listener(sid);
}

export function onForgetChat(listener: (id: string) => void): () => void {
  forgetListeners.add(listener);
  return () => forgetListeners.delete(listener);
}

export function patchFlight(sid: string, patch: Partial<Flight>): void {
  if (dropped.has(sid)) return;
  const prev = flights.get(sid) ?? EMPTY;
  const next: Flight = { ...prev, ...patch };
  flights.set(sid, next);
  emitFlight();
  if (prev.busy !== next.busy) emitPresence();
}

export function isChatBusy(sid: string): boolean {
  return flights.get(sid)?.busy ?? false;
}

export function setActiveChat(sid: string | null): void {
  if (activeId === sid) return;
  activeId = sid;
  emitPresence();
}

export function chatPresence(): { activeId: string | null; busyIds: string[] } {
  return presence;
}

function subscribeFlight(listener: () => void): () => void {
  flightListeners.add(listener);
  return () => flightListeners.delete(listener);
}

function subscribePresence(listener: () => void): () => void {
  presenceListeners.add(listener);
  return () => presenceListeners.delete(listener);
}

export function useFlight(sid: string | null): Flight {
  return useSyncExternalStore(subscribeFlight, () => flightOf(sid), () => EMPTY);
}

export function useChatPresence(): { activeId: string | null; busyIds: string[] } {
  return useSyncExternalStore(subscribePresence, () => presence, () => presence);
}

export function liveFromRun(
  flight: Flight,
  output: { text?: string; generation_id?: string } | null | undefined,
): Partial<Flight> {
  const generationId = output?.generation_id ?? null;
  const partial = output?.text;
  if (generationId && generationId !== flight.generationId) {
    return { generationId, live: typeof partial === "string" ? partial : "" };
  }
  if (typeof partial === "string" && partial) {
    return { live: partial };
  }
  return {};
}

/** 正文只有一条通道：output_json 管 generation（含清空），同一代里取更长的累计全文。 */
export function liveReply(
  flight: Flight,
  output: { text?: string; generation_id?: string } | null | undefined,
  events: { event_type: string; payload_json?: { text?: string; generation_id?: string } }[],
): Partial<Flight> {
  const fromRun = liveFromRun(flight, output);
  const event = [...events].reverse().find((item) => item.event_type === "run.reply_updated");
  const payload = event?.payload_json;
  const eventText = typeof payload?.text === "string" ? payload.text : null;
  if (eventText === null) return fromRun;
  const runGeneration = fromRun.generationId ?? flight.generationId;
  const eventGeneration = payload?.generation_id ?? null;
  if (runGeneration && eventGeneration && runGeneration !== eventGeneration) return fromRun;
  const runText = typeof fromRun.live === "string" ? fromRun.live : "";
  const live = eventText.length >= runText.length ? eventText : runText;
  const generationId = runGeneration ?? eventGeneration ?? flight.generationId;
  return generationId ? { generationId, live } : { live };
}

/** Read the latest durable reply event. This makes the SSE path as fast as the run poll. */
export function liveFromEvents(
  flight: Flight,
  events: { event_type: string; payload_json?: { text?: string; generation_id?: string } }[],
): Partial<Flight> {
  const event = [...events].reverse().find((item) => item.event_type === "run.reply_updated");
  const payload = event?.payload_json;
  if (!payload || typeof payload.text !== "string") return {};
  const generationId = payload.generation_id ?? flight.generationId;
  if (generationId && generationId !== flight.generationId) {
    return { generationId, live: payload.text };
  }
  return { live: payload.text };
}

export function resetChatLive(): void {
  flights.clear();
  dropped.clear();
  activeId = null;
  presence = { activeId: null, busyIds: [] };
  emitFlight();
  emitPresence();
}
