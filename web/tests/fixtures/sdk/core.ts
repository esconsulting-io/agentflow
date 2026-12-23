// Synthetic wire responses for the installed SDK's parsers. Never connected-data evidence.
// Foundation-owned core: request parsing, recorded calls, failure/ordering controls, scope and
// catalog reads, and the composition of the per-domain handler modules in this folder.
import {sdk3Domain} from "./sdk3-domain.ts";
import type { AgentTarget, WireCall, WireDomain, WireMatch, WireRequest } from "./types.ts";
import { isWrite, matches, wireKey } from "./types.ts";
import { authorizedPath, createWireState } from "./state.ts";
import { createDomain } from "./create.ts";
import { configDomain } from "./config.ts";
import { responseFormatDomain } from "./response-format.ts";
import { chipsDomain } from "./chips.ts";
import { instructionsDomain } from "./instructions.ts";
import { promptBuilderDomain } from "./prompt-builder.ts";
import { resourcesDomain } from "./resources.ts";
import { knowledgeBaseWire, knowledgeBasesDomain } from "./knowledge-bases.ts";
import { resourceDetailsDomain } from "./resource-details.ts";
import { relationshipsDomain } from "./relationships.ts";
import { deleteDomain } from "./delete.ts";
import { aggregateSaveDomain } from "./aggregate-save.ts";

export * from "./types.ts";
export { authorizedPath, otherProductId, productId, ref, rootId, specialistId } from "./state.ts";

/** Workspace scope and agent catalog reads that every scene depends on. */
const catalogDomain: WireDomain = {
  name: "catalog",
  handle(request) {
    const { path, url, state } = request;
    if (path === "/api/v1/settings" && request.method === "GET") return request.reply({settings:{}, user_id:"fixture-user", tenant_name:"fixture-tenant-a"});
    if (path === "/api/v1/llm/config" && request.method === "GET") return request.reply({detail:"Tenant admin access required"}, 403);
    if (path === "/api/v1/agents") return request.reply(state.roots);
    if (path === "/api/v1/admin/scopes/extension-settings" && request.method === "GET") return request.reply({ version: 0, sections: [] });
    if (path === "/api/v1/admin/scopes/providers") return request.reply({ providers: state.scopeProviders });
    if (path === "/api/v1/admin/scopes/options") {
      const items = state.scopeOptions.filter(item => item.level_id === url.searchParams.get("level_id") && item.parent_value === (url.searchParams.get("parent_value") || null));
      return request.reply({ items, options: items });
    }
    if (path === "/api/v1/admin/scopes/path") return request.reply(state.scopePaths.get(url.searchParams.get("scope_id") ?? "") ?? authorizedPath);
    if (path === "/api/v1/admin/scopes/effective-config" || path === "/api/v1/admin/scopes/effective-config/resolve") {
      const saved = state.effectiveByProvider.get(String(request.body.provider_id ?? url.searchParams.get("provider_id") ?? "standalone")) ?? state.effective;
      return request.reply({ ...saved, path: state.scopePaths.get(url.searchParams.get("scope_id") ?? "")?.path ?? [] });
    }
    const list = /^\/api\/v1\/agent\/([^/]+)\/subagents$/.exec(path);
    if (list && request.method === "GET") return request.reply(state.subs.filter(sub => state.parents.get(sub.id) === list[1] || url.searchParams.get("include_unavailable") === "true" && !((state.configs[sub.id] as { parent_ids?: string[] }).parent_ids ?? []).length));
    return undefined;
  },
};
/** Order matters only where two domains answer the same method and path; today none do. */
export const wireDomains: readonly WireDomain[] = [sdk3Domain,catalogDomain, createDomain, configDomain, responseFormatDomain, chipsDomain, instructionsDomain, promptBuilderDomain, knowledgeBasesDomain, resourcesDomain, resourceDetailsDomain, relationshipsDomain, deleteDomain, aggregateSaveDomain];

export interface WireHold {
  /** Resolves when a matching request has been processed and is waiting to answer. */
  readonly held: Promise<WireCall>;
  /** Let the held response finish. */
  release(): void;
}
function gate<T = void>() { let resolve!: (value: T) => void;const promise = new Promise<T>(done => resolve = done);return { promise, resolve }; }

export function sdkApiFixture(options: { /** How long a held or reordered response waits for its release before answering anyway. Default 10 seconds. */ waitLimitMs?: number } = {}) {
  const state = createWireState();
  const calls: WireCall[] = [];
  const failures = new Map<string, number>();
  const lostResponses = new Set<string>();
  const { knowledgeBaseReceipts: _receipts, knowledgeBaseScopes: _scopes, creationSerial: _serial, ...knowledgeBaseFixture } = knowledgeBaseWire(state);
  let writesEnabled = true;
  let beforeRequest: ((call: WireCall) => Promise<void>) | null = null;
  const nth: { match: WireMatch; remaining: number; status: number }[] = [];
  const afterWrite: { write: WireMatch; read: WireMatch; status: number; times: number; armed: boolean }[] = [];
  const holds: { match: WireMatch; skip: number; limit: number | undefined; when: "before" | "after"; held: ReturnType<typeof gate<WireCall>>; released: ReturnType<typeof gate<void>>; used: boolean }[] = [];
  const reorders: { match: WireMatch; first: ReturnType<typeof gate<void>> | null; done: boolean }[] = [];
  /** Fixture misuse seen during the test: a hold never released, a reorder with no second request. Assert it is empty. */
  const problems: string[] = [];
  let waitLimit = options.waitLimitMs ?? 10_000;
  const bounded = (promise: Promise<unknown>, problem: string, limit = waitLimit) => { let timer!: ReturnType<typeof setTimeout>;return Promise.race([promise, new Promise<void>(done => { timer = setTimeout(() => { problems.push(problem);done(); }, limit); })]).finally(() => clearTimeout(timer)); };

  const known = (id: string) => state.roots.some(agent => agent.id === id) || id in state.configs;
  /** An agent addressed by its own ID under /agents/{id}/…, as Core does for guardrails, knowledge bases, skills and artifacts. */
  function direct(path: string): AgentTarget | null {
    const found = /^\/api\/v1\/agents\/([^/]+)(\/.*)$/.exec(path);
    if (!found) return null;
    const [, id, rest] = found, root = state.parents.get(id);
    return known(id) ? { id, root: root ?? id, sub: root !== undefined, base: `/api/v1/agents/${id}`, rest } : null;
  }
  function target(path: string): AgentTarget | null {
    const found = /^\/api\/v1\/agent\/([^/]+)(?:\/subagents\/([^/]+))?(\/.*)?$/.exec(path);
    if (!found) return null;
    const [, root, sub, rest = ""] = found;
    if (sub) {
      // Core 0.3.0a140's tenant-admin fallback addresses an unassigned specialist under an
      // existing agent. It never exposes a specialist that belongs to an unrelated parent.
      const unassigned = known(root) && root !== sub && state.subs.some(agent => agent.id === sub) && !((state.configs[sub] as { parent_ids?: string[] }).parent_ids ?? []).length;
      return state.parents.get(sub) === root || unassigned ? { id: sub, root, sub: true, base: `/api/v1/agent/${root}/subagents/${sub}`, rest } : null;
    }
    if (!known(root)) return null;
    // A specialist is addressed as a root only to list or create its own specialists.
    if (state.parents.has(root) && !rest.startsWith("/subagents")) return null;
    return { id: root, root, sub: false, base: `/api/v1/agent/${root}`, rest };
  }
  function applyPatch(request: WireRequest, agent: AgentTarget, mode: "record" | "config") {
    for (const domain of wireDomains) { const rejected = domain.patch?.({ request, target: agent, fields: request.body, mode });if (rejected) return rejected; }
    if (!writesEnabled) return undefined;
    const saved = state.configs[agent.id] as Record<string, unknown>;
    const row = state.subs.find(sub => sub.id === agent.id) as Record<string, unknown> | undefined;
    for (const [key, value] of Object.entries(request.body)) {
      if (mode === "record" && !(key in saved) && key !== "label") continue;
      // Core applies llm_config as a partial update: a key is replaced, and null removes it
      // (apply_llm_config_update; the SDK types it as AgentLlmConfigUpdate).
      if (key === "llm_config" && value && typeof value === "object") {
        const merged = { ...(saved.llm_config as Record<string, unknown>) };
        for (const [setting, next] of Object.entries(value)) { if (next === null) delete merged[setting];else merged[setting] = next; }
        saved.llm_config = merged;
      } else if (key !== "label") saved[key] = value;
      // The list row repeats some saved fields; keep it in step so a later list read is not stale.
      if (row && key === "label") { row.label = String(value);row.display_name = String(value); }
      else if (row && key in row) row[key] = structuredClone(value);
      if (row && key === "tool_ids" && Array.isArray(value)) { row.tool_count = value.length;saved.tool_count = value.length; }
    }
    return undefined;
  }

  const fetcher: typeof fetch = async (input, init) => {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input : input.url, "https://sdk.example.invalid");
    const path = url.pathname.slice(url.pathname.indexOf("/api/v1/"));
    const method = init?.method ?? "GET";
    // A JSON body, or a multipart/urlencoded form (knowledge-base uploads) read as the browser sent it.
    const body: Record<string, unknown> = {};
    if (init?.body) {
      const sent = new Request(url, { method, headers: new Headers(init.headers), body: init.body });
      if (sent.headers.get("content-type")?.includes("form")) {
        const form = await sent.formData();
        for (const key of new Set(form.keys())) { const values = form.getAll(key);body[key] = values.length === 1 ? values[0] : values; }
      } else Object.assign(body, await sent.json());
    }
    const call: WireCall = { path, search: url.search, method, body, headers: new Headers(init?.headers), signal: init?.signal };calls.push(call);
    if (beforeRequest) await beforeRequest(call);init?.signal?.throwIfAborted();

    const hold = holds.find(item => !item.used && matches(item.match, call) && item.skip-- <= 0);
    if (hold) hold.used = true;
    if (hold?.when === "before") { hold.held.resolve(call);await bounded(hold.released.promise, `hold on ${wireKey(call)} was never released`, hold.limit); }
    const reorder = reorders.find(item => !item.done && matches(item.match, call));
    const stale = reorder && !reorder.first ? reorder.first = gate() : null;

    const failure = (status: number) => Response.json({ detail: "Synthetic failure" }, { status });
    let response: Response | undefined;
    const status = failures.get(wireKey(call));
    if (status) response = failure(status);
    const counted = nth.filter(item => matches(item.match, call));
    for (const item of counted) if (--item.remaining === 0 && !response) response = failure(item.status);
    const unconfirmed = afterWrite.find(item => item.armed && item.times > 0 && matches(item.read, call));
    if (!response && unconfirmed) { unconfirmed.times--;response = failure(unconfirmed.status); }
    if (!response) {
      const request: WireRequest = {
        call, url, path, method, body, state, failures, writesEnabled, target: target(path), agent: direct(path),
        reply: (value, code = 200) => Response.json(structuredClone(value ?? null), { status: code }),
        fail: (code, detail = "Synthetic failure") => Response.json({ detail }, { status: code }),
        empty: () => new Response(null, { status: 204 }),
        applyPatch: (agent, mode) => applyPatch(request, agent, mode),
      };
      for (const domain of wireDomains) { response = await domain.handle?.(request);if (response) break; }
      response ??= Response.json({ detail: `Unimplemented synthetic endpoint: ${method} ${path}` }, { status: 404 });
      if (response.ok) for (const item of afterWrite) if (!item.armed && matches(item.write, call)) item.armed = true;
    }

    if (hold?.when === "after") { hold.held.resolve(call);await bounded(hold.released.promise, `hold on ${wireKey(call)} was never released`, hold.limit); }
    if (stale) await bounded(stale.promise, `reorder on ${wireKey(call)} saw no later matching request`);
    else if (reorder?.first) { reorder.done = true;const first = reorder.first;setTimeout(() => first.resolve(), 25); }
    return response;
  };

  return {
    fetcher, calls, failures, state, problems,
    /** Responses the browser route drops after the fixture has processed the request (`"METHOD /api/v1/path"`). */
    lostResponses,
    ...knowledgeBaseFixture,
    scopeProviders: state.scopeProviders, scopeOptions: state.scopeOptions, scopePaths: state.scopePaths,
    roots: state.roots, sub: state.sub, subs: state.subs, configs: state.configs, block: state.block, promptConfig: state.promptConfig, effective: state.effective, effectiveByProvider: state.effectiveByProvider, catalogs: state.catalogs,
    setBeforeRequest(value: typeof beforeRequest) { beforeRequest = value; },
    setWritesEnabled(value: boolean) { writesEnabled = value; },
    /** Change how long a held or reordered response waits before answering anyway. Raise it for a test that holds for long. */
    setWaitLimit(milliseconds: number) { waitLimit = milliseconds; },
    /**
     * Fail the Nth request that matches, counted from now (1 = the next one). Use it to stop a
     * multi-step save at a chosen step, for example `failNth(isWrite, 2)` rejects the second write.
     * Earlier matching requests are processed normally and stay committed.
     */
    failNth(match: WireMatch, n: number, status = 500) {
      if (!Number.isInteger(n) || n < 1) throw new Error("failNth counts from 1.");
      nth.push({ match, remaining: n, status });
    },
    /**
     * A write that is accepted while its confirming read fails: after the next successful request
     * matching `write`, the next `times` requests matching `read` answer `status`. The write stays applied.
     */
    failAfter(options: { write: WireMatch; read: WireMatch; status?: number; times?: number }) {
      afterWrite.push({ write: options.write, read: options.read, status: options.status ?? 503, times: options.times ?? 1, armed: false });
    },
    /**
     * Hold one matching response until `release()`. With `when: "after"` (default) the request is
     * processed on arrival, so the late answer carries the state as it was then; `"before"` delays
     * processing itself. `nth` picks which matching request to hold (1 = the next one). A hold that
     * is never released answers after the wait limit (10 seconds unless `timeoutMs`, `setWaitLimit`
     * or the fixture's `waitLimitMs` says otherwise) and is recorded in `problems`.
     */
    hold(match: WireMatch, options: { nth?: number; when?: "before" | "after"; timeoutMs?: number } = {}): WireHold {
      const held = gate<WireCall>(), released = gate();
      holds.push({ match, skip: (options.nth ?? 1) - 1, limit: options.timeoutMs, when: options.when ?? "after", held, released, used: false });
      return { held: held.promise, release: () => released.resolve() };
    },
    /**
     * Stale-response ordering without manual gates: the next matching request is processed first but
     * answers only after the following matching request has answered. If none follows, it answers
     * after 10 seconds and the misuse is recorded in `problems`.
     */
    reorder(match: WireMatch) { reorders.push({ match, first: null, done: false }); },
    /** Requests recorded since `index`, optionally filtered. */
    callsSince(index: number, match?: WireMatch) { return calls.slice(index).filter(call => !match || matches(match, call)); },
  };
}
export type SdkApiFixture = ReturnType<typeof sdkApiFixture>;
export { isWrite };
