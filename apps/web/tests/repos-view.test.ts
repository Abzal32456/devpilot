import type { FileEntry, Repo } from "@devpilot/shared-types";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { FileTable, RepoRow } from "@/components/repos-view";

const noop = () => {};
const repo = (over: Partial<Repo> = {}) =>
  ({
    id: "r1",
    gh_owner: "owner",
    gh_name: "name",
    status: "done",
    file_count: 3,
    scanned_at: "2026-01-01T10:00:00Z",
    error: null,
    ...over,
  }) as Repo;

const row = (r: Repo) =>
  renderToStaticMarkup(
    createElement(RepoRow, { repo: r, busy: false, expanded: false, onToggle: noop, onRescan: noop, onDelete: noop }),
  );

const table = (files: FileEntry[], over: Record<string, unknown> = {}) =>
  renderToStaticMarkup(
    createElement(FileTable, {
      files,
      repoStatus: "done",
      total: files.length,
      restarted: false,
      loading: false,
      error: null,
      hasMore: false,
      onLoadMore: noop,
      ...over,
    }),
  );

const file = (path: string, size = 1, is_binary = false): FileEntry => ({ path, size, is_binary });

describe("untrusted strings are rendered as text only", () => {
  const SCRIPT = "<script>alert(1)</script>";
  const IMG = '<img src=x onerror="alert(2)">';

  it("escapes <script> and <img onerror> in file paths", () => {
    const html = table([file(SCRIPT), file(IMG), file(`a/${SCRIPT}/${IMG}.py`)]);
    expect(html).not.toContain("<script");
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).toContain("&lt;img src=x onerror=&quot;alert(2)&quot;&gt;");
  });

  it("escapes markup in the repository name, status and error text", () => {
    const html = row(repo({ gh_owner: SCRIPT, gh_name: IMG, status: "error", error: IMG }));
    expect(html).not.toContain("<script");
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;script&gt;");
  });

  it("escapes markup in a table error message", () => {
    expect(table([], { error: IMG })).not.toContain("<img");
  });

  it("renders a 1000+ character name and path in full, wrapped instead of widening the layout", () => {
    const longName = "n".repeat(1200);
    const longPath = "dir/" + "p".repeat(1500) + ".py";
    const rowHtml = row(repo({ gh_name: longName }));
    const tableHtml = table([file(longPath)]);
    expect(rowHtml).toContain(longName); // text only, nothing truncated
    expect(tableHtml).toContain(longPath);
    expect(rowHtml).toContain("break-all");
    expect(tableHtml).toContain("break-all");
    expect(tableHtml).toContain("table-fixed");
  });
});

describe("table and notice", () => {
  it("shows path, size and binary flag", () => {
    const html = table([file("src/a.py", 1536), file("logo.png", 10, true)]);
    expect(html).toContain("src/a.py");
    expect(html).toContain("1.5 KB");
    expect(html).toContain("yes");
  });

  it.each(["queued", "cloning", "analyzing", "error"])("shows «Данные предыдущего скана» when status is %s", (status) => {
    expect(table([file("a")], { repoStatus: status })).toContain("Данные предыдущего скана");
  });

  it("does not show it for a settled repo or when there are no rows", () => {
    expect(table([file("a")], { repoStatus: "done" })).not.toContain("Данные предыдущего скана");
    expect(table([], { repoStatus: "cloning" })).not.toContain("Данные предыдущего скана");
  });

  it("offers Load more only when there is a next page", () => {
    expect(table([file("a")], { hasMore: true })).toContain("Load more");
    expect(table([file("a")], { hasMore: false })).not.toContain("Load more");
  });

  it("row shows owner/name, status, file count and scan date, plus Rescan and Delete", () => {
    const html = row(repo());
    for (const part of ["owner/name", "done", "3 files", "2026-01-01 10:00 UTC", "Rescan", "Delete"]) {
      expect(html).toContain(part);
    }
  });
});

describe("no raw HTML anywhere in apps/web", () => {
  function sources(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
      if (["node_modules", ".next", "tests"].includes(name)) return [];
      const full = join(dir, name);
      if (statSync(full).isDirectory()) return sources(full);
      return /\.(tsx?|jsx?|mjs)$/.test(name) ? [full] : [];
    });
  }

  it("never uses dangerouslySetInnerHTML or innerHTML", () => {
    const root = join(__dirname, "..");
    const offenders = sources(root).filter((f) =>
      /dangerouslySetInnerHTML|\.innerHTML|insertAdjacentHTML/.test(readFileSync(f, "utf8")),
    );
    expect(offenders.map((f) => relative(root, f))).toEqual([]);
  });
});
