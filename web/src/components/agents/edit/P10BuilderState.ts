// P10 · Prompt Builder: the state every mount of the scene shares, and what the builder can do.
// Owner: the P10 scene session. P11 (prompt block) builds on it.
//
//   const builder = usePromptBuilder();          // inside a component mounted in AgentsWorkspace
//   builder.draft.value                          // the composition draft: { blockIds, mutations }
//   builder.blocks.value                         // every block, with staged changes laid over the catalog
//   builder.change(next)                         // replace the draft; false when nothing changed or a save is running
//
// The draft itself lives in the edit session ("builder.composition"), so the page's Save changes,
// Cancel and leave dialog treat it like any other unsaved change, and hiding the builder (Back, Full
// Preview, another section) loses nothing. What is here is view state: per workspace scope, reset
// when another agent opens or Edit ends.
//
// Seam for P11: stage a block mutation with `change({ ...draft, mutations })`. The details
// Panel (P10BlockPanel.vue) leaves `#p10-block-editor` empty for a selected block whose text can be
// edited; `openedBlock(scene)` says which block the Panel is showing.
import { computed, markRaw, reactive } from "vue";
import type { EditSession } from "../../../lib/agents/edit-session";
import { instructionsBlockId } from "../../../lib/agents/instructions";
import { instructionsViewState } from "./P09InstructionsState";
import { PromptBuilderLoadError, blockMatches, builderBlocks, compilePreview, composeLanes, compositionDraft, compositionLimit, compositionSlice, compositionTextProblem, createdNotIncluded, createdNotIncludedNote, createdNotIncludedWarning, deselectOptional, duplicateBlock, includeBlock, libraryBlocks, maxPromptBlocks, missingBlocks, promptBuilderMessages, rememberOrder, removeBlock, reorderRun, sameComposition, savedComposition } from "../../../lib/agents/prompt-builder";
import type { BuilderBlock, PromptComposition, PromptCompositionSnapshot } from "../../../lib/agents/prompt-builder";
import type { PromptConfigurationDraft } from "@es-agentflow/sdk";
import { useAgentScene, useSessionSnapshot } from "../scene-context";
import type { AgentSceneContext } from "../scene-context";

export const promptBlockOwner = "P10";
export const builderHeadingId = "p10-prompt-builder";
export const builderLauncherId = "p10-open-builder";
export interface BuilderFailure { part: "settings" | "library" | "unavailable"; reason: string }
export interface ServerPreview { text: string; /** The draft it was made from, so a later change can be told from it. */ key: string }
const freshState = (agentId = "") => ({
  /** The agent this state is about; "" when none is open. */
  agentId,
  open: false,
  /** The prompt read behind the builder: read once per Edit, on first opening. */
  status: "idle" as "idle" | "loading" | "ready" | "error",
  failure: null as BuilderFailure | null,
  /** A retry of a failed read is running: the error and its button stay while it does. */
  retrying: false,
  /** The saved prompt as last read: revisions, selection, block catalog, and whether it is in conflict. */
  snapshot: null as PromptCompositionSnapshot | null,
  request: null as { controller: AbortController } | null,
  view: "build" as "build" | "preview",
  query: "",
  /** The last preview AgentFlow returned. It stays until the next one, labelled when the draft has changed since. */
  preview: null as ServerPreview | null,
  previewStatus: "idle" as "idle" | "loading" | "error",
  previewReason: "",
  previewRequest: null as { controller: AbortController } | null,
  /** The block the remove confirmation is asking about. */
  removal: null as { id: string; label: string } | null,
  /** Reload prompt blocks: idle, reading, or the last read failed. */
  reload: "idle" as "idle" | "loading" | "error",
  /** The reload that may still answer. A reset (Edit ended, another agent) aborts it, so its late answer cannot bring back an older saved prompt. */
  reloadRequest: null as { controller: AbortController } | null,
  /** Counts Saves refused for the conflict, so its message is announced again each time. */
  refusals: 0,
  /** Why the last change to the selection was not taken (the prompt is full). Cleared by the next change that is. */
  notice: "",
  /** Where it was pressed, so the reason shows there: the block, and whether in the library or in its details. */
  noticeAt: null as { blockId: string; place: "library" | "details" } | null,
  /**
   * The order of every block selected during this Edit, the ones left out included (`rememberOrder`).
   * Including one again puts it back in its place. Dropped with the rest of this state when Edit
   * ends or the saved prompt is reloaded.
   */
  order: [] as string[],
  /**
   * The blocks a Save of this Edit created without including them, until the page's confirmation has
   * said so. While Edit stays open after such a Save (a later section failed), the library says it.
   */
  created: [] as string[],
});
export type PromptBuilderUi = ReturnType<typeof freshState>;
export function promptBuilderState(scene: Pick<AgentSceneContext, "state">) { return scene.state("p10.builder", () => reactive(freshState())); }
/** The block whose details the scene companion is showing, or null when it shows something else. */
export function openedBlock(scene: Pick<AgentSceneContext, "companion">): string | null {
  const current = scene.companion.current.value, subject = current?.subject as { blockId?: unknown } | null | undefined;
  return current?.owner === promptBlockOwner && typeof subject?.blockId === "string" ? subject.blockId : null;
}
function reasonFor(error: unknown) {
  const code = error instanceof PromptBuilderLoadError ? error.status : (error as { status_code?: unknown } | null)?.status_code;
  return code === 403 ? "You don’t have access to this agent’s prompt." : code === 404 ? "This agent’s prompt wasn’t found." : "AgentFlow didn’t respond.";
}
/** Why a preview request failed. A refusal (4xx) is AgentFlow answering, not AgentFlow failing to. */
function previewReasonFor(error: unknown) {
  const code = (error as { status_code?: unknown } | null)?.status_code;
  if (code === 403 || code === 404) return reasonFor(error);
  return typeof code === "number" && code >= 400 && code < 500 ? "AgentFlow didn’t accept this draft for preview." : reasonFor(error);
}
/** How long a preview may take before it is given up, so the page's Save is never held for good. */
const previewTimeoutMs = 20_000;

export function usePromptBuilder() {
  const scene = useAgentScene(), workspace = scene.workspace;
  const ui = promptBuilderState(scene);
  const edit = useSessionSnapshot(scene.edit);
  const session = () => scene.edit.value as EditSession;
  const live = computed(() => scene.repository.value.mode === "live");
  const slice = computed(() => edit.value.slices[compositionSlice]);
  const ready = computed(() => ui.value.status === "ready" && ui.value.snapshot !== null && slice.value?.status === "ready");
  const draft = computed<PromptComposition | null>(() => ready.value ? slice.value!.draft ?? null : null);
  const dirty = computed(() => slice.value?.dirty === true || edit.value.unreconciledDomains.includes("builder"));
  /** A save or a preview is running: the builder's controls wait. */
  const reloading = computed(() => ui.value.reload === "loading");
  const busy = computed(() => workspace.busy.value || edit.value.busy || reloading.value);
  const saving = computed(() => edit.value.busy && slice.value?.dirty === true);
  const blocks = computed<BuilderBlock[]>(() => ui.value.snapshot && draft.value ? builderBlocks(ui.value.snapshot, draft.value) : []);
  const byId = computed(() => new Map(blocks.value.map(block => [block.id, block])));
  const selected = computed(() => new Set(draft.value?.blockIds ?? []));
  const library = computed(() => libraryBlocks(blocks.value));
  const matches = computed(() => library.value.filter(block => blockMatches(block, ui.value.query)));
  const optionalSelected = computed(() => library.value.filter(block => selected.value.has(block.id)));
  /** Selected blocks the library no longer has: listed apart, with Remove. */
  const missing = computed(() => draft.value ? missingBlocks(blocks.value, draft.value) : []);
  const lanes = computed(() => ui.value.snapshot && draft.value ? composeLanes(blocks.value, draft.value, ui.value.snapshot.effectiveBlockIds) : []);
  const editing = computed(() => workspace.editing.value && workspace.canEdit.value);

  /** Replace the draft. False when it is the same composition, or nothing may change right now. A no-op never makes the session dirty. */
  function change(next: PromptComposition): boolean {
    const current = draft.value;
    if (!current || !edit.value.editing || busy.value || sameComposition(current, next)) return false;
    session().change(compositionSlice, next);
    ui.value.notice = "";ui.value.noticeAt = null;
    // Where each block was before this change, and where it is now.
    ui.value.order = rememberOrder(rememberOrder(ui.value.order, current.blockIds), next.blockIds);
    return true;
  }

  // ---- The prompt read behind the builder -------------------------------------------------------
  async function load() {
    const state = ui.value, agentId = state.agentId;
    if (!agentId || state.status === "loading" || state.retrying) return;
    state.request?.controller.abort();
    const request = state.request = markRaw({ controller: new AbortController() });
    if (state.status === "error") state.retrying = true;else state.status = "loading";
    const target = session(), ticket = target.beginRead();
    // Only the latest read for this agent may answer: one for an earlier agent, scope or Edit is dropped.
    const current = () => ui.value === state && state.request === request && state.agentId === agentId && scene.edit.value === target;
    try {
      // A read for an agent, scope or Edit that has gone was aborted above it, so it rejects and never arrives here.
      const snapshot = await scene.repository.value.loadPromptComposition(agentId, request.controller.signal);
      if (!current()) return;
      // The ticket was taken before the read: a newer saved composition is never replaced by this one.
      target.hydrate(compositionSlice, savedComposition(snapshot), ticket);
      state.snapshot = markRaw(scene.repository.value.promptCompositionSnapshot(agentId) ?? snapshot);state.status = "ready";state.failure = null;
    } catch (error) {
      if (!current()) return;
      state.status = "error";
      state.failure = { part: error instanceof PromptBuilderLoadError ? error.part : "settings", reason: reasonFor(error) };
    } finally {
      if (current()) { state.request = null;state.retrying = false; }
    }
  }
  function open() { ui.value.open = true;if (ui.value.status === "idle") void load(); }
  /**
   * Give a pending preview up: its answer is dropped and the page is free at once. For a way out the
   * user has taken (a link, Back to Block Preview), never for Save or Cancel, which wait.
   */
  function giveUpPreview() {
    const state = ui.value, pending = state.previewRequest;
    if (!pending) return;
    state.previewRequest = null;state.previewStatus = "idle";
    pending.controller.abort();
    workspace.busy.value = false;
  }
  function cancelReload() {
    const state = ui.value;
    if (!state.reloadRequest) return;
    state.reloadRequest.controller.abort();
    state.reloadRequest = null;
    state.reload = "idle";
  }

  /** Back to Block Preview: hide the builder. Nothing is saved or discarded. A preview still pending is given up: hidden, nothing would say why the page waits. */
  function back() {
    giveUpPreview();
    cancelReload();
    ui.value.open = false;
    if (openedBlock(scene) !== null) scene.companion.close({ returnFocus: false });
  }
  /** Another agent, or Edit ended: nothing loaded carries over, and the next opening reads again. */
  function reset(agentId: string) {
    const state = ui.value, previous = state.agentId;
    state.request?.controller.abort();state.previewRequest?.controller.abort();state.reloadRequest?.controller.abort();
    if (previous) {
      // Edit ended with nothing unsaved: what a check or a reload read meanwhile is what Block Preview shows.
      if (state.status === "ready") { scene.repository.value.adoptPromptComposition(previous);followSavedPrompt(previous); }
      scene.repository.value.forgetPromptComposition(previous);
    }
    if (openedBlock(scene) !== null) scene.companion.close({ returnFocus: false });
    Object.assign(state, freshState(agentId));
  }
  /**
   * Block Preview's list of saved blocks (P09's snapshot) follows the prompt the builder has just
   * read or saved: a confirmed save, a reload, or Edit ending. Only while that read shows the
   * instructions block exactly as P09 knows it (exists, included, revision), which is the case in which
   * P09's own check would move its baseline to that read too. Otherwise P09's check decides, so a
   * change to the instructions by someone else is never adopted quietly, with or without unsaved text.
   */
  function followSavedPrompt(agentId: string) {
    const shown = instructionsViewState(scene).value;
    if (shown.agentId !== agentId) return;
    const mine = scene.repository.value.promptCompositionSnapshot(agentId), theirs = shown.snapshot;
    if (!mine || !theirs || theirs.conflict) return;
    const block = mine.blocks.find(item => item.id === instructionsBlockId) ?? null, included = mine.blockIds.includes(instructionsBlockId);
    if ((block !== null) !== theirs.exists || included !== theirs.included || (block?.revision ?? null) !== theirs.blockRevision) return;
    shown.snapshot = scene.repository.value.adoptInstructions(agentId);
  }
  /** The repository's view of the saved prompt, after a save attempt or a read made elsewhere. */
  function sync() {
    const state = ui.value;
    if (!state.agentId || state.status !== "ready") return;
    const snapshot = scene.repository.value.promptCompositionSnapshot(state.agentId);
    if (snapshot) state.snapshot = markRaw(snapshot);
  }
  /** Reload prompt blocks: the saved prompt replaces the draft, and the conflict ends, only once the read has succeeded. */
  async function reload() {
    const state = ui.value, agentId = state.agentId;
    if (state.reload === "loading" || busy.value || !agentId) return false;
    state.reload = "loading";
    const request = state.reloadRequest = markRaw({ controller: new AbortController() });
    const target = session(), ticket = target.beginRead();
    // A reset (Edit ended, another agent) aborts this read, so it rejects and never becomes the baseline.
    const current = () => !request.controller.signal.aborted && ui.value === state && state.reloadRequest === request && state.agentId === agentId && scene.edit.value === target;
    try {
      const snapshot = await scene.repository.value.loadPromptComposition(agentId, request.controller.signal);
      // Edit ended or another agent opened while this was read: it is not this draft's reload any more.
      if (!current()) return false;
      const saved = savedComposition(snapshot);
      if (edit.value.editing && !edit.value.busy && target.draft(compositionSlice) !== undefined) target.change(compositionSlice, saved);
      if (!target.hydrate(compositionSlice, saved, ticket)) target.hydrate(compositionSlice, saved, target.beginRead());
      state.reloadRequest = null;
      state.snapshot = markRaw(snapshot);state.reload = "idle";state.preview = null;state.previewStatus = "idle";state.order = [];
      followSavedPrompt(agentId);
      return true;
    } catch {
      if (current()) { state.reload = "error";state.reloadRequest = null; }
      return false;
    }
  }

  // ---- Composition ------------------------------------------------------------------------------
  /** Include a block at its slot's place. A full prompt takes no more, and says so. */
  function include(id: string, place: "library" | "details" = "library") {
    if (!draft.value || draft.value.blockIds.includes(id)) return false;
    if (draft.value.blockIds.length >= maxPromptBlocks) { ui.value.notice = promptBuilderMessages.full;ui.value.noticeAt = { blockId: id, place };return false; }
    // A block left out earlier in this Edit goes back where it was; any other goes last in its slot.
    return change(includeBlock(draft.value, id, blocks.value, ui.value.order));
  }
  const remove = (id: string) => draft.value ? change(removeBlock(draft.value, id)) : false;
  const deselectAll = () => draft.value ? change(deselectOptional(draft.value, blocks.value)) : false;
  /**
   * What the library says about blocks that exist, or will, without being in the prompt: before a Save,
   * that Save changes creates the new ones that are left out, and that a saved block cannot be deleted;
   * after a Save that did so while Edit stays open, which ones it created.
   */
  const createdStatus = computed(() => [createdNotIncludedNote(ui.value.created), draft.value ? createdNotIncludedWarning(createdNotIncluded(draft.value)) : ""].filter(Boolean).join(" "));
  function duplicate(id: string): string | null {
    const block = byId.value.get(id);
    if (!block || !draft.value || !ui.value.snapshot) return null;
    if (draft.value.blockIds.length >= maxPromptBlocks) { ui.value.notice = promptBuilderMessages.full;ui.value.noticeAt = { blockId: id, place: "details" };return null; }
    const result = duplicateBlock(draft.value, block, blocks.value, ui.value.snapshot.blocks);
    return result.id !== null && change(result.draft) ? result.id : null;
  }
  /** A new order for one run of the prompt order. False when it was not taken (a save is running, or the blocks are no longer that run). */
  const reorder = (run: readonly string[], order: readonly string[]) => draft.value ? change(reorderRun(draft.value, run, order, blocks.value)) : false;
  /** Ask before removing a block from the prompt order (the library's checkbox removes at once). */
  function askRemove(id: string) { const block = byId.value.get(id);if (block?.canRemove && selected.value.has(id) && !busy.value) ui.value.removal = { id, label: block.label }; }
  function openBlock(id: string, opener: HTMLElement | null) {
    const block = byId.value.get(id);
    if (block) scene.companion.open({ owner: promptBlockOwner, label: `${block.label} details`, dismissLabel: "Close block details", subject: { blockId: id }, returnFocus: opener });
  }

  // ---- Preview ----------------------------------------------------------------------------------
  /** The instruction text as the page shows it: the unsaved draft while editing. */
  const instructionText = computed(() => workspace.draftInstructions.value);
  /** The text the page can assemble itself, in prompt order. */
  const localPreview = computed(() => compilePreview(lanes.value, instructionText.value));
  /**
   * What AgentFlow's preview is asked for: the draft's selection and its staged block changes. The
   * repository sends a draft with staged changes to the preview that applies them (P11:
   * `prompts.full_preview({ prompt_config })`), and a draft with none to `prompts.preview`.
   */
  const previewRequest = computed<PromptConfigurationDraft | null>(() => draft.value ? compositionDraft(draft.value) : null);
  const previewKey = computed(() => previewRequest.value ? JSON.stringify([previewRequest.value.prompt_block_ids, previewRequest.value.block_mutations ?? []]) : "");
  /** The returned preview was made from another selection, or other staged block changes, than the ones on screen. */
  const previewStale = computed(() => ui.value.preview !== null && ui.value.preview.key !== previewKey.value);
  /** AgentFlow's preview is of the saved instruction text: the unsaved text is not in it. */
  const previewOmitsInstructions = computed(() => workspace.instructionsDirty.value);
  /** Why AgentFlow cannot preview this draft at all, before anything is sent; "" when it can. */
  const previewBlocked = computed(() => {
    if (!draft.value) return "";
    const limit = compositionLimit(draft.value);
    if (limit) return limit.reason;
    if (missing.value.length) return "This draft lists a block that is no longer available. Remove it in Build to preview.";
    // A staged text AgentFlow would refuse (P11): said here in place of a request that cannot succeed.
    return compositionTextProblem(draft.value, blocks.value, ui.value.snapshot?.availableInputs)?.preview ?? "";
  });
  async function refreshPreview() {
    const state = ui.value, agentId = state.agentId, request = previewRequest.value, key = previewKey.value;
    // A draft AgentFlow cannot preview is not sent: the view says why in place of the request.
    if (!request || !agentId || state.previewStatus === "loading" || busy.value || previewBlocked.value) return;
    const pending = state.previewRequest = markRaw({ controller: new AbortController() });
    state.previewStatus = "loading";state.previewReason = "";
    // Registered with the page as busy: its Save waits until the preview has finished.
    workspace.busy.value = true;
    const timer = setTimeout(() => pending.controller.abort(), previewTimeoutMs);
    const current = () => ui.value === state && state.previewRequest === pending && state.agentId === agentId;
    // Save and Cancel wait for a preview; following a link does not. A click on a link (by pointer or
    // keyboard) gives the preview up first, so the page is free before the navigation is handled. No
    // other press does. Browser Back is the host's: while the page is busy it restores the history entry.
    const giveUp = (event: Event) => {
      if (!(event.target as Element | null)?.closest?.("a[href]")) return;
      if (state.previewRequest === pending) giveUpPreview();
    };
    document.addEventListener("click", giveUp, true);
    try {
      const text = await scene.repository.value.previewPromptDraft(agentId, request, pending.controller.signal);
      if (current()) { state.preview = { text, key };state.previewStatus = "idle"; }
    } catch (error) {
      // The earlier preview and the draft stay as they are.
      if (current()) { state.previewStatus = "error";state.previewReason = `${previewReasonFor(error)}${state.preview ? " The preview below is the last one that loaded." : ""}`; }
    } finally {
      clearTimeout(timer);
      document.removeEventListener("click", giveUp, true);
      // Given up already: the page was freed then, and may be busy with something else by now.
      if (state.previewRequest === pending) { state.previewRequest = null;workspace.busy.value = false; }
    }
  }

  return { scene, workspace, ui, edit, live, editing, ready, draft, dirty, busy, reloading, saving, blocks, byId, selected, library, matches, optionalSelected, missing, lanes, createdStatus, followSavedPrompt, change, load, open, back, reset, sync, reload, cancelReload, include, remove, deselectAll, duplicate, reorder, askRemove, openBlock, localPreview, previewStale, previewOmitsInstructions, previewBlocked, refreshPreview, session };
}
export type PromptBuilder = ReturnType<typeof usePromptBuilder>;
