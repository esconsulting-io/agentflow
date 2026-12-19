import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue';
import { delay, hasReadRetryCapacity, readFailure, readRetryDelays, readRetryLimit, reserveReadRetry, rememberReadRateLimit } from '../lib/read-recovery';

export { readFailure } from '../lib/read-recovery';

export function useReadRecovery<T>(isVisible = () => true) {
  type Read = (signal: AbortSignal) => Promise<T>;
  type Cycle = {
    controller: AbortController;
    read: Read;
    onFailure?: (reason: unknown) => void;
    failures: number;
    firstFailure: number;
    nextAttempt: number;
    retryable: boolean;
  };

  const pending = ref(false);
  const failed = ref(false);
  const reason = shallowRef<unknown>();
  const online = ref(navigator.onLine);
  const now = ref(Date.now());
  const unavailable = computed(() => pending.value || !online.value || now.value < readRetryLimit.value);
  let current: Cycle | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;

  function cancel() {
    current?.controller.abort();
    current = undefined;
    clearTimeout(timer);
    pending.value = false;
    failed.value = false;
    reason.value = undefined;
  }

  function schedule() {
    clearTimeout(timer);
    now.value = Date.now();
    if (!current || pending.value || !online.value || document.hidden || !isVisible()) return;
    if (!current.retryable && now.value >= readRetryLimit.value) return;
    const wait = Math.max(readRetryLimit.value, current.retryable ? current.nextAttempt : 0) - now.value;
    timer = setTimeout(() => {
      now.value = Date.now();
      if (current?.retryable) queueRetry(current);
    }, Math.max(0, Math.min(wait, 2_147_483_647)));
  }

  function queueRetry(cycle: Cycle) {
    if (cycle !== current || pending.value || !navigator.onLine || document.hidden || !isVisible()) return;
    if (Date.now() < Math.max(cycle.nextAttempt, readRetryLimit.value)) {
      schedule();
      return;
    }
    if (!hasReadRetryCapacity()) {
      timer = setTimeout(() => queueRetry(cycle), 250);
      return;
    }
    void execute(cycle, false, true).catch(() => {});
  }

  async function execute(cycle: Cycle, first: boolean, retrying = false): Promise<T> {
    const signal = cycle.controller.signal;
    clearTimeout(timer);
    pending.value = true;
    const release = retrying ? reserveReadRetry() : undefined;
    try {
      const remaining = 30_000 - (Date.now() - cycle.firstFailure);
      const attemptSignal = retrying && cycle.failures <= readRetryDelays.length && remaining > 0
        ? AbortSignal.any([signal, AbortSignal.timeout(remaining)])
        : signal;
      const result = await cycle.read(attemptSignal);
      signal.throwIfAborted();
      current = undefined;
      failed.value = false;
      reason.value = undefined;
      return result;
    } catch (error) {
      if (cycle !== current || signal.aborted) throw error;
      const failure = readFailure(error);
      reason.value = error;
      cycle.onFailure?.(error);
      now.value = Date.now();
      rememberReadRateLimit(failure);
      if (++cycle.failures === 1) cycle.firstFailure = now.value;
      cycle.retryable = failure.retryable;
      const backoff = readRetryDelays[cycle.failures - 1] ?? 60_000;
      const nextDelay = Math.min(backoff * (1 + Math.random() * 0.15), 60_000);
      cycle.nextAttempt = now.value + (now.value + nextDelay - cycle.firstFailure <= 30_000 ? nextDelay : 60_000);
      if (first && failure.retryable && navigator.onLine && !document.hidden && readRetryLimit.value <= cycle.nextAttempt) {
        await delay(cycle.nextAttempt - now.value, signal);
        signal.throwIfAborted();
        if (navigator.onLine && !document.hidden && hasReadRetryCapacity() && Date.now() >= readRetryLimit.value) {
          return await execute(cycle, false, true);
        }
      }
      failed.value = true;
      throw error;
    } finally {
      release?.();
      if (cycle === current || !current && !signal.aborted) {
        pending.value = false;
        if (failed.value) schedule();
      }
    }
  }

  function start(read: Read, onFailure?: Cycle['onFailure']) {
    cancel();
    const cycle: Cycle = { controller: new AbortController(), read, onFailure, failures: 0, firstFailure: 0, nextAttempt: 0, retryable: false };
    current = cycle;
    return execute(cycle, true);
  }

  function retry() {
    now.value = Date.now();
    if (!current || !failed.value || unavailable.value) return;
    clearTimeout(timer);
    current.nextAttempt = now.value;
    queueRetry(current);
  }

  function wake() {
    online.value = navigator.onLine;
    schedule();
  }

  watch(readRetryLimit, schedule);
  window.addEventListener('online', wake);
  window.addEventListener('offline', wake);
  document.addEventListener('visibilitychange', wake);
  onScopeDispose(() => {
    cancel();
    window.removeEventListener('online', wake);
    window.removeEventListener('offline', wake);
    document.removeEventListener('visibilitychange', wake);
  });

  return { pending, failed, reason, unavailable, start, retry, cancel, wake };
}
