"use client";

import type { Repo } from "@devpilot/shared-types";
import { useCallback, useEffect, useRef, useState } from "react";

import { FileTable, RepoRow } from "@/components/repos-view";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { createFilePager, type Pager, type PagerState } from "@/lib/file-pager";
import { createPoller, type Poller, type PollStatus } from "@/lib/poller";
import {
  addRepo,
  deleteWithConfirmation,
  describeError,
  getFiles,
  isActive,
  isUnauthorized,
  listRepos,
  rescanRepo,
} from "@/lib/repos-client";

const goToLogin = () => window.location.assign("/login");

export function ReposPanel() {
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [pollStatus, setPollStatus] = useState<PollStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const poller = useRef<Poller | null>(null);

  useEffect(() => {
    const instance = createPoller<Repo[]>({
      fetch: listRepos,
      shouldContinue: (items) => items.some((r) => isActive(r.status)),
      onData: (items) => {
        setRepos(items);
        setError(null);
      },
      onStatus: setPollStatus,
      onUnauthorized: goToLogin,
      isUnauthorized,
    });
    poller.current = instance;
    instance.refresh();
    return () => instance.stop(); // unmount: no timer and no late state updates survive
  }, []);

  async function act(run: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await run();
      poller.current?.refresh();
    } catch (e) {
      if (isUnauthorized(e)) goToLogin();
      else setError(describeError(e));
    } finally {
      setBusy(false);
    }
  }

  const onAdd = (event: React.FormEvent) => {
    event.preventDefault();
    const value = url.trim();
    if (!value) return;
    void act(async () => {
      const repo = await addRepo(value);
      setUrl("");
      setSelected(repo.id);
    });
  };

  const onDelete = (repo: Repo) =>
    void act(async () => {
      const deleted = await deleteWithConfirmation(repo, (q) => window.confirm(q));
      if (deleted && selected === repo.id) setSelected(null);
    });

  return (
    <Card>
      <CardHeader>
        <CardTitle>Repositories</CardTitle>
        <CardDescription>Add a public GitHub repository to scan it in an isolated sandbox.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={onAdd} className="flex gap-2">
          <input
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://github.com/owner/name"
            aria-label="GitHub repository URL"
            className="h-10 flex-1 rounded-md border border-input bg-background px-3 text-sm"
          />
          <Button type="submit" disabled={busy || !url.trim()}>
            Add
          </Button>
        </form>

        {error && (
          <div role="alert" className="text-sm text-destructive">
            {error}
          </div>
        )}
        {pollStatus === "lost" && (
          <div role="alert" className="flex items-center gap-3 text-sm text-destructive">
            Связь потеряна
            <Button size="sm" variant="outline" onClick={() => poller.current?.retry()}>
              Повторить
            </Button>
          </div>
        )}

        {repos === null && pollStatus !== "lost" && (
          <div className="text-sm text-muted-foreground">Loading…</div>
        )}
        {repos?.length === 0 && <div className="text-sm text-muted-foreground">No repositories yet.</div>}

        <ul className="divide-y rounded-md border">
          {repos?.map((repo) => (
            <RepoRow
              key={repo.id}
              repo={repo}
              busy={busy}
              expanded={selected === repo.id}
              onToggle={() => setSelected(selected === repo.id ? null : repo.id)}
              onRescan={() => void act(() => rescanRepo(repo.id))}
              onDelete={() => onDelete(repo)}
            >
              {selected === repo.id && <Files repo={repo} />}
            </RepoRow>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function Files({ repo }: { repo: Repo }) {
  const [state, setState] = useState<PagerState>({
    items: [],
    next: null,
    total: null,
    meta: null,
    loading: true,
    error: null,
    restarted: false,
  });
  const pager = useRef<Pager | null>(null);
  const loadMore = useCallback(() => void pager.current?.loadMore(), []);

  // New pager (and first page) when the repo changes or a scan stored new results.
  useEffect(() => {
    const instance = createFilePager({
      fetchPage: (after) => getFiles(repo.id, after),
      onChange: setState,
      onUnauthorized: goToLogin,
      isUnauthorized,
      describeError,
    });
    pager.current = instance;
    void instance.loadFirst();
    return () => instance.destroy();
  }, [repo.id, repo.scanned_at]);

  return (
    <FileTable
      files={state.items}
      repoStatus={repo.status}
      total={state.total}
      restarted={state.restarted}
      loading={state.loading}
      error={state.error}
      hasMore={state.next !== null}
      onLoadMore={loadMore}
    />
  );
}
