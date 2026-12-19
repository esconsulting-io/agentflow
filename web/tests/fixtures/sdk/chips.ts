// Synthetic Core wire handlers: suggested starting prompts (prompt_chips, prompt_chips_source). Owner: P05 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// Core keeps one nullable override per agent and one list of defaults for every agent
// (DEFAULT_PROMPT_CHIPS; `prompt_chip_source(agent.prompt_chips)` in app/endpoints/subagents.py and
// management.py of the local Core checkout of 2026-09-02):
//   prompt_chips: [...] or []  the agent's own list; the source reads "agent_override", and an empty
//                              list stays empty (the defaults do not come back);
//   prompt_chips: null         clears the override; the source reads "default" and the saved config
//                              shows the default list.
// The saved config answers the effective list, its source and the defaults. This module models that
// with accessors on the saved config and the specialist's list row, so the config module's PATCH
// (which assigns each sent field) and its GET need no chip-specific code.
import type { WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";

export interface WireChip { icon: string; label: string; prompt: string }
/** PROMPT_CHIP_ICONS of the installed SDK. */
export const wireChipIcons = ["label", "label-3", "flag", "star_outline", "person", "group", "contacts", "event", "calendar", "clipboard_document_check", "clock", "email", "bolt", "filter", "keyword-tag", "database", "dashboard", "insights", "kpi", "book", "chat"] as const;

const overrides = new WeakMap<object, { value: WireChip[] | null }>();
/** Give one agent's saved config (and its list row) Core's override-or-default behaviour. Safe to call again. */
function model(state: WireState, id: string) {
  const saved = state.configs[id] as unknown as Record<string, unknown> | undefined;
  if (!saved) return null;
  let held = overrides.get(saved);
  if (held) return held;
  held = { value: saved.prompt_chips_source === "agent_override" ? structuredClone(saved.prompt_chips as WireChip[]) : null };
  overrides.set(saved, held);
  const own = held;
  const effective = () => structuredClone(own.value ?? (saved.default_prompt_chips as WireChip[]));
  const source = () => own.value === null ? "default" : "agent_override";
  const install = (target: Record<string, unknown>, writable: boolean) => {
    Object.defineProperty(target, "prompt_chips", { enumerable: true, configurable: true, get: effective, set(next: WireChip[] | null) { if (writable) own.value = next === null ? null : structuredClone(next); } });
    Object.defineProperty(target, "prompt_chips_source", { enumerable: true, configurable: true, get: source, set() {} });
  };
  install(saved, true);
  // The list row repeats the effective list and its source; the config holds the override.
  const row = state.subs.find(sub => sub.id === id) as unknown as Record<string, unknown> | undefined;
  if (row) install(row, false);
  return held;
}
/**
 * Seed an agent's starting prompts from a spec's `prepare`:
 * `seedChips(api.state, specialistId, { override: [...], defaults: [...] })`.
 * `override: null` (or leaving it out) means the agent uses the defaults; `[]` is an explicit empty list.
 */
export function seedChips(state: WireState, id: string, chips: { override?: WireChip[] | null; defaults?: WireChip[] }) {
  const saved = state.configs[id] as unknown as Record<string, unknown>;
  if (chips.defaults) saved.default_prompt_chips = structuredClone(chips.defaults);
  const held = model(state, id)!;
  if (chips.override !== undefined) held.value = chips.override === null ? null : structuredClone(chips.override);
}
/** What Core holds for an agent: its own list, or null while it uses the defaults. */
export function savedOverride(state: WireState, id: string): WireChip[] | null {
  const held = model(state, id);
  return held?.value ? structuredClone(held.value) : null;
}

function invalid(value: unknown): string | null {
  if (value === null) return null;
  if (!Array.isArray(value)) return "prompt_chips must be a list or null";
  if (value.length > 8) return "prompt_chips cannot contain more than 8 entries";
  for (const chip of value as Record<string, unknown>[]) {
    if (!chip || typeof chip !== "object" || Object.keys(chip).some(key => !["icon", "label", "prompt"].includes(key))) return "prompt chip has unsupported fields";
    if (!(wireChipIcons as readonly string[]).includes(String(chip.icon)) && !/^crew-(lead|think|know|act|protect|measure|under-the-hood)$/.test(String(chip.icon)) && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(String(chip.icon))) return "prompt chip icon is not supported";
    const { label, prompt } = chip;
    if (typeof label !== "string" || !label.trim() || label !== label.trim() || label.length > 120) return "prompt chip label must be 1 to 120 characters without surrounding whitespace";
    if (typeof prompt !== "string" || !prompt.trim() || prompt !== prompt.trim() || prompt.length > 4000) return "prompt chip prompt must be 1 to 4000 characters without surrounding whitespace";
  }
  return null;
}

export const chipsDomain: WireDomain = {
  name: "chips",
  patch({ request, target, fields }) {
    if (!("prompt_chips" in fields)) return undefined;
    const problem = invalid(fields.prompt_chips);
    if (problem) return request.fail(422, problem);
    // Before the config module assigns the field: from here on the saved config resolves override and defaults.
    model(request.state, target.id);
    return undefined;
  },
};
