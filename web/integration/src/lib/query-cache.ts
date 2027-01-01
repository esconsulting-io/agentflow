export interface SwrCacheOptions {
  ttlMs: number;
  maxEntries?: number;
  clock?: () => number;
}

export interface SwrEntry<Value> {
  value: Value;
  at: number;
  fresh: boolean;
}

function abortError(): Error {
  const error = new Error("Aborted");
  error.name = "AbortError";
  return error;
}

function awaitWithSignal<T>(promise: Promise<T>, signal?: AbortSignal, onAbort?: () => void): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) {
    onAbort?.();
    return Promise.reject(signal.reason ?? abortError());
  }
  return new Promise<T>((resolve, reject) => {
    const abort = () => {
      onAbort?.();
      reject(signal.reason ?? abortError());
    };
    signal.addEventListener("abort", abort, { once: true });
    promise.then(
      value => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      reason => {
        signal.removeEventListener("abort", abort);
        reject(reason);
      },
    );
  });
}

export function createSingleFlight() {
  const flights = new Map<string, { promise: Promise<unknown>; controller: AbortController; waiters: number }>();

  function run<T>(key: string, signal: AbortSignal | undefined, loader: (shared: AbortSignal) => Promise<T>): Promise<T> {
    if (signal?.aborted) return Promise.reject(signal.reason ?? abortError());
    let flight = flights.get(key);
    if (!flight) {
      const controller = new AbortController();
      const created: { promise: Promise<unknown>; controller: AbortController; waiters: number } = {
        promise: Promise.resolve(),
        controller,
        waiters: 0,
      };
      created.promise = Promise.resolve()
        .then(() => {
          if (controller.signal.aborted) throw controller.signal.reason ?? abortError();
          return loader(controller.signal);
        })
        .finally(() => {
          if (flights.get(key) === created) flights.delete(key);
        });
      flights.set(key, created);
      flight = created;
    }
    const active = flight;
    active.waiters++;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      active.waiters--;
      if (active.waiters <= 0 && !active.controller.signal.aborted) {
        if (flights.get(key) === active) flights.delete(key);
        active.controller.abort();
      }
    };
    const tracked = (active.promise as Promise<T>).then(
      value => {
        released = true;
        active.waiters = Math.max(0, active.waiters - 1);
        return value;
      },
      reason => {
        released = true;
        active.waiters = Math.max(0, active.waiters - 1);
        throw reason;
      },
    );
    return awaitWithSignal(tracked, signal, release);
  }

  function clear() {
    for (const flight of flights.values()) flight.controller.abort();
    flights.clear();
  }

  return { run, clear, size: () => flights.size };
}

export function createSwrCache<Value>(options: SwrCacheOptions) {
  const ttlMs = options.ttlMs;
  const maxEntries = options.maxEntries ?? 100;
  const now = options.clock ?? (() => Date.now());
  const entries = new Map<string, { value: Value; at: number }>();
  const keyEpochs = new Map<string, number>();
  const singleFlight = createSingleFlight();
  let owner: string | null = null;
  let epoch = 0;

  function prune() {
    while (entries.size > maxEntries) {
      const oldest = entries.keys().next().value;
      if (oldest === undefined) break;
      entries.delete(oldest);
    }
  }

  function setOwner(next: string | null) {
    if (next === owner) return;
    owner = next;
    epoch++;
    entries.clear();
    keyEpochs.clear();
    singleFlight.clear();
  }

  function peekEntry(key: string): SwrEntry<Value> | null {
    const entry = entries.get(key);
    if (!entry) return null;
    entries.delete(key);
    entries.set(key, entry);
    return {
      value: structuredClone(entry.value),
      at: entry.at,
      fresh: now() - entry.at < ttlMs,
    };
  }

  function peek(key: string): Value | null {
    const entry = peekEntry(key);
    return entry?.fresh ? entry.value : null;
  }

  function fresh(key: string): boolean {
    const entry = entries.get(key);
    return Boolean(entry && now() - entry.at < ttlMs);
  }

  function set(key: string, value: Value) {
    entries.delete(key);
    entries.set(key, { value: structuredClone(value), at: now() });
    prune();
  }

  async function read(
    key: string,
    signal: AbortSignal | undefined,
    loader: (shared: AbortSignal) => Promise<Value>,
    readOptions?: { force?: boolean },
  ): Promise<Value> {
    if (!readOptions?.force) {
      const cached = peek(key);
      if (cached !== null) return cached;
    }
    const capturedEpoch = epoch;
    const capturedKeyEpoch = keyEpochs.get(key) ?? 0;
    const flightKey = `${capturedEpoch}:${capturedKeyEpoch}:${readOptions?.force ? "force:" : ""}${key}`;
    const value = await singleFlight.run(flightKey, signal, async shared => {
      const loaded = await loader(shared);
      if (epoch !== capturedEpoch) throw new Error("Cached workspace owner changed.");
      shared.throwIfAborted();
      if ((keyEpochs.get(key) ?? 0) === capturedKeyEpoch) set(key, loaded);
      return loaded;
    });
    if (epoch !== capturedEpoch) throw new Error("Cached workspace owner changed.");
    return structuredClone(value);
  }

  function invalidate(key?: string) {
    if (key === undefined) {
      epoch++;
      entries.clear();
      keyEpochs.clear();
      singleFlight.clear();
      return;
    }
    keyEpochs.set(key, (keyEpochs.get(key) ?? 0) + 1);
    entries.delete(key);
  }

  return {
    setOwner,
    peekEntry,
    peek,
    fresh,
    set,
    read,
    invalidate,
    clear: () => invalidate(),
  };
}

export function createVisibilityAwarePoller(options: {
  baseMs: number;
  maxMs?: number;
  onPoll: () => void | Promise<void>;
}) {
  const maxMs = options.maxMs ?? options.baseMs * 4;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let running = false;
  let runId = 0;
  let delay = options.baseMs;
  let pendingWhileHidden = false;

  const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function invokePoll(id: number) {
    void Promise.resolve()
      .then(() => options.onPoll())
      .catch(() => {})
      .finally(() => {
        if (running && id === runId) scheduleNext();
      });
  }

  function scheduleNext() {
    clearTimer();
    if (!running) return;
    if (isHidden()) {
      pendingWhileHidden = true;
      return;
    }
    const id = runId;
    timer = setTimeout(() => {
      timer = null;
      if (!running || id !== runId) return;
      if (isHidden()) {
        pendingWhileHidden = true;
        return;
      }
      const next = Math.min(maxMs, Math.round(delay * 1.5));
      delay = next;
      invokePoll(id);
    }, delay);
  }

  function onVisibilityChange() {
    if (!running || isHidden()) return;
    if (pendingWhileHidden) {
      pendingWhileHidden = false;
      delay = options.baseMs;
      invokePoll(runId);
    }
  }

  function start() {
    if (running) return;
    running = true;
    runId++;
    delay = options.baseMs;
    pendingWhileHidden = false;
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    scheduleNext();
  }

  function stop() {
    if (!running) return;
    running = false;
    runId++;
    pendingWhileHidden = false;
    clearTimer();
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
  }

  function resetBackoff() {
    delay = options.baseMs;
  }

  return { start, stop, resetBackoff, active: () => running };
}
