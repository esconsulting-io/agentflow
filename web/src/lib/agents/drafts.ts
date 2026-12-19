// A key is `<domain>` or `<domain>.<slice>`. The part before the first dot is the save domain:
// every "config.*" slice saves with Config, "instructions" is the instruction text, and
// "builder" is the Prompt Builder composition.

/** Saved-agent drafts: each slice has a confirmed baseline and a local draft. */
export interface EditDrafts {}
/** New-agent drafts: local only. Nothing is written before Create. */
export interface CreationDrafts {}

export const domainOf = (slice: string) => slice.split(".")[0];
