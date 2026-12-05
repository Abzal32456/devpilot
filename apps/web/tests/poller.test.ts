import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ClientError, isActive, isUnauthorized } from "@/lib/repos-client";
import { createPoller, type PollStatus } from "@/lib/poller";

type Item = { status: string };

function setup(fetchImpl: () => Promise<Item[]>) {
  const fetch = vi.fn(fetchImpl);
  const onData = vi.fn();
  const onUnauthorized = vi.fn();
  const statuses: PollStatus[] = [];
  const poller = createPoller<Item[]>({
    fetch,
    shouldContinue: (items) => items.some((i) => isActive(i.status)),
    onData,
    onStatus: (s) => statuses.push(s),
    onUnauthorized,
    isUnauthorized,
  });
  return { fetch, onData, onUnauthorized, statuses, poller };
}

// Lets promise callbacks run without advancing fake time.
const flush = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("polling every 3 s while something is active", () => {
  it("polls at 3 s intervals while a repo is queued/cloning/analyzing and stops when none is", async () => {
    const answers = [[{ status: "queued" }], [{ status: "cloning" }], [{ status: "analyzing" }], [{ status: "done" }]];
    const { fetch, onData, statuses, poller } = setup(async () => answers.shift() ?? [{ status: "done" }]);
    poller.refresh();
    await flush();
    expect(fetch).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(2999);
    expect(fetch).toHaveBeenCalledTimes(1); // not before 3 s
    await vi.advanceTimersByTimeAsync(1);
    expect(fetch).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(3000);
    expect(fetch).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(3000);
    expect(fetch).toHaveBeenCalledTimes(4); // this answer was "done"

    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetch).toHaveBeenCalledTimes(4); // nothing active: no more requests
    expect(onData).toHaveBeenCalledTimes(4);
    expect(statuses.at(-1)).toBe("idle");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not keep polling when nothing is active from the start", async () => {
    const { fetch, poller } = setup(async () => [{ status: "done" }, { status: "error" }]);
    poller.refresh();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("refresh() after an action (e.g. Rescan) resumes polling", async () => {
    let status = "done";
    const { fetch, poller } = setup(async () => [{ status }]);
    poller.refresh();
    await flush();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetch).toHaveBeenCalledTimes(1);
    status = "queued";
    poller.refresh();
    await flush();
    await vi.advanceTimersByTimeAsync(3000);
    expect(fetch).toHaveBeenCalledTimes(3);
  });
});

describe("stops on unmount", () => {
  it("stop() cancels the pending timer and no request is made afterwards", async () => {
    const { fetch, poller } = setup(async () => [{ status: "cloning" }]);
    poller.refresh();
    await flush();
    expect(vi.getTimerCount()).toBe(1);
    poller.stop();
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("a response that arrives after stop() is ignored: no state update, no new timer", async () => {
    let release!: (items: Item[]) => void;
    const { onData, poller } = setup(() => new Promise<Item[]>((r) => (release = r)));
    poller.refresh();
    await flush();
    poller.stop();
    release([{ status: "queued" }]);
    await flush();
    expect(onData).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("backoff and loss of connection", () => {
  const fail = () => Promise.reject(new ClientError(0, "Network error.", "network"));

  it("backs off 6 s, 12 s and gives up after 3 consecutive failures", async () => {
    const { fetch, statuses, onData, poller } = setup(fail);
    poller.refresh();
    await flush();
    expect(fetch).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(5999);
    expect(fetch).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetch).toHaveBeenCalledTimes(2); // after 6 s

    await vi.advanceTimersByTimeAsync(11_999);
    expect(fetch).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetch).toHaveBeenCalledTimes(3); // after 12 s more: the third failure

    expect(statuses.at(-1)).toBe("lost");
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetch).toHaveBeenCalledTimes(3); // never more than 3
    expect(onData).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("a success resets the counter, so only CONSECUTIVE failures count", async () => {
    const script: Array<"fail" | "ok"> = ["fail", "ok", "fail", "ok", "fail"];
    const { fetch, statuses, poller } = setup(() =>
      script.shift() === "fail" ? fail() : Promise.resolve([{ status: "queued" }]),
    );
    poller.refresh();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetch.mock.calls.length).toBeGreaterThanOrEqual(5);
    expect(statuses).not.toContain("lost");
  });

  it("the manual retry button starts over with a fresh failure count", async () => {
    let healthy = false;
    const { fetch, statuses, onData, poller } = setup(() => (healthy ? Promise.resolve([{ status: "done" }]) : fail()));
    poller.refresh();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(statuses.at(-1)).toBe("lost");
    expect(fetch).toHaveBeenCalledTimes(3);

    healthy = true;
    poller.retry();
    await flush();
    expect(onData).toHaveBeenCalledWith([{ status: "done" }]);
    expect(statuses.at(-1)).toBe("idle");

    healthy = false;
    poller.retry(); // failure count is 0 again: needs three more failures to get lost
    await vi.advanceTimersByTimeAsync(5000);
    expect(statuses.at(-1)).toBe("polling");
  });
});

describe("401", () => {
  it("leads to login at once: no retries, no backoff", async () => {
    const { fetch, onUnauthorized, statuses, poller } = setup(() =>
      Promise.reject(new ClientError(401, "Sign in required.", "unauthenticated")),
    );
    poller.refresh();
    await flush();
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(5 * 60_000);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(statuses).not.toContain("lost");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("other 4xx/5xx errors are treated as transient (backoff), not as login", async () => {
    const { onUnauthorized, poller } = setup(() => Promise.reject(new ClientError(503, "busy", "sandbox_busy")));
    poller.refresh();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(onUnauthorized).not.toHaveBeenCalled();
  });
});
