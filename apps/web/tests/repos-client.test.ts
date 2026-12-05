import type { Repo } from "@devpilot/shared-types";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  addRepo,
  ClientError,
  deleteRepo,
  deleteWithConfirmation,
  describeError,
  formatDate,
  formatBytes,
  getFiles,
  isActive,
  isUnauthorized,
  listRepos,
  rescanRepo,
  showPreviousScanNotice,
} from "@/lib/repos-client";

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);
afterEach(() => vi.clearAllMocks());

describe("status helpers", () => {
  it("treats queued, cloning and analyzing as active", () => {
    for (const s of ["queued", "cloning", "analyzing"]) expect(isActive(s)).toBe(true);
    for (const s of ["done", "error"]) expect(isActive(s)).toBe(false);
  });

  it("shows the previous-scan notice while a scan runs and after it failed, only when rows exist", () => {
    for (const s of ["queued", "cloning", "analyzing", "error"]) {
      expect(showPreviousScanNotice(s, true)).toBe(true);
      expect(showPreviousScanNotice(s, false)).toBe(false);
    }
    expect(showPreviousScanNotice("done", true)).toBe(false);
  });

  it("recognises 401 only", () => {
    expect(isUnauthorized(new ClientError(401, "x"))).toBe(true);
    expect(isUnauthorized(new ClientError(429, "x"))).toBe(false);
    expect(isUnauthorized(new Error("x"))).toBe(false);
  });
});

describe("api calls", () => {
  it("lists repos from the proxy", async () => {
    fetchMock.mockResolvedValue(Response.json({ items: [{ id: "a" }] }));
    expect(await listRepos()).toEqual([{ id: "a" }]);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/repos");
  });

  it("posts the url as JSON", async () => {
    fetchMock.mockResolvedValue(Response.json({ id: "a" }, { status: 202 }));
    await addRepo("https://github.com/o/r");
    const [path, init] = fetchMock.mock.calls[0];
    expect(path).toBe("/api/repos");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ url: "https://github.com/o/r" });
  });

  it("rescans and deletes with the right verbs; 204 resolves", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ id: "a" }, { status: 202 }));
    await rescanRepo("a");
    expect(fetchMock.mock.calls[0][0]).toBe("/api/repos/a/scan");
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await expect(deleteRepo("a")).resolves.toBeUndefined();
    expect(fetchMock.mock.calls[1][1].method).toBe("DELETE");
  });

  it("pages files by cursor and encodes it", async () => {
    fetchMock.mockImplementation(async () => Response.json({ items: [] })); // a fresh Response per call
    await getFiles("a");
    expect(fetchMock.mock.calls[0][0]).toBe("/api/repos/a/files?limit=100");
    await getFiles("a", "dir/é file&x.py", 50);
    const url = new URL(fetchMock.mock.calls[1][0], "http://x");
    expect(url.searchParams.get("after_path")).toBe("dir/é file&x.py");
    expect(url.searchParams.get("limit")).toBe("50");
  });

  it("shows the API's own error message and code", async () => {
    fetchMock.mockResolvedValue(
      Response.json({ error: { code: "invalid_repo_url", message: "Not a GitHub URL." } }, { status: 422 }),
    );
    const err = await addRepo("x").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ClientError);
    expect(err).toMatchObject({ status: 422, code: "invalid_repo_url", message: "Not a GitHub URL." });
  });

  it("falls back to a generic message for non-JSON errors and for network failures", async () => {
    fetchMock.mockResolvedValueOnce(new Response("<html>", { status: 500 }));
    await expect(listRepos()).rejects.toMatchObject({ status: 500, message: "Request failed (500)." });
    fetchMock.mockRejectedValueOnce(new TypeError("fetch failed"));
    await expect(listRepos()).rejects.toMatchObject({ status: 0, code: "network" });
  });
});

describe("errors reach the user as error.message", () => {
  it.each([
    [429, "rate_limited", "Too many scans. Try again later."],
    [503, "sandbox_busy", "The scanner is busy."],
  ])("%i", async (status, code, message) => {
    fetchMock.mockImplementation(async () => Response.json({ error: { code, message } }, { status }));
    const err = await addRepo("https://github.com/o/r").catch((e: unknown) => e);
    expect(describeError(err)).toBe(message);
    expect(err).toMatchObject({ status, code });
  });

  it("hides unknown errors behind a generic text", () => {
    expect(describeError(new TypeError("secret detail"))).toBe("Something went wrong.");
  });
});

describe("delete asks first", () => {
  const target = { id: "r1", gh_owner: "o", gh_name: "n" };

  it("does not call the API when the user cancels", async () => {
    const remove = vi.fn();
    expect(await deleteWithConfirmation(target, () => false, remove)).toBe(false);
    expect(remove).not.toHaveBeenCalled();
  });

  it("deletes after the user confirms and names the repo in the question", async () => {
    const remove = vi.fn().mockResolvedValue(undefined);
    const confirm = vi.fn().mockReturnValue(true);
    expect(await deleteWithConfirmation(target, confirm, remove)).toBe(true);
    expect(confirm).toHaveBeenCalledWith("Delete o/n?");
    expect(remove).toHaveBeenCalledWith("r1");
  });
});

describe("helpers", () => {
  it("formats dates in UTC and tolerates null and garbage", () => {
    expect(formatDate("2026-03-04T05:06:07Z")).toBe("2026-03-04 05:06 UTC");
    expect(formatDate(null)).toBe("—");
    expect(formatDate("not a date")).toBe("—");
  });

  it("formats sizes", () => {
    expect(formatBytes(null)).toBe("—");
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1023)).toBe("1023 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5.0 MB");
    expect(formatBytes(300 * 1024 * 1024)).toBe("300 MB");
  });
});
