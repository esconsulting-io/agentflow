export interface SessionAuthorityCache {
  wrapFetch(baseFetch: typeof fetch, allowReadCache: () => boolean): typeof fetch;
  seedFetch(baseFetch: typeof fetch): typeof fetch;
  invalidate(): void;
  retire(): void;
}

interface CacheEntry {
  at: number;
  adminProbe: boolean;
  status: number;
  statusText: string;
  headers: [string, string][];
  body: string;
}

interface BufferedResponse {
  status: number;
  statusText: string;
  headers: [string, string][];
  body: string;
}

interface Flight {
  generation: number;
  adminProbe: boolean;
  controller: AbortController;
  consumers: Set<symbol>;
  promise: Promise<BufferedResponse>;
  settled: boolean;
}

const IGNORED_HEADERS = new Set(['accept', 'content-type', 'user-agent']);

function isAdminProbeEndpoint(pathname: string, method: string): boolean {
  if (method === 'GET') {
    return (
      pathname.endsWith('/api/v1/toolkits') ||
      pathname.endsWith('/api/v1/llm/config') ||
      pathname.endsWith('/api/v1/admin/scopes/providers') ||
      pathname.endsWith('/api/v1/admin/scopes/path') ||
      pathname.endsWith('/api/v1/admin/scopes/effective-config')
    );
  }
  if (method === 'POST') {
    return (
      pathname.endsWith('/api/v1/admin/scopes/effective-config') ||
      pathname.endsWith('/api/v1/admin/scopes/effective-config/resolve')
    );
  }
  return false;
}

function isCacheableAuthorityRequest(url: URL, method: string): boolean {
  const path = url.pathname;
  if (method === 'GET') {
    if (
      (path.endsWith('/api/v1/settings') ||
        path.endsWith('/api/v1/toolkits') ||
        path.endsWith('/api/v1/agents') ||
        path.endsWith('/api/v1/admin/scopes/providers')) &&
      url.search === ''
    ) {
      return true;
    }
    return path.endsWith('/api/v1/admin/scopes/path') || path.endsWith('/api/v1/admin/scopes/effective-config');
  }
  if (method === 'POST') {
    return (
      path.endsWith('/api/v1/admin/scopes/effective-config') ||
      path.endsWith('/api/v1/admin/scopes/effective-config/resolve')
    );
  }
  return false;
}

function buildCacheKey(input: RequestInfo | URL, init: RequestInit | undefined, url: URL, method: string): string | null {
  if (!isCacheableAuthorityRequest(url, method)) return null;
  let bodyText = '';
  if (method === 'POST') {
    if (typeof init?.body === 'string') bodyText = init.body;
    else if (init?.body != null || (input instanceof Request && input.body !== null)) return null;
  }
  const merged = new Headers(input instanceof Request ? input.headers : undefined);
  if (init?.headers) {
    new Headers(init.headers).forEach((value, name) => {
      merged.set(name, value);
    });
  }
  const normalizedHeaders: [string, string][] = [];
  merged.forEach((value, name) => {
    const lower = name.toLowerCase();
    if (!IGNORED_HEADERS.has(lower)) normalizedHeaders.push([lower, value]);
  });
  normalizedHeaders.sort((a, b) => a[0].localeCompare(b[0]));
  const sortedParams = [...url.searchParams.entries()].sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]));
  return JSON.stringify([url.origin + url.pathname, sortedParams, method, bodyText, normalizedHeaders]);
}

function toResponse(value: BufferedResponse): Response {
  const body = value.status === 204 || value.status === 205 || value.status === 304 ? null : value.body;
  return new Response(body, {
    status: value.status,
    statusText: value.statusText,
    headers: new Headers(value.headers),
  });
}

export function createSessionAuthorityCache(options?: {
  ttlMs?: number;
  maxEntries?: number;
  clock?: () => number;
}): SessionAuthorityCache {
  const ttlMs = options?.ttlMs ?? 15_000;
  const maxEntries = options?.maxEntries ?? 32;
  const clock = options?.clock ?? Date.now;
  const entries = new Map<string, CacheEntry>();
  const flights = new Map<string, Flight>();
  let generation = 0;
  let retired = false;

  function invalidate() {
    generation++;
    entries.clear();
    flights.clear();
  }

  function retire() {
    retired = true;
    const activeFlights = [...flights.values()];
    invalidate();
    for (const flight of activeFlights) {
      flight.controller.abort();
    }
  }

  function store(key: string, adminProbe: boolean, value: BufferedResponse) {
    if (entries.has(key)) entries.delete(key);
    else if (entries.size >= maxEntries) {
      const oldest = entries.keys().next().value;
      if (oldest !== undefined) entries.delete(oldest);
    }
    entries.set(key, { at: clock(), adminProbe, ...value });
  }

  function hasCachedOrInFlightAdminProbe(excludeFlight?: Flight): boolean {
    for (const entry of entries.values()) {
      if (entry.adminProbe) return true;
    }
    for (const flight of flights.values()) {
      if (flight !== excludeFlight && flight.adminProbe && !flight.settled) return true;
    }
    return false;
  }

  function handleStatusInvalidation(status: number, pathname: string, method: string, excludeFlight?: Flight) {
    if (status === 401) {
      invalidate();
      return;
    }
    if (status === 403) {
      if (!isAdminProbeEndpoint(pathname, method) || hasCachedOrInFlightAdminProbe(excludeFlight)) {
        invalidate();
      }
    }
  }

  function wrapFetch(baseFetch: typeof fetch, allowReadCache: () => boolean): typeof fetch {
    return async (input, init) => {
      if (retired) return baseFetch(input, init);
      const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const url = new URL(rawUrl, 'https://authority-cache.invalid');
      const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
      const key = buildCacheKey(input, init, url, method);

      if (!key) {
        const isWrite = method !== 'GET' && method !== 'HEAD';
        if (isWrite) invalidate();
        try {
          const response = await baseFetch(input, init);
          handleStatusInvalidation(response.status, url.pathname, method);
          return response;
        } finally {
          if (isWrite) invalidate();
        }
      }

      if (!allowReadCache()) {
        invalidate();
        const response = await baseFetch(input, init);
        handleStatusInvalidation(response.status, url.pathname, method);
        return response;
      }

      const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
      signal?.throwIfAborted();

      const cached = entries.get(key);
      if (cached) {
        const age = clock() - cached.at;
        if (age >= 0 && age < ttlMs) {
          return toResponse(cached);
        }
        entries.delete(key);
      }

      const adminProbe = isAdminProbeEndpoint(url.pathname, method);
      let flight = flights.get(key);
      if (!flight || flight.controller.signal.aborted || flight.generation !== generation) {
        const controller = new AbortController();
        const startedGeneration = generation;
        const created: Flight = {
          generation: startedGeneration,
          adminProbe,
          controller,
          consumers: new Set(),
          settled: false,
          promise: null!,
        };
        created.promise = (async () => {
          const response = await baseFetch(input, { ...init, signal: controller.signal });
          handleStatusInvalidation(response.status, url.pathname, method, created);
          const body = await response.text();
          const headers: [string, string][] = [];
          response.headers.forEach((value, name) => {
            headers.push([name, value]);
          });
          const buffered: BufferedResponse = {
            status: response.status,
            statusText: response.statusText,
            headers,
            body,
          };
          const contentType = response.headers.get('content-type') ?? '';
          if (
            response.status === 200 &&
            contentType.includes('application/json') &&
            !contentType.includes('text/event-stream') &&
            !retired &&
            generation === startedGeneration
          ) {
            store(key, adminProbe, buffered);
          }
          return buffered;
        })().finally(() => {
          created.settled = true;
          if (flights.get(key) === created) flights.delete(key);
        });
        flights.set(key, created);
        flight = created;
      }

      const activeFlight = flight;
      const consumer = Symbol();
      activeFlight.consumers.add(consumer);
      return new Promise<Response>((resolve, reject) => {
        function cleanup() {
          signal?.removeEventListener('abort', onAbort);
          activeFlight.consumers.delete(consumer);
          if (!activeFlight.settled && activeFlight.consumers.size === 0) {
            activeFlight.controller.abort();
          }
        }
        function onAbort() {
          cleanup();
          reject(signal?.reason ?? new DOMException('Aborted', 'AbortError'));
        }
        if (signal?.aborted) {
          onAbort();
          return;
        }
        signal?.addEventListener('abort', onAbort, { once: true });
        activeFlight.promise.then(
          buffered => {
            cleanup();
            if (signal?.aborted) reject(signal.reason);
            else resolve(toResponse(buffered));
          },
          error => {
            cleanup();
            reject(error);
          },
        );
      });
    };
  }

  function seedFetch(baseFetch: typeof fetch): typeof fetch {
    return async (input, init) => {
      if (retired) return baseFetch(input, init);
      const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const url = new URL(rawUrl, 'https://authority-cache.invalid');
      const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
      const key = buildCacheKey(input, init, url, method);
      const isWrite = !key && method !== 'GET' && method !== 'HEAD';
      if (isWrite) invalidate();
      const startedGeneration = generation;
      try {
        const response = await baseFetch(input, init);
        if (response.status === 401 || response.status === 403) {
          handleStatusInvalidation(response.status, url.pathname, method);
        } else if (key && response.status === 200 && !retired && generation === startedGeneration) {
          const contentType = response.headers.get('content-type') ?? '';
          if (contentType.includes('application/json') && !contentType.includes('text/event-stream')) {
            try {
              const cloned = response.clone();
              const headers: [string, string][] = [];
              response.headers.forEach((value, name) => {
                headers.push([name, value]);
              });
              const body = await cloned.text();
              if (!retired && generation === startedGeneration) {
                store(key, isAdminProbeEndpoint(url.pathname, method), {
                  status: response.status,
                  statusText: response.statusText,
                  headers,
                  body,
                });
              }
            } catch {
              void 0;
            }
          }
        }
        return response;
      } finally {
        if (isWrite) invalidate();
      }
    };
  }

  return { wrapFetch, seedFetch, invalidate, retire };
}
