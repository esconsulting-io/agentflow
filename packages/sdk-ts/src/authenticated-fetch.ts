import type { AuthStrategy } from "./auth";

/** Fetch hook shared by generated JSON and SSE operations. Retry a 401 once. */
export function authenticatedFetch(
  strategy: AuthStrategy,
  send = globalThis.fetch,
  onRefresh?: () => void,
): typeof fetch {
  let refreshing: Promise<void> | undefined;
  let generation = 0;
  return async (input, init) => {
    const request = new Request(input, init);
    const applyHeaders = async () => {
      for (const [key, value] of Object.entries(await strategy.headers()))
        request.headers.set(key, value);
    };
    await applyHeaders();
    const initial = generation;
    const response = await send(request.clone());
    if (response.status !== 401) return response;
    await response.body?.cancel();
    if (generation === initial) {
      refreshing ??= strategy
        .refresh()
        .then(() => {
          generation++;
          onRefresh?.();
        })
        .finally(() => {
          refreshing = undefined;
        });
      await refreshing;
    }
    await applyHeaders();
    return send(request);
  };
}
