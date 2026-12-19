// Where a prompt block may sit among the selected blocks. Shared by creation (P06) and Prompt Builder (P10):
// both scenes add this same file, so keep its exports and their meaning identical in both.
//
// Core (framework/prompts/catalog.py `assign_prompt_block_slots`, configuration.py
// `project_prompt_composition`, checkout of 2026-09-02): each part of the prompt (lane) is cut into
// slots at every block that cannot be reordered. A selection names configurable blocks only, slot by
// slot in the catalog's order of slots; inside one slot the blocks may be in any order. Core refuses


/** The two fields of the SDK's PromptBlockCatalogItem these rules read. `blocks` is always the catalog, in catalog order. */
export interface SlottedBlock { id: string; slot_id: string }

/** Each slot's place among the slots: the catalog position of its first block. */
function slotRanks(blocks: readonly SlottedBlock[]) {
  const ranks = new Map<string, number>();
  blocks.forEach((block, index) => { if (!ranks.has(block.slot_id)) ranks.set(block.slot_id, index); });
  return ranks;
}
const slots = (blocks: readonly SlottedBlock[]) => new Map(blocks.map(block => [block.id, block.slot_id]));

/**
 * The selection with `id` included: after the last selected block of its slot, or, when none of its
 * slot is selected, where that slot comes among the selected ones. An ID that is already selected
 * changes nothing; one the catalog does not list goes last.
 */
export function insertBySlot(blocks: readonly SlottedBlock[], selectedIds: readonly string[], id: string): string[] {
  const next = [...selectedIds];
  if (next.includes(id)) return next;
  const slotOf = slots(blocks), slot = slotOf.get(id);
  if (slot === undefined) return [...next, id];
  const last = next.reduce((found, item, index) => slotOf.get(item) === slot ? index : found, -1);
  if (last >= 0) { next.splice(last + 1, 0, id);return next; }
  const ranks = slotRanks(blocks), rank = ranks.get(slot)!;
  // A selected ID the catalog does not list has no slot: it stays behind every block that has one.
  const before = next.findIndex(item => (ranks.get(slotOf.get(item) ?? "") ?? Infinity) > rank);
  next.splice(before < 0 ? next.length : before, 0, id);
  return next;
}

/**
 * Whether the selected block at position `from` may move to position `to`: only among blocks of its
 * own slot, so every block it passes, and the one it lands on, shares that slot.
 */
export function moveAllowed(blocks: readonly SlottedBlock[], selectedIds: readonly string[], from: number, to: number): boolean {
  const inRange = (index: number) => Number.isInteger(index) && index >= 0 && index < selectedIds.length;
  if (!inRange(from) || !inRange(to)) return false;
  const slotOf = slots(blocks), slot = slotOf.get(selectedIds[from]);
  if (slot === undefined) return false;
  for (let index = Math.min(from, to); index <= Math.max(from, to); index++) if (slotOf.get(selectedIds[index]) !== slot) return false;
  return true;
}
