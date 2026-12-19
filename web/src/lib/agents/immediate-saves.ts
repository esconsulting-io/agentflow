// What Cancel says when something was saved immediately during the Edit it ends. Foundation-owned.
//
// Most of a saved agent's page is draft-then-Save, but some controls save at once (parent agents,
// resource assignments). Cancel cannot undo those, so its message must not read as if it had. A
// scene reports such a save with `scene.noteImmediateSave(label)`; the host keeps the labels for the
// current Edit and, on Cancel, says they were already saved. With no label the message is unchanged.

/** "Parent agents", "Parent agents and Skill assignments", "A, B and C". */
export function listLabels(labels: readonly string[]): string {
  if (labels.length <= 1) return labels[0] ?? "";
  return `${labels.slice(0, -1).join(", ")} and ${labels.at(-1)}`;
}
export const plainDiscard = "Changes discarded.";
/**
 * The Cancel message with what was already saved.
 *   no labels                      `base`, byte for byte (null stays null)
 *   labels, nothing discarded      "<labels> were already saved."
 *   labels, drafts discarded       "Draft changes discarded. <labels> were already saved."
 *   labels, another base message   that message, then "<labels> were already saved."
 * `labels` is each distinct label once, in the order first reported.
 */
export function cancelMessage(base: string | null, labels: readonly string[]): string | null {
  const distinct = [...new Set(labels.map(label => label.trim()).filter(Boolean))];
  if (!distinct.length) return base;
  const saved = `${listLabels(distinct)} were already saved.`;
  if (base === null) return saved;
  return `${base === plainDiscard ? "Draft changes discarded." : base} ${saved}`;
}
