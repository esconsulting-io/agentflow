// Agent repository domain: suggested starting prompts. Owner: P05 (see docs/workflows/scenes/README.md).
//
// Core keeps one nullable list per agent and one list of defaults shared by every agent. The SDK
// config returns the effective list (`prompt_chips`), where it came from (`prompt_chips_source`)
// and the defaults (`default_prompt_chips`). An update sends `prompt_chips`: a list (an empty one
// is an explicit "no starting prompts") or null, which clears the agent's own list so the
// defaults apply again.
import type { PromptChip, PromptChipIcon, PromptChipSource } from "../responses/prompts.ts";
import type { AgentDetail as SubAgentConfig } from "../responses/agents.ts";
import { deepEqual } from "./draft.ts";
import { operations } from "./errors.ts";
import type { Config, SdkAgentsContext } from "./sdk-context.ts";
import { WriteRejectedError } from "./write-outcome.ts";

/** Saved chips, their source and the defaults, exactly as the SDK config returns them. */
export type StartingPrompts = Pick<SubAgentConfig, "prompt_chips" | "prompt_chips_source" | "default_prompt_chips">;
export interface ChipsRepository {
  /** SDK: chip fields from `get_config` / `retrieve_config`. Creation reads the defaults from the main agent with it. */
  readStartingPrompts(id: string, signal: AbortSignal): Promise<StartingPrompts>;
}
/** Every operation of ChipsRepository. Keep it complete: the compiler rejects a missing name. */
export const chipsOperations = operations<ChipsRepository>()(["readStartingPrompts"]);

// ---- Limits and icons (the installed SDK's parsePromptChip and PROMPT_CHIP_ICONS) ------------------
export const chipLimit = 8, chipLabelLimit = 120, chipPromptLimit = 4000;
/** Every icon the SDK accepts, in its order, with the name this app shows. */
export const chipIcons: readonly { value: PromptChipIcon; label: string }[] = [
  { value: "label", label: "Label" }, { value: "label-3", label: "Labels" }, { value: "flag", label: "Flag" }, { value: "star_outline", label: "Star" },
  { value: "person", label: "Person" }, { value: "group", label: "Group" }, { value: "contacts", label: "Contacts" }, { value: "event", label: "Event" },
  { value: "calendar", label: "Calendar" }, { value: "clipboard_document_check", label: "Checklist" }, { value: "clock", label: "Clock" }, { value: "email", label: "Email" },
  { value: "bolt", label: "Bolt" }, { value: "filter", label: "Filter" }, { value: "keyword-tag", label: "Keyword" }, { value: "database", label: "Database" },
  { value: "dashboard", label: "Dashboard" }, { value: "insights", label: "Insights" }, { value: "kpi", label: "KPI" }, { value: "book", label: "Book" }, { value: "chat", label: "Chat" },
];
export const chipIconLabel = (icon: string) => chipIcons.find(item => item.value === icon)?.label ?? "Custom";
const newChipIcon: PromptChipIcon = "chat";

// ---- Drafts ------------------------------------------------------------------------------------
/**
 * The starting prompts of one agent as a draft slice. It holds only what Core holds: `source`,
 * and full chip objects with their text already trimmed. Nothing client-only is in it (row
 * identity and text exactly as typed belong to the editor), so a read of the saved config that
 * shows what was sent is equal to the draft and settles it.
 *
 * `source` and `chips` stay distinct: "default" shows the defaults and saves as null;
 * "agent_override" saves `chips`, where an empty list is an explicit "none".
 */
export interface StartingPromptsDraft { source: PromptChipSource; chips: PromptChip[]; defaults: PromptChip[] }
declare module "./drafts.ts" {
  interface EditDrafts { "config.chips": StartingPromptsDraft }
  interface CreationDrafts { "config.chips": StartingPromptsDraft }
}
export const chipsSlice = "config.chips" as const;

const plain = (chips: readonly PromptChip[]): PromptChip[] => chips.map(chip => ({ icon: chip.icon, label: chip.label, prompt: chip.prompt }));
/** The draft slice for a saved config. */
export function startingPromptsDraft(saved: StartingPrompts): StartingPromptsDraft {
  return { source: saved.prompt_chips_source, chips: plain(saved.prompt_chips), defaults: plain(saved.default_prompt_chips) };
}
/**
 * A new agent starts on the defaults: nothing is sent for it, so Core applies them. `defaults` is
 * the default list when it is known (creation reads it from the main agent).
 */
export const newAgentStartingPrompts = (defaults: readonly PromptChip[] = []): StartingPromptsDraft => ({ source: "default", chips: plain(defaults), defaults: plain(defaults) });
/** The default source: the default objects again, and no list of the agent's own. */
export const withDefaults = (draft: StartingPromptsDraft): StartingPromptsDraft => ({ source: "default", chips: plain(draft.defaults), defaults: draft.defaults });
/**
 * A draft after its list was edited. The list becomes the agent's own, with one exception: an
 * agent that is on the defaults (`saved`) and whose list is the defaults again has not changed,
 * so it stays on the defaults instead of pinning a copy of them.
 */
export function withChips(draft: StartingPromptsDraft, chips: PromptChip[], saved: Pick<StartingPromptsDraft, "source">): StartingPromptsDraft {
  const unchanged = saved.source === "default" && deepEqual(chips, draft.defaults);
  return { source: unchanged ? "default" : "agent_override", chips, defaults: draft.defaults };
}
export const blankChip = (): PromptChip => ({ icon: newChipIcon, label: "", prompt: "" });
/** `list` with the item at `index` moved by one place, or `list` itself when it cannot move. */
export function moved<T>(list: readonly T[], index: number, by: -1 | 1): T[] {
  const to = index + by;
  if (index < 0 || index >= list.length || to < 0 || to >= list.length) return list as T[];
  const next = [...list];
  next.splice(to, 0, ...next.splice(index, 1));
  return next;
}

// ---- Validation and what is sent ------------------------------------------------------------------
export const remaining = (text: string, limit: number) => Math.max(0, limit - text.trim().length);
export interface ChipProblems { label: "blank" | "long" | null; prompt: "blank" | "long" | null }
const problem = (text: string, limit: number) => { const length = text.trim().length;return length === 0 ? "blank" as const : length > limit ? "long" as const : null; };
/** Problems with one chip, judged on the trimmed text that would be sent. */
export const chipProblems = (chip: Pick<PromptChip, "label" | "prompt">): ChipProblems => ({ label: problem(chip.label, chipLabelLimit), prompt: problem(chip.prompt, chipPromptLimit) });
export interface ChipIssue { index: number; field: "label" | "prompt"; message: string }
const issueText = { label: { blank: "needs a label", long: "has a label over 120 characters" }, prompt: { blank: "needs a prompt", long: "has a prompt over 4,000 characters" } } as const;
/** Every field that stops the draft being sent, in page order. The default source sends no chips, so it has none. */
export function startingPromptsIssues(draft: StartingPromptsDraft): ChipIssue[] {
  if (draft.source === "default") return [];
  return draft.chips.flatMap((chip, index) => { const found = chipProblems(chip);return (["label", "prompt"] as const).flatMap(field => found[field] ? [{ index, field, message: `Prompt ${index + 1} ${issueText[field][found[field]!]}.` }] : []); });
}
export const startingPromptsValid = (draft: StartingPromptsDraft) => draft.chips.length <= chipLimit && startingPromptsIssues(draft).length === 0;
/** What to tell the user when the draft cannot be sent: the first field to fix, by name, and how many more. Null when it can. */
export function invalidChipsMessage(draft: StartingPromptsDraft): string | null {
  const issues = startingPromptsIssues(draft), more = issues.length - 1;
  if (!issues.length) return draft.chips.length > chipLimit && draft.source !== "default" ? `An agent can have up to ${chipLimit} starting prompts.` : null;
  return more > 0 ? `${issues[0].message} ${more} more ${more > 1 ? "fields need" : "field needs"} fixing.` : issues[0].message;
}
/** How the editor marks each field of each prompt, for the save alert's "Go to" action. */
export const chipFieldAttribute = "data-p05-field";
export const chipFieldName = (index: number, field: ChipIssue["field"]) => `${field}:${index}`;
/**
 * Why a Save that includes these starting prompts must be refused before anything is sent, with
 * the first field to fix as the save alert's target. Undefined when they can be sent.
 */
export function startingPromptsRefusal(draft: StartingPromptsDraft): { reason: string; section: "config"; target?: { label: string; section: "config"; selector: string } } | undefined {
  const reason = invalidChipsMessage(draft), first = startingPromptsIssues(draft)[0];
  if (!reason) return undefined;
  return { reason, section: "config", ...(first ? { target: { label: `Prompt ${first.index + 1}`, section: "config" as const, selector: `[${chipFieldAttribute}="${chipFieldName(first.index, first.field)}"]` } } : {}) };
}
/** Full chip objects in order, text trimmed. */
export const wireChips = (chips: readonly PromptChip[]): PromptChip[] => chips.map(chip => ({ icon: chip.icon, label: chip.label.trim(), prompt: chip.prompt.trim() }));
/** The `prompt_chips` value for a draft: null for the default source, the agent's own list otherwise. Throws when the list cannot be sent. */
export function promptChipsValue(draft: StartingPromptsDraft): PromptChip[] | null {
  if (draft.source === "default") return null;
  const invalid = invalidChipsMessage(draft);
  if (invalid) throw new WriteRejectedError(invalid);
  return wireChips(draft.chips);
}
/** Whether a saved `prompt_chips` list is, item for item, the list that was sent. */
export const chipsReflected = (sent: readonly PromptChip[], saved: unknown): boolean => Array.isArray(saved) && deepEqual(plain(saved as PromptChip[]), plain(sent));
/**
 * Whether a saved config shows a sent `prompt_chips`. The list alone cannot say: a list equal to
 * the defaults reads the same whether Core holds it as the agent's own or not at all. So the
 * source must agree too: a sent list is the agent's own, and a sent null leaves the agent on the
 * defaults, showing them.
 */
export function startingPromptsApplied(sent: readonly PromptChip[] | null, saved: StartingPrompts): boolean {
  if (sent === null) return saved.prompt_chips_source === "default" && chipsReflected(saved.default_prompt_chips, saved.prompt_chips);
  return saved.prompt_chips_source === "agent_override" && chipsReflected(sent, saved.prompt_chips);
}

const pick = (config: Config): StartingPrompts => ({ prompt_chips: config.prompt_chips, prompt_chips_source: config.prompt_chips_source, default_prompt_chips: config.default_prompt_chips });
export function sdkChips(context: SdkAgentsContext): ChipsRepository {
  return {
    async readStartingPrompts(id, signal) {
      const value = context.handle(id), config = await context.retrieveAgent(value, signal);
      signal.throwIfAborted();
      return pick(config);
    },
  };
}
