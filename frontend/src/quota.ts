/** The sentence comes from the backend (`budget_text`). This file only decides when to show it. */

export type QuotaSignal = {
  exhausted?: boolean;
  scope?: string | null;
  code?: string | null;
  message?: string | null;
};

/** Org daily quota locks the composer. A single run or route cap does not. */
export function quotaLocked(input: QuotaSignal): boolean {
  if (input.exhausted) return true;
  if (input.scope === "org") return true;
  return input.code === "QUOTA_EXCEEDED" && input.scope !== "run" && input.scope !== "route";
}

export function quotaNotice(input: QuotaSignal): string | null {
  const message = (input.message || "").trim();
  if (!message) return null;
  if (quotaLocked(input) || input.scope === "run" || input.scope === "route") return message;
  return null;
}
