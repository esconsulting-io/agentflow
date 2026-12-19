export interface WarmFlight<T> {
  start(run: (signal: AbortSignal) => Promise<T>): void;
  adopt(signal: AbortSignal): Promise<T> | null;
  cancel(): void;
}

interface ActiveWarmFlight<T> {
  controller: AbortController;
  consumers: Set<symbol>;
  adopted: boolean;
  settled: boolean;
  promise: Promise<T>;
}

export function createWarmFlight<T>(): WarmFlight<T> {
  let active: ActiveWarmFlight<T> | null = null;

  function cancel() {
    if (!active) return;
    const current = active;
    active = null;
    if (!current.settled) current.controller.abort();
  }

  function start(run: (signal: AbortSignal) => Promise<T>) {
    if (active && !active.settled && !active.controller.signal.aborted) return;
    const controller = new AbortController();
    const created: ActiveWarmFlight<T> = {
      controller,
      consumers: new Set(),
      adopted: false,
      settled: false,
      promise: null!,
    };
    created.promise = Promise.resolve()
      .then(() => run(controller.signal))
      .finally(() => {
        created.settled = true;
        if (active === created) active = null;
      });
    void created.promise.catch(() => {});
    active = created;
  }

  function adopt(signal: AbortSignal): Promise<T> | null {
    if (!active || active.settled || active.controller.signal.aborted) return null;
    const current = active;
    current.adopted = true;
    const consumer = Symbol();
    current.consumers.add(consumer);
    return new Promise<T>((resolve, reject) => {
      function cleanup() {
        signal.removeEventListener('abort', onAbort);
        current.consumers.delete(consumer);
        if (!current.settled && current.adopted && current.consumers.size === 0) {
          if (active === current) active = null;
          current.controller.abort();
        }
      }
      function onAbort() {
        cleanup();
        reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
      }
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener('abort', onAbort, { once: true });
      current.promise.then(
        value => {
          cleanup();
          if (signal.aborted) reject(signal.reason);
          else resolve(value);
        },
        error => {
          cleanup();
          reject(error);
        },
      );
    });
  }

  return { start, adopt, cancel };
}
