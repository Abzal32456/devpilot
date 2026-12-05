/**
 * Polls `fetch` while `shouldContinue(data)` says something is still running.
 *
 * - success: reset the failure count, publish the data, schedule the next tick only if still active
 * - failure: back off (interval x2, x4, ...), after `maxFailures` in a row stop and report "lost";
 *   `retry()` is the manual way back
 * - 401: stop for good and call `onUnauthorized` (the caller sends the user to the login page)
 * - `stop()` (component unmount) cancels the timer and makes every in-flight result a no-op
 */

export type PollStatus = "idle" | "polling" | "lost";

export interface PollerOptions<T> {
  fetch: () => Promise<T>;
  shouldContinue: (data: T) => boolean;
  onData: (data: T) => void;
  onStatus?: (status: PollStatus) => void;
  onUnauthorized: () => void;
  isUnauthorized: (error: unknown) => boolean;
  intervalMs?: number;
  maxFailures?: number;
}

export interface Poller {
  /** Fetch now, then keep going while active. Also the way to resume after an action. */
  refresh(): void;
  /** Manual retry after "lost": resets the failure count. */
  retry(): void;
  stop(): void;
}

export const POLL_MS = 3000;
export const MAX_FAILURES = 3;

export function createPoller<T>(options: PollerOptions<T>): Poller {
  const interval = options.intervalMs ?? POLL_MS;
  const maxFailures = options.maxFailures ?? MAX_FAILURES;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let failures = 0;
  let generation = 0; // bumped by every refresh/stop: older in-flight results are ignored
  let stopped = false;

  const clear = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  };
  const schedule = (delay: number) => {
    clear();
    timer = setTimeout(() => void tick(), delay);
  };

  async function tick(): Promise<void> {
    clear();
    const mine = ++generation;
    options.onStatus?.("polling");
    try {
      const data = await options.fetch();
      if (stopped || mine !== generation) return;
      failures = 0;
      options.onData(data);
      if (options.shouldContinue(data)) schedule(interval);
      else options.onStatus?.("idle");
    } catch (error) {
      if (stopped || mine !== generation) return;
      if (options.isUnauthorized(error)) {
        stopped = true;
        options.onUnauthorized();
        return;
      }
      failures += 1;
      if (failures >= maxFailures) {
        options.onStatus?.("lost");
        return;
      }
      schedule(interval * 2 ** failures); // 2x, 4x, ...
    }
  }

  return {
    refresh() {
      stopped = false;
      void tick();
    },
    retry() {
      failures = 0;
      stopped = false;
      void tick();
    },
    stop() {
      stopped = true;
      generation += 1;
      clear();
    },
  };
}
