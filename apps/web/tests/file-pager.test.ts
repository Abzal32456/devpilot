import type { FilesPage } from "@devpilot/shared-types";
import { describe, expect, it, vi } from "vitest";

import { createFilePager, type PagerState } from "@/lib/file-pager";
import { ClientError, describeError, isUnauthorized } from "@/lib/repos-client";

const SCAN_A = { commit_sha: "a".repeat(40), scanned_at: "2026-01-01T00:00:00Z" };
const SCAN_B = { commit_sha: "b".repeat(40), scanned_at: "2026-01-02T00:00:00Z" };

const page = (paths: string[], next: string | null, scan = SCAN_A, total = 5): FilesPage =>
  ({
    items: paths.map((path) => ({ path, size: 1, is_binary: false })),
    limit: 2,
    total,
    next_after_path: next,
    scan_status: "done",
    ...scan,
  }) as FilesPage;

function setup(fetchPage: (after: string | null) => Promise<FilesPage>) {
  const states: PagerState[] = [];
  const onUnauthorized = vi.fn();
  const fetchSpy = vi.fn(fetchPage);
  const pager = createFilePager({
    fetchPage: fetchSpy,
    onChange: (s) => states.push(s),
    onUnauthorized,
    isUnauthorized,
    describeError,
  });
  return { pager, fetchSpy, onUnauthorized, last: () => states.at(-1)! };
}

describe("Load more", () => {
  it("appends the next page using the cursor from the previous one", async () => {
    const pages: Record<string, FilesPage> = {
      first: page(["a", "b"], "b"),
      b: page(["c", "d"], "d"),
      d: page(["e"], null),
    };
    const { pager, fetchSpy, last } = setup(async (after) => pages[after ?? "first"]);

    await pager.loadFirst();
    expect(last().items.map((f) => f.path)).toEqual(["a", "b"]);
    expect(last().next).toBe("b");

    await pager.loadMore();
    await pager.loadMore();
    expect(last().items.map((f) => f.path)).toEqual(["a", "b", "c", "d", "e"]);
    expect(last().next).toBeNull();
    expect(fetchSpy.mock.calls.map((c) => c[0])).toEqual([null, "b", "d"]);

    await pager.loadMore(); // nothing left: no request
    expect(fetchSpy).toHaveBeenCalledTimes(3);
  });

  it("ignores a second click while a page is loading", async () => {
    let release!: (p: FilesPage) => void;
    const { pager, fetchSpy } = setup((after) =>
      after === null ? Promise.resolve(page(["a"], "a")) : new Promise((r) => (release = r)),
    );
    await pager.loadFirst();
    const first = pager.loadMore();
    await pager.loadMore();
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    release(page(["b"], null));
    await first;
  });
});

describe("reset when the scan changes between pages", () => {
  it("drops the mixed list and loads from the start when commit_sha changed", async () => {
    const calls: Array<string | null> = [];
    const { pager, last } = setup(async (after) => {
      calls.push(after);
      if (after === null) return calls.length === 1 ? page(["a", "b"], "b", SCAN_A) : page(["x", "y"], "y", SCAN_B);
      return page(["c"], null, SCAN_B); // the second page already comes from the new scan
    });
    await pager.loadFirst();
    await pager.loadMore();
    expect(calls).toEqual([null, "b", null]);
    expect(last().items.map((f) => f.path)).toEqual(["x", "y"]); // no "a", "b" and no "c" from different scans
    expect(last().meta).toMatchObject(SCAN_B);
    expect(last().restarted).toBe(true);
  });

  it("also resets when only scanned_at changed (same commit rescanned)", async () => {
    const sameCommitLater = { commit_sha: SCAN_A.commit_sha, scanned_at: "2026-02-02T00:00:00Z" };
    let n = 0;
    const { pager, last } = setup(async (after) => {
      n += 1;
      if (n === 1) return page(["a"], "a", SCAN_A);
      if (after === "a") return page(["z"], null, sameCommitLater);
      return page(["a2"], null, sameCommitLater);
    });
    await pager.loadFirst();
    await pager.loadMore();
    expect(last().items.map((f) => f.path)).toEqual(["a2"]);
    expect(last().restarted).toBe(true);
  });

  it("keeps the list and does not restart when the scan stayed the same", async () => {
    const { pager, last } = setup(async (after) => (after === null ? page(["a"], "a") : page(["b"], null)));
    await pager.loadFirst();
    await pager.loadMore();
    expect(last().items.map((f) => f.path)).toEqual(["a", "b"]);
    expect(last().restarted).toBe(false);
  });
});

describe("errors", () => {
  it("shows the error message and keeps the rows already loaded", async () => {
    const { pager, last } = setup(async (after) => {
      if (after === null) return page(["a"], "a");
      throw new ClientError(429, "Too many requests.", "rate_limited");
    });
    await pager.loadFirst();
    await pager.loadMore();
    expect(last().error).toBe("Too many requests.");
    expect(last().items.map((f) => f.path)).toEqual(["a"]);
    expect(last().loading).toBe(false);
  });

  it("401 leads to login instead of an error message", async () => {
    const { pager, onUnauthorized, last } = setup(async () => {
      throw new ClientError(401, "Sign in required.", "unauthenticated");
    });
    await pager.loadFirst();
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(last().error).toBeNull();
  });

  it("a destroyed pager (unmount) publishes nothing more", async () => {
    let release!: (p: FilesPage) => void;
    const { pager, last } = setup(() => new Promise((r) => (release = r)));
    const loading = pager.loadFirst();
    const before = last();
    pager.destroy();
    release(page(["a"], null));
    await loading;
    expect(last()).toBe(before);
  });
});
