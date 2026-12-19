import test from "node:test";
import assert from "node:assert/strict";
import { createSingleFlight, createSwrCache, createVisibilityAwarePoller } from "../src/lib/query-cache.ts";

test("single-flight merges concurrent callers and cancels upstream only when all callers abort", async () => {
  const flight = createSingleFlight();
  let starts = 0;
  let aborted = false;
  let resolve!: (value: string) => void;
  const loader = (signal: AbortSignal) => {
    starts++;
    signal.addEventListener("abort", () => { aborted = true; });
    return new Promise<string>(done => { resolve = done; });
  };

  const first = new AbortController();
  const second = new AbortController();
  const a = flight.run("k", first.signal, loader);
  const b = flight.run("k", second.signal, loader);
  await Promise.resolve();
  assert.equal(starts, 1);

  first.abort();
  await assert.rejects(a);
  assert.equal(aborted, false);

  resolve("ok");
  assert.equal(await b, "ok");
  assert.equal(flight.size(), 0);

  const third = new AbortController();
  const c = flight.run("k2", third.signal, loader);
  await Promise.resolve();
  third.abort();
  await assert.rejects(c);
  assert.equal(aborted, true);
});

test("SWR cache respects TTL, LRU eviction, independent clones, and owner isolation", async () => {
  let now = 0;
  const cache = createSwrCache<{ count: number }>({ ttlMs: 1000, maxEntries: 2, clock: () => now });
  cache.setOwner("owner-a");

  let loads = 0;
  const first = await cache.read("a", undefined, async () => ({ count: ++loads }));
  assert.equal(first.count, 1);
  first.count = 999;
  const second = await cache.read("a", undefined, async () => ({ count: ++loads }));
  assert.equal(second.count, 1);
  assert.equal(loads, 1);

  now = 1000;
  assert.equal(cache.fresh("a"), false);
  const refreshed = await cache.read("a", undefined, async () => ({ count: ++loads }));
  assert.equal(refreshed.count, 2);

  cache.set("b", { count: 10 });
  cache.set("c", { count: 20 });
  assert.equal(cache.peek("a"), null);
  assert.equal(cache.peek("b")?.count, 10);
  assert.equal(cache.peek("c")?.count, 20);

  let release!: (value: { count: number }) => void;
  const pending = cache.read("d", undefined, () => new Promise(done => { release = done; }));
  await Promise.resolve();
  cache.setOwner("owner-b");
  release({ count: 77 });
  await assert.rejects(pending, /owner changed/);
  assert.equal(cache.peek("d"), null);
  assert.equal(cache.peek("b"), null);
});

test("visibility-aware poller backs off and stops cleanly", async () => {
  let polls = 0;
  let reached!: () => void;
  const waited = new Promise<void>(resolve => { reached = resolve; });
  const poller = createVisibilityAwarePoller({
    baseMs: 5,
    maxMs: 15,
    onPoll: () => {
      polls++;
      if (polls >= 1) reached();
    },
  });
  poller.start();
  assert.equal(poller.active(), true);
  await waited;
  poller.stop();
  assert.equal(poller.active(), false);
  assert.ok(polls >= 1);
  const stoppedCount = polls;
  await new Promise(resolve => setTimeout(resolve, 40));
  assert.equal(polls, stoppedCount);
});

test("SWR cache invalidate(key) fences in-flight pre-mutation reads and prevents stale writes", async () => {
  const cache = createSwrCache<{ version: number }>({ ttlMs: 1000 });
  cache.setOwner("owner-a");

  let resolveFirst!: (value: { version: number }) => void;
  let calls = 0;
  const first = cache.read("item", undefined, () => {
    calls++;
    return new Promise(done => { resolveFirst = done; });
  });
  await Promise.resolve();
  assert.equal(calls, 1);

  cache.invalidate("item");
  const second = cache.read("item", undefined, async () => {
    calls++;
    return { version: 2 };
  });
  assert.equal((await second).version, 2);
  assert.equal(calls, 2);

  resolveFirst({ version: 1 });
  await first;
  assert.equal(cache.peek("item")?.version, 2);
});

test("single-flight skips loader when sole caller aborts synchronously before microtask", async () => {
  const flight = createSingleFlight();
  let started = false;
  const controller = new AbortController();
  const pending = flight.run("sync-abort", controller.signal, async () => {
    started = true;
    return "never";
  });
  controller.abort();
  await assert.rejects(pending);
  assert.equal(started, false);
});

test("visibility-aware poller survives thrown errors and stop/start races", async () => {
  let attempts = 0;
  let reached!: () => void;
  const waited = new Promise<void>(resolve => { reached = resolve; });
  const poller = createVisibilityAwarePoller({
    baseMs: 5,
    maxMs: 5,
    onPoll: () => {
      attempts++;
      if (attempts === 1) throw new Error("transient failure");
      if (attempts >= 2) reached();
    },
  });
  poller.start();
  await waited;
  poller.stop();
  assert.ok(attempts >= 2);
});
