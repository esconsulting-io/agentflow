/**
 * Pyodide picks its loader from the runtime it detects when its module is evaluated. SugarBun is not Node, a
 * browser page or a JavaScript shell, so Pyodide would stop with "Cannot determine runtime environment". A module
 * web worker is the runtime whose loader suits SugarBun: everything comes in through ``fetch``. Import this file
 * before "pyodide".
 */
const scope = globalThis as Record<string, unknown>;

/** Base URL Pyodide resolves its asset names against; the runner answers these requests from disk. */
export const ASSET_BASE_URL = "https://pyodide.invalid/";

class WorkerGlobalScope {
  // Pyodide checks `self instanceof WorkerGlobalScope`.
  static [Symbol.hasInstance](value: unknown): boolean {
    return value === globalThis;
  }
}

scope.WorkerGlobalScope ??= WorkerGlobalScope;
scope.self ??= globalThis;
scope.location ??= new URL(ASSET_BASE_URL);
