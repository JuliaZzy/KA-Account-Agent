import { describe, expect, it } from "vitest";

import { quotaLocked, quotaNotice } from "./quota";

const ORG = "今天的额度已经用完，请明天再试。";
const TURN = "这次的内容比较多，已经到了单次的上限，可以缩小范围后再问一次。";

describe("quota notice", () => {
  it("locks the composer for the daily org cap and shows the backend sentence", () => {
    expect(quotaLocked({ exhausted: true })).toBe(true);
    expect(quotaNotice({ exhausted: true, message: ORG })).toBe(ORG);
    expect(quotaNotice({ code: "QUOTA_EXCEEDED", scope: "org", message: ORG })).toBe(ORG);
  });

  it("keeps send available for a run or route cap and shows that sentence", () => {
    expect(quotaLocked({ scope: "run" })).toBe(false);
    expect(quotaLocked({ scope: "route", code: "QUOTA_EXCEEDED" })).toBe(false);
    expect(quotaNotice({ scope: "run", message: TURN })).toBe(TURN);
    expect(quotaNotice({ scope: "route", message: TURN })).toBe(TURN);
    expect(quotaNotice({ scope: "run" })).toBeNull();
  });
});
