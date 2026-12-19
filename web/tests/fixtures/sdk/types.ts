// Shared contracts for the synthetic Core wire fixture. Never connected-data evidence.
// Foundation-owned: scene sessions add behavior in their own domain module, not here.
import type { WireState } from "./state.ts";

export interface WireCall { search?: string; path: string; method: string; body: Record<string, unknown>; headers: Headers; signal: AbortSignal | null | undefined }
/** `"METHOD /api/v1/path"` (exact), a RegExp tested against that same string, or a predicate. */
export type WireMatch = string | RegExp | ((call: WireCall) => boolean);
export function wireKey(call: Pick<WireCall, "method" | "path">) { return `${call.method} ${call.path}`; }
export function matches(match: WireMatch, call: WireCall) {
  return typeof match === "string" ? wireKey(call) === match : match instanceof RegExp ? match.test(wireKey(call)) : match(call);
}
// Core reads a few things with POST; they change nothing and are not writes.
const readOnlyPost = /\/(effective-config(\/resolve)?|prompt-blocks\/preview|agents\/preview|prompts\/(preview|full-preview|prospective-full-preview|validate)|search)$/;
/** True for a request that can change saved state. */
export const isWrite = (call: Pick<WireCall, "method" | "path">) => !["GET", "HEAD", "OPTIONS"].includes(call.method) && !(call.method === "POST" && readOnlyPost.test(call.path));

/** An agent addressed by `/api/v1/agent/{root}[/subagents/{sub}]{rest}`. */
export interface AgentTarget { id: string; root: string; sub: boolean; base: string; rest: string }
export interface WireRequest {
  call: WireCall;
  url: URL;
  path: string;
  method: string;
  body: Record<string, unknown>;
  state: WireState;
  /** The fixture's `failures` map (`"METHOD /api/v1/path"` to status), for a handler that arms a later failure itself. */
  failures: Map<string, number>;
  /** False while `setWritesEnabled(false)`: answer as accepted, but leave state unchanged. */
  writesEnabled: boolean;
  /** Present when the path addresses a known root agent or specialist. */
  target: AgentTarget | null;
  /** Present when the path is /api/v1/agents/{id}/… for a known agent (guardrail, knowledge-base, skill and artifact assignment routes). */
  agent: AgentTarget | null;
  reply(value: unknown, status?: number): Response;
  /** A Core-style error body: `{ detail }`. */
  fail(status: number, detail?: string): Response;
  /** 204 No Content, as Core answers DELETE. */
  empty(): Response;
  /** Run every domain's `patch` hook, then apply the accepted fields to the target's saved config. */
  applyPatch(target: AgentTarget, mode: "record" | "config"): Response | undefined;
}
export interface WirePatch { request: WireRequest; target: AgentTarget; fields: Record<string, unknown>; mode: "record" | "config" }
export type WireReply = Response | undefined | Promise<Response | undefined>;
export interface WireDomain {
  name: string;
  /** Answer the request, or return undefined to let a later domain try. */
  handle?(request: WireRequest): WireReply;
  /** Inspect or reject this domain's fields in an agent PATCH before they are applied. */
  patch?(change: WirePatch): Response | undefined;
}
