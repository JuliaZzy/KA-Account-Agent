import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, followRun, listRunsPage, reconnectDelay } from "./api";

const json = (value: unknown) => new Response(JSON.stringify(value), {
  headers: { "Content-Type": "application/json" },
});
const closed = () => new Response(new ReadableStream({ start(controller) { controller.close(); } }));

describe("任务事件重连", () => {
  beforeEach(() => { vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0); });
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it.each([401, 403, 404, 422])("流返回 %s 时停止并清理轮询", async (status) => {
    let streams = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.includes("/stream")) { streams++; return new Response("拒绝访问", { status }); }
      return json(url.includes("/events") ? [] : { status: "running" });
    }));
    const error = await followRun("r", "o", "u").catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(status);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(streams).toBe(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("连续空连接使用递增退避，取消后没有残留重连", async () => {
    const attempts: number[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.includes("/stream")) { attempts.push(Date.now()); return closed(); }
      return json(url.includes("/events") ? [] : { status: "running" });
    }));
    const controller = new AbortController();
    const pending = followRun("r", "o", "u", controller.signal).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(5000);
    expect(attempts).toHaveLength(3);
    expect(attempts[1] - attempts[0]).toBe(800);
    expect(attempts[2] - attempts[1]).toBe(1600);
    controller.abort(); await pending;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(attempts).toHaveLength(3);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("临时服务错误遵守 Retry-After", async () => {
    const attempts: number[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.includes("/stream")) {
        attempts.push(Date.now());
        return new Response("稍后", { status: 503, headers: { "Retry-After": "5" } });
      }
      return json(url.includes("/events") ? [] : { status: "running" });
    }));
    const controller = new AbortController();
    const pending = followRun("r", "o", "u", controller.signal).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(4999);
    expect(attempts).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(2);
    expect(attempts).toHaveLength(2);
    expect(attempts[1] - attempts[0]).toBeGreaterThanOrEqual(5000);
    controller.abort(); await pending;
  });

  it("一页带上总条数", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      expect(url).toBe("/api/runs?limit=100&offset=100");
      return new Response(JSON.stringify([{ id: "b0" }]), {
        headers: { "Content-Type": "application/json", "X-Total-Count": "34012" },
      });
    }));
    const page = await listRunsPage<{ id: string }>("user-1", 100);
    expect(page.total).toBe(34012);
    expect(page.rows.map((row) => row.id)).toEqual(["b0"]);
  });

  it("退避有上限，厂商指定的更长等待不被截短", () => {
    expect(reconnectDelay(100)).toBe(24_000);
    expect(reconnectDelay(100, 100_000)).toBe(100_000);
  });
});
