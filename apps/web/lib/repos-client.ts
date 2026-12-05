import type { FilesPage, Repo } from "@devpilot/shared-types";

/** Browser-side client of the Next.js proxy routes (see lib/bff.ts). No tokens here. */

export class ClientError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
  ) {
    super(message);
    this.name = "ClientError";
  }
}

export const FILES_PAGE_SIZE = 100;
const ACTIVE = new Set(["queued", "cloning", "analyzing"]);

export const isActive = (status: string) => ACTIVE.has(status);
export const isUnauthorized = (error: unknown) => error instanceof ClientError && error.status === 401;
export const describeError = (error: unknown) =>
  error instanceof ClientError ? error.message : "Something went wrong.";

/** Rows shown above the table are the previous scan's while a scan runs or after it failed. */
export const showPreviousScanNotice = (status: string, hasData: boolean) =>
  hasData && (isActive(status) || status === "error");

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { ...init, cache: "no-store" });
  } catch {
    throw new ClientError(0, "Network error. Check your connection.", "network");
  }
  if (!res.ok) {
    let message = `Request failed (${res.status}).`;
    let code: string | undefined;
    try {
      const body = (await res.json()) as { error?: { code?: string; message?: string } };
      message = body.error?.message ?? message;
      code = body.error?.code;
    } catch {
      // keep the generic message
    }
    throw new ClientError(res.status, message, code);
  }
  return res.status === 204 ? (undefined as T) : ((await res.json()) as T);
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export const listRepos = async () => (await call<{ items: Repo[] }>("/api/repos")).items;
export const addRepo = (url: string) => call<Repo>("/api/repos", json({ url }));
export const rescanRepo = (id: string) => call<Repo>(`/api/repos/${id}/scan`, { method: "POST" });
export const deleteRepo = (id: string) => call<void>(`/api/repos/${id}`, { method: "DELETE" });

export function getFiles(id: string, afterPath?: string | null, limit = FILES_PAGE_SIZE) {
  const query = new URLSearchParams({ limit: String(limit) });
  if (afterPath != null) query.set("after_path", afterPath);
  return call<FilesPage>(`/api/repos/${id}/files?${query}`);
}

/** Delete only after the user confirmed; resolves to whether anything was deleted. */
export async function deleteWithConfirmation(
  repo: Pick<Repo, "id" | "gh_owner" | "gh_name">,
  confirm: (question: string) => boolean,
  remove: (id: string) => Promise<unknown> = deleteRepo,
): Promise<boolean> {
  if (!confirm(`Delete ${repo.gh_owner}/${repo.gh_name}?`)) return false;
  await remove(repo.id);
  return true;
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return `${date.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

export function formatBytes(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB"];
  let value = n / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[i]}`;
}
