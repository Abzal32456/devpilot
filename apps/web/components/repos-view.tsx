import type { FileEntry, Repo } from "@devpilot/shared-types";
import type { ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { formatBytes, formatDate, isActive, showPreviousScanNotice } from "@/lib/repos-client";

/**
 * Presentational pieces, no hooks and no state. Everything that comes from the network (repo names,
 * file paths, error messages) is rendered as a React text child, which React escapes. Raw-HTML
 * injection is forbidden in all of apps/web; tests/repos-view.test.ts scans the sources for it.
 */

export function RepoRow(props: {
  repo: Repo;
  busy: boolean;
  expanded: boolean;
  onToggle: () => void;
  onRescan: () => void;
  onDelete: () => void;
  children?: ReactNode;
}) {
  const { repo, busy, expanded, onToggle, onRescan, onDelete, children } = props;
  const running = isActive(repo.status);
  return (
    <li className="space-y-2 p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-expanded={expanded}
          className="break-all text-left font-medium underline-offset-2 hover:underline"
          onClick={onToggle}
        >
          {repo.gh_owner}/{repo.gh_name}
        </button>
        <span className={repo.status === "error" ? "text-destructive" : "text-muted-foreground"}>
          {repo.status}
        </span>
        <span className="text-muted-foreground">
          {repo.file_count ?? 0} files · scanned {formatDate(repo.scanned_at)}
        </span>
        <span className="ml-auto flex gap-2">
          <Button size="sm" variant="outline" disabled={busy || running} onClick={onRescan}>
            Rescan
          </Button>
          <Button size="sm" variant="outline" disabled={busy || running} onClick={onDelete}>
            Delete
          </Button>
        </span>
      </div>
      {repo.status === "error" && repo.error && <div className="text-destructive">{repo.error}</div>}
      {children}
    </li>
  );
}

export function FileTable(props: {
  files: readonly FileEntry[];
  repoStatus: string;
  total: number | null;
  restarted: boolean;
  loading: boolean;
  error: string | null;
  hasMore: boolean;
  onLoadMore: () => void;
}) {
  const { files, repoStatus, total, restarted, loading, error, hasMore, onLoadMore } = props;
  return (
    <div className="space-y-2">
      {error && (
        <div role="alert" className="text-destructive">
          {error}
        </div>
      )}
      {showPreviousScanNotice(repoStatus, files.length > 0) && (
        <div className="text-muted-foreground">Данные предыдущего скана</div>
      )}
      {restarted && (
        <div className="text-muted-foreground">Появился новый скан: список загружен заново.</div>
      )}
      {files.length === 0 && !loading && !error && (
        <div className="text-muted-foreground">No files yet.</div>
      )}
      {files.length > 0 && (
        <table className="w-full table-fixed text-left text-xs">
          <thead className="text-muted-foreground">
            <tr>
              <th className="py-1 pr-2 font-normal">Path</th>
              <th className="w-20 py-1 pr-2 text-right font-normal">Size</th>
              <th className="w-14 py-1 font-normal">Binary</th>
            </tr>
          </thead>
          <tbody>
            {files.map((f) => (
              <tr key={f.path}>
                <td className="break-all py-0.5 pr-2 font-mono">{f.path}</td>
                <td className="whitespace-nowrap py-0.5 pr-2 text-right">{formatBytes(f.size)}</td>
                <td className="py-0.5">{f.is_binary ? "yes" : ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="flex items-center gap-3">
        {hasMore && (
          <Button size="sm" variant="outline" disabled={loading} onClick={onLoadMore}>
            Load more
          </Button>
        )}
        {total !== null && total > 0 && (
          <span className="text-muted-foreground">
            {files.length} of {total}
          </span>
        )}
      </div>
    </div>
  );
}
