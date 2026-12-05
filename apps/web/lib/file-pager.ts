import type { FileEntry, FilesPage } from "@devpilot/shared-types";

/**
 * Keyset-paged file list that notices when the data changes underneath it.
 *
 * Every page carries commit_sha and scanned_at. The first page is the anchor: if a later page
 * ("Load more") reports a different pair, a new scan has replaced the rows, so what we hold is a
 * mix of two scans. Then the list is dropped and loaded again from the start.
 */

export interface ScanMeta {
  commit_sha: string | null;
  scanned_at: string | null;
}

export interface PagerState {
  items: FileEntry[];
  next: string | null;
  total: number | null;
  meta: ScanMeta | null;
  loading: boolean;
  error: string | null;
  /** True once the list was reloaded because the scan changed while paging. */
  restarted: boolean;
}

export interface PagerOptions {
  fetchPage: (afterPath: string | null) => Promise<FilesPage>;
  onChange: (state: PagerState) => void;
  onUnauthorized: () => void;
  isUnauthorized: (error: unknown) => boolean;
  describeError: (error: unknown) => string;
}

export interface Pager {
  loadFirst(): Promise<void>;
  loadMore(): Promise<void>;
  destroy(): void;
}

export const sameScan = (a: ScanMeta, b: ScanMeta) =>
  a.commit_sha === b.commit_sha && a.scanned_at === b.scanned_at;

const metaOf = (page: FilesPage): ScanMeta => ({
  commit_sha: page.commit_sha ?? null,
  scanned_at: page.scanned_at ?? null,
});

export function createFilePager(options: PagerOptions): Pager {
  let state: PagerState = {
    items: [],
    next: null,
    total: null,
    meta: null,
    loading: false,
    error: null,
    restarted: false,
  };
  let generation = 0;
  let destroyed = false;

  const set = (patch: Partial<PagerState>) => {
    state = { ...state, ...patch };
    if (!destroyed) options.onChange(state);
  };

  function fail(error: unknown) {
    if (options.isUnauthorized(error)) {
      options.onUnauthorized();
      return;
    }
    set({ loading: false, error: options.describeError(error) });
  }

  async function loadFirst(restarted = false): Promise<void> {
    const mine = ++generation;
    set({ loading: true, error: null, restarted });
    try {
      const page = await options.fetchPage(null);
      if (destroyed || mine !== generation) return;
      set({
        items: page.items,
        next: page.next_after_path ?? null,
        total: page.total,
        meta: metaOf(page),
        loading: false,
      });
    } catch (error) {
      if (!destroyed && mine === generation) fail(error);
    }
  }

  async function loadMore(): Promise<void> {
    if (state.loading || state.next === null || state.meta === null) return;
    const mine = ++generation;
    const anchor = state.meta;
    set({ loading: true, error: null });
    try {
      const page = await options.fetchPage(state.next);
      if (destroyed || mine !== generation) return;
      if (!sameScan(anchor, metaOf(page))) {
        // A new scan replaced the rows: drop the mixed list and start over.
        set({ items: [], next: null, total: null, meta: null });
        await loadFirst(true);
        return;
      }
      set({
        items: [...state.items, ...page.items],
        next: page.next_after_path ?? null,
        total: page.total,
        loading: false,
      });
    } catch (error) {
      if (!destroyed && mine === generation) fail(error);
    }
  }

  return {
    loadFirst: () => loadFirst(false),
    loadMore,
    destroy() {
      destroyed = true;
      generation += 1;
    },
  };
}
