
// Shared by creation (P06) and Prompt Builder (P10): both scenes add this same file, so keep its one
// export and its meaning identical in both.
//
// Source: the Core checkout of 2026-09-02 (it may not match deployed Core).
//   app/endpoints/shared.py            PROMPT_BLOCK_MAX_ITEMS = 25 (request model, 422)
//   framework/prompts/configuration.py validate_prompt_block_ids, project_prompt_composition
//   framework/prompts/catalog.py       project_prompt_block_ids: "locked" is `not capabilities.can_remove`
// The detail is Core's message, lists written as Python writes them (['a', 'b']). The status is the
// one the create request answers with (app/endpoints/subagents.py: InvalidPromptCompositionError, 422).
// Two answers are not Core's words: more than 25 IDs is a request-model validation error in Core (a
// 422 whose detail is a list), stated here in one line; and a handler whose endpoint answers these
// refusals with another status or detail shape (the previews answer 400) converts the result itself.

/** The fields of a catalog block these rules read. `blocks` is the catalog the selection is made from, in catalog order. */
export interface RuledBlock { id: string; slot_id: string; enabled?: boolean | null; capabilities: { can_remove: boolean } }

const maxItems = 25;
const listed = (ids: readonly string[]) => `[${ids.map(id => `'${id}'`).join(", ")}]`;

/** Why Core refuses this selection, or null when it accepts it. Checks run in Core's order; the first failure answers. */
export function promptSelectionError(blocks: readonly RuledBlock[], blockIds: unknown): { status: number; detail: string } | null {
  const refuse = (detail: string) => ({ status: 422, detail });
  if (!Array.isArray(blockIds)) return refuse("prompt_block_ids must be a list");
  if (blockIds.length > maxItems) return refuse(`prompt_block_ids cannot contain more than ${maxItems} entries`);
  const seen = new Set<string>();
  for (const [index, id] of blockIds.entries()) {
    if (typeof id !== "string") return refuse(`prompt_block_ids at index ${index} must be a string`);
    if (!id) return refuse(`prompt_block_ids at index ${index} cannot be blank`);
    if (id !== id.trim()) return refuse(`prompt_block_ids at index ${index} cannot contain leading or trailing whitespace`);
    if (seen.has(id)) return refuse(`duplicate prompt_block_ids value '${id}'`);
    seen.add(id);
  }
  const ids = blockIds as string[], byId = new Map(blocks.map(block => [block.id, block]));
  const unavailable = ids.filter(id => !byId.has(id));
  if (unavailable.length) return refuse(`prompt_block_ids reference unavailable blocks: ${listed(unavailable)}`);
  const locked = ids.filter(id => !byId.get(id)!.capabilities.can_remove);
  if (locked.length) return refuse(`prompt_block_ids cannot include managed blocks: ${listed(locked)}`);
  const disabled = ids.filter(id => byId.get(id)!.enabled === false);
  if (disabled.length) return refuse(`prompt_block_ids cannot include disabled blocks: ${listed(disabled)}`);
  // Slots rank in catalog order, counting configurable blocks only; a selection must not go back to an earlier slot.
  const rank = new Map<string, number>();
  for (const block of blocks) if (block.capabilities.can_remove && !rank.has(block.slot_id)) rank.set(block.slot_id, rank.size);
  const ranks = ids.map(id => rank.get(byId.get(id)!.slot_id)!);
  if (ranks.some((value, index) => index > 0 && value < ranks[index - 1])) return refuse("prompt_block_ids cannot reorder blocks across locked slots");
  return null;
}
