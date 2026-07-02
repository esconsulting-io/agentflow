const _originalFetch = globalThis.fetch.bind(globalThis);

export function installFetchShim(allowlist: string[]): void {
  const allowed = new Set(allowlist.map((host) => host.toLowerCase()));
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? new URL(input) : input instanceof URL ? input : new URL(input.url);
    if (!allowed.has(url.hostname.toLowerCase())) {
      throw new Error(`fetch to ${url.hostname} is not allowlisted`);
    }
    return _originalFetch(input, init);
  }) as typeof fetch;
}
