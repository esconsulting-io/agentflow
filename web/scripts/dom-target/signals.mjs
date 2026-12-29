const queues = [new Set(), new Set(), new Set()];
let pending;
let observer;
let scope;
const raw = new WeakMap();
const fixed = new WeakSet();
const proxies = [new WeakMap(), new WeakMap()];
const links = new WeakMap();
const cell = Symbol("cell");
const iteration = Symbol("iteration");

function flush() {
  const repeats = new Map();
  try {
    for (;;) {
      const queue = queues.find(q => q.size);
      if (!queue) break;
      let job = queue.values().next().value;
      if (queue === queues[1]) {
        for (const pending of queue) if (pending.depth < job.depth) job = pending;
      }
      queue.delete(job);
      const runs = (repeats.get(job) ?? 0) + 1;
      if (runs > 100) throw new Error("Recursive screen update: " + (job.screenName ?? job.name));
      repeats.set(job, runs);
      job();
    }
  } finally {
    for (const queue of queues) queue.clear();
    pending = undefined;
  }
}
export function enqueue(job, priority = 0) {
  queues[priority].add(job);
  pending ??= Promise.resolve().then(flush);
}
export function clearRender(job) { queues[1].delete(job); }
export function nextTick(fn) { return (pending ?? Promise.resolve()).then(fn); }
export function inScope(owner, fn) {
  const parent = scope;
  scope = owner;
  try { return fn(); } finally { scope = parent; }
}
export function untracked(fn) {
  const parent = observer;
  observer = undefined;
  try { return fn(); } finally { observer = parent; }
}
export const getCurrentInstance = () => scope;
export const onScopeDispose = fn => scope?.cleanup.push(fn);
function track(target, key) {
  if (!observer) return;
  if (!links.has(target)) links.set(target, new Map());
  const deps = links.get(target);
  if (!deps.has(key)) deps.set(key, new Set());
  const listeners = deps.get(key);
  listeners.add(observer);
  observer.links.add(listeners);
}
function notify(target, ...keys) {
  const deps = links.get(target);
  if (!deps) return;
  const jobs = new Set();
  for (const key of keys) for (const job of deps.get(key) ?? []) jobs.add(job);
  for (const job of jobs) if (observer !== job) job.schedule();
}
export function effect(fn, schedule) {
  const owner = scope;
  const disconnect = () => {
    for (const dep of run.links) dep.delete(run);
    run.links.clear();
  };
  function run() {
    if (run.stopped) return;
    disconnect();
    const parent = observer;
    observer = run;
    try { return inScope(owner, fn); } finally { observer = parent; }
  }
  run.links = new Set();
  run.schedule = schedule;
  run.stop = () => { run.stopped = true; disconnect(); };
  onScopeDispose(run.stop);
  return run;
}

export const toRaw = value => raw.get(value) ?? value;
export function markRaw(value) { fixed.add(value); return value; }
export const isRef = value => Boolean(value?.[cell]);
export const unref = value => isRef(value) ? value.value : value;
export function triggerRef(value) { notify(value, "value"); }
export function shallowRef(initial) {
  if (isRef(initial)) return initial;
  return {
    [cell]: true,
    get value() { track(this, "value"); return initial; },
    set value(next) {
      if (Object.is(initial, next)) return;
      initial = next;
      triggerRef(this);
    },
  };
}
export function ref(initial) {
  if (isRef(initial)) return initial;
  const state = shallowRef(reactive(initial));
  return {
    [cell]: true,
    get value() { track(this, "value"); return state.value; },
    set value(next) { state.value = reactive(next); },
  };
}
function wrap(target, shallow) {
  if (!target || typeof target !== "object" || fixed.has(target) || raw.has(target) || isRef(target) || !Object.isExtensible(target)) return target;
  const cache = proxies[Number(shallow)];
  if (cache.has(target)) return cache.get(target);
  const collection = target instanceof Map || target instanceof Set;
  const list = Array.isArray(target);
  if (!collection && !list && ![null, Object.prototype].includes(Object.getPrototypeOf(target))) return target;
  const convert = value => shallow ? value : reactive(value);
  const proxy = new Proxy(target, {
    get(obj, key, receiver) {
      if (key === cell) return false;
      if (collection) {
        track(obj, iteration);
        if (key === "get") return id => convert(obj.get(toRaw(id)));
        if (key === "set" || key === "add") return (id, value) => {
          const changed = !obj.has(id) || (key === "set" && !Object.is(obj.get(id), value));
          obj[key](id, value);
          if (changed) notify(obj, iteration);
          return proxy;
        };
        if (key === "delete" || key === "clear") return (...args) => {
          const size = obj.size;
          const result = obj[key](...args);
          if (obj.size !== size) notify(obj, iteration);
          return result;
        };
        const value = obj[key];
        return typeof value === "function" ? value.bind(obj) : value;
      }
      track(obj, key);
      const value = Reflect.get(obj, key, receiver);
      return !shallow && !list && isRef(value) ? value.value : convert(value);
    },
    has(obj, key) { track(obj, key); return Reflect.has(obj, key); },
    ownKeys(obj) { track(obj, iteration); return Reflect.ownKeys(obj); },
    set(obj, key, value) {
      if (!shallow && !list && isRef(obj[key]) && !isRef(value)) { obj[key].value = value; return true; }
      if (Object.hasOwn(obj, key) && Object.is(obj[key], value)) return true;
      const result = Reflect.set(obj, key, value);
      notify(obj, key, iteration, ...(list ? ["length"] : []));
      return result;
    },
    deleteProperty(obj, key) {
      const existed = Object.hasOwn(obj, key);
      const result = Reflect.deleteProperty(obj, key);
      if (existed) notify(obj, key, iteration);
      return result;
    },
  });
  cache.set(target, proxy);
  raw.set(proxy, target);
  return proxy;
}
export const reactive = target => wrap(target, false);
export const shallowReactive = target => wrap(target, true);

export function computed(getter) {
  let stale = true, saved;
  const read = effect(() => (typeof getter === "function" ? getter(saved) : getter.get(saved)), () => {
    if (!stale) { stale = true; triggerRef(result); }
  });
  const result = {
    [cell]: true,
    get value() {
      track(result, "value");
      if (stale) { saved = read(); stale = false; }
      return saved;
    },
    set value(value) { getter.set(value); },
  };
  return result;
}
function traverse(value, seen = new Set()) {
  if (value && typeof value === "object" && !seen.has(value)) {
    seen.add(value);
    if (value instanceof Set || value instanceof Map) value.forEach(child => traverse(child, seen));
    else for (const key of Object.keys(value)) traverse(value[key], seen);
  }
  return value;
}
export function watch(source, callback, options = {}) {
  let old, cleanup, started = false;
  const each = Array.isArray(source) && !raw.has(source);
  const read = item => typeof item === "function" ? item() : unref(item);
  const clear = () => { const fn = cleanup; cleanup = undefined; fn?.(); };
  const register = fn => { cleanup = fn; };
  const run = effect(() => {
    if (!callback) { clear(); return source(register); }
    const next = each ? source.map(read) : read(source);
    return options.deep || raw.has(source) ? traverse(next) : next;
  }, () => options.flush === "sync" ? update() : enqueue(update, options.flush === "post" ? 2 : 0));
  function update() {
    if (run.stopped) return;
    const next = run();
    if (!callback) return;
    const changed = !started || options.deep || raw.has(source) ||
      (each ? next.some((item, i) => !Object.is(item, old[i])) : !Object.is(next, old));
    if (changed) {
      const previous = old;
      old = next;
      started = true;
      clear();
      untracked(() => callback(next, previous ?? (each ? [] : previous), register));
      if (options.once) stop();
    }
  }
  update.screenName = scope?.type.__name ?? scope?.type.name;
  function stop() { run.stop(); clear(); }
  onScopeDispose(stop);
  if (callback && !options.immediate) { old = run(); started = true; }
  else if (!callback && options.flush === "post") enqueue(update, 2);
  else update();
  return stop;
}
export const watchEffect = (fn, options) => watch(fn, null, options);
export const watchPostEffect = fn => watchEffect(fn, { flush: "post" });
