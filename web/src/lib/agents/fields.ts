// Saved agent configuration as the SDK returns it, and the one PATCH that changes it.
// Foundation-owned. Scenes use these through the scene registry (./scenes/registry.ts): each
// contributes its own fields to a single update and maps the confirmed config back to its slices.
import type { AgentUpdateFields, AgentUpdateFields as SubAgentUpdateFields } from "../responses/resources/agents.ts";
import { deepEqual } from "./draft.ts";
import { operations } from "./errors.ts";
import type { Config, SdkAgentsContext } from "./sdk-context.ts";
import { WriteUnconfirmedError, confirmRead } from "./write-outcome.ts";

export type AgentFields = AgentUpdateFields & SubAgentUpdateFields;
export type SdkAgentConfig = Config;
export interface FieldsRepository {
  /** SDK: `agents.get_config` for a root agent, `agents.subagents.retrieve_config` for a specialist. */
  readAgentConfig(id: string, signal: AbortSignal): Promise<SdkAgentConfig>;
  /** The config from this repository's most recent read of the agent, without a request. Null before one. */
  cachedAgentConfig(id: string): SdkAgentConfig | null;
  /**
   * SDK: one `agents.update` or `agents.subagents.update` with the given fields, then a read of
   * the saved config, compared with what was sent. Rejects with WriteRejectedError or the SDK's
   * 4xx error when nothing was saved, and with WriteUnconfirmedError when the request left but
   * the read failed. When the read succeeds but does not reflect a sent field (see `reflects`
   * for what counts), it also rejects with WriteUnconfirmedError, whose `observed` is the config
   * that was read: the caller adopts it as the saved state, so nothing is left to reconcile.
   */
  updateAgentFields(id: string, fields: AgentFields, equivalent?: FieldEquivalence): Promise<SdkAgentConfig>;
}
export const fieldsOperations = operations<FieldsRepository>()(["readAgentConfig", "cachedAgentConfig", "updateAgentFields"]);

/**
 * Decides whether a saved value reflects a sent one. Return true or false to decide, or undefined
 * to fall back to the default rules. `field` is the top-level key, or `key.inner` inside a nested object.
 */
export type FieldEquivalence = (field: string, sent: unknown, saved: unknown) => boolean | undefined;
/**
 * The default rules, chosen so that a save Core normalises is not mistaken for one it ignored:
 *   text      matches when the saved text is exactly what was sent, or what was sent with its
 *             surrounding whitespace removed (trimming is the only normalisation assumed);
 *   lists     of IDs or other primitives match as a set, in any order, with types respected
 *             (1 is not "1"); lists of objects match item by item;
 *   objects   match when every sent key is reflected, so keys the server adds do not matter;
 *             a sent empty object matches only an empty saved object;
 *   null      means "removed" and matches an absent or null value.
 * What these rules cannot see: a key removed by leaving it out of a sent object. Remove a key by
 * sending null for it, or give the contribution an `equivalent` that compares the whole object.
 */
export function reflects(sent: unknown, saved: unknown): boolean {
  if (sent === null) return saved === undefined || saved === null;
  if (typeof sent === "string") return saved === sent || saved === sent.trim();
  if (Array.isArray(sent)) {
    if (!Array.isArray(saved) || sent.length !== saved.length) return false;
    const primitive = (list: unknown[]) => list.every(item => item === null || typeof item !== "object");
    if (primitive(sent) && primitive(saved)) { const typed = (list: unknown[]) => list.map(item => `${typeof item}:${String(item)}`).sort(), left = typed(sent), right = typed(saved);return left.every((item, index) => item === right[index]); }
    return sent.every((item, index) => reflects(item, saved[index]));
  }
  if (typeof sent === "object") {
    if (saved === null || typeof saved !== "object" || Array.isArray(saved)) return false;
    if (!Object.keys(sent).length) return !Object.keys(saved).length;
    return Object.entries(sent).every(([key, value]) => value === undefined || reflects(value, (saved as Record<string, unknown>)[key]));
  }
  return deepEqual(sent, saved);
}
/** Fields of `sent` that the saved config does not reflect, under `equivalent` and then the default rules. */
export function unappliedFields(sent: Record<string, unknown>, saved: Record<string, unknown>, equivalent?: FieldEquivalence): string[] {
  const same = (field: string, value: unknown, current: unknown) => equivalent?.(field, value, current) ?? reflects(value, current);
  const missing: string[] = [];
  for (const [key, value] of Object.entries(sent)) {
    // Fields the config read does not report (a specialist's label, an icon type) cannot be checked here.
    if (value === undefined || !(key in saved)) continue;
    const current = saved[key];
    const decided = equivalent?.(key, value, current);
    if (decided !== undefined) { if (!decided) missing.push(key);continue; }
    if (value !== null && typeof value === "object" && !Array.isArray(value) && current !== null && typeof current === "object") {
      for (const [inner, next] of Object.entries(value)) if (next !== undefined && !same(`${key}.${inner}`, next, (current as Record<string, unknown>)[inner])) missing.push(`${key}.${inner}`);
    } else if (!reflects(value, current)) missing.push(key);
  }
  return missing;
}
export function sdkFields(context: SdkAgentsContext): FieldsRepository {
  return {
    async readAgentConfig(id, signal) {
      const value = context.handle(id), config = await context.getConfig(value, signal);
      signal.throwIfAborted();value.config = config;return config;
    },
    cachedAgentConfig(id) { return context.handles.get(id)?.config ?? null; },
    async updateAgentFields(id, fields, equivalent) {
      const value = context.handle(id, true), writer = context.writer();
      if (!Object.keys(fields).length) throw new Error("There are no changed fields to save.");
      await writer.send(() => context.update(writer, value, fields));
      const message = "Changes could not be confirmed. Reload this agent before retrying.";
      const config = await confirmRead(() => context.getConfig(value), message);
      value.config = config;
      const missing = unappliedFields(fields as Record<string, unknown>, config as unknown as Record<string, unknown>, equivalent);
      if (missing.length) throw new WriteUnconfirmedError(`The save was answered, but these fields are not shown as saved: ${missing.join(", ")}.`, { observed: config });
      return config;
    },
  };
}
