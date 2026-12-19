<script setup lang="ts">
// P09 · Instructions and published prompt. Owner: the P09 scene session (docs/workflows/scenes/README.md).
// Mounted once per region by AgentsWorkspace.vue. It renders in:
//                        The text keeps the app's existing name, "Agent instructions": the catalog
//                        calls it custom instructions, which the description and empty message say.
//   overlays             always mounted, renders nothing: keeps the shared state in step with the
//                        workspace (agent, Edit, saves) while the section itself is unmounted.
// The draft is the workspace's own instruction text ("instructions.base" in the edit session), so
// Save changes, Save instructions, Cancel and the leave dialog are the shell's. The save itself is
// registered in lib/agents/scenes/p09.ts. P10 mounts Prompt Builder in `detail-builder`; this
// component shows the saved blocks read-only and never edits them.
import { computed, markRaw, nextTick, onScopeDispose, ref, useId, watch } from "vue";
import { AcornBadge, AcornButton, AcornContentPreview, AcornDisclosure, AcornEmptyState, AcornForm, AcornFormField, AcornInlineAlert, AcornList, AcornSelect, AcornSkeleton, AcornTabs, AcornTextArea } from "@esconsulting-io/acorn-ui-vue";
import type { AcornSelectRef, DisclosureToggleDetail, SelectChangeRequestDetail, SelectElement, TabsChangeRequestDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import type { EditSession } from "../../../lib/agents/edit-session";
import { InstructionsSaveError, instructionsFieldTarget, instructionsLengthError, instructionsMessages, onInstructionsDetail } from "../../../lib/agents/instructions";
import { SaveRefusedError } from "../../../lib/agents/scenes/registry";
import type { InvocationMode } from "../../../lib/agents/instructions";
import { idlePreview, instructionsBuilderSlotId, instructionsViewState } from "./P09InstructionsState";
import { usePromptBuilder } from "./P10BuilderState";
import { instructionsSlice } from "../../../lib/agents/scenes/p09";
import type { AgentSceneRegion } from "../scene-context";
import { useAgentScene, useSessionSnapshot } from "../scene-context";
import { useGrowingRows } from "../instructions-field";

const props = defineProps<{ region: AgentSceneRegion }>();
const scene = useAgentScene(), workspace = scene.workspace;
const promptBuilder = props.region === "detail-instructions" ? usePromptBuilder() : null;
const edit = useSessionSnapshot(scene.edit);
const live = computed(() => scene.repository.value.mode === "live");
/** Shared by every mount of this scene, per workspace scope (P09InstructionsState.ts). */
const ui = instructionsViewState(scene);
const id = useId();
const session = () => scene.edit.value as unknown as EditSession<Record<string, unknown>>;
const draftDirty = () => (edit.value.slices as Record<string, { dirty?: boolean } | undefined>)[instructionsSlice]?.dirty === true || edit.value.unreconciledDomains.includes("instructions");

/** The label of P09's leave guard; the leave dialog lists it among the work it cannot save while that guard blocks. */
const conflictGuardLabel = "the instructions draft";
/**
 * The last Save had already saved an earlier step (Prompt Builder) when the conflict stopped it (P15,
 * `config.agents.edit.builder-text-conflict`): the conflict's message must not say nothing was saved.
 * The page's alert says what was and was not saved, so this one states only the conflict and its way out.
 */
/**
 * Whether the conflict's note may say "Nothing was saved.": only while the most recent Save is the one that
 * saved nothing. A Save that saved something since (the builder's part of Save changes, or another section's
 * own Save while the conflict stands) ends that claim. It keeps its value while a Save runs, so the note
 * does not change under an attempt that has not ended.
 */
const nothingSaved = ref(false);
watch(() => edit.value.lastOutcome, outcome => {
  if (outcome) nothingSaved.value = outcome.status === "rejected" || (outcome.status === "partial" && outcome.completed.length === 0);
}, { immediate: true });
/**
 * The last Save, when it was refused because the instructions are in conflict: by P09's pre-save check
 * (a SaveRefusedError whose cause is the typed error) or by its save step (the typed error itself).
 */
const conflictRefusal = computed(() => {
  const outcome = edit.value.lastOutcome;
  if (!outcome || outcome.status !== "rejected") return null;
  const error = outcome.error, own = error instanceof InstructionsSaveError ? error : error instanceof SaveRefusedError && error.cause instanceof InstructionsSaveError ? error.cause : null;
  return own?.kind === "conflict" ? outcome : null;
});

// ---- Shared state, kept by the always-mounted mount --------------------------------------------
function retirePreview() { ui.value.request?.controller.abort();ui.value.request = null;ui.value.preview = idlePreview(); }
function sync() { if (ui.value.agentId) ui.value.snapshot = scene.repository.value.instructionsSnapshot(ui.value.agentId); }
if (props.region === "overlays") {
  // A new detail read arrived (the agent opened, a save or a reconciling read finished).
  watch(() => workspace.detail.value, detail => {
    const state = ui.value;
    // Whatever was read or saved (text, blocks, name, description, voice, style) feeds the published prompt:
    // the loaded one is no longer known to be current, and is read again when Full Preview shows.
    retirePreview();
    if (!detail) { state.agentId = "";state.snapshot = null;return; }
    if (state.agentId !== detail.id) Object.assign(state, { agentId: detail.id, view: "full", mode: "direct", open: [], reload: "idle" });
    // The detail's instruction text is the same reading of the prompt as the snapshot's (sdk-context.ts
    // `instructionsOf`). While the text has unsaved changes the baseline it started from stands; otherwise this read is the new one.
    state.snapshot = draftDirty() ? scene.repository.value.instructionsSnapshot(detail.id) : scene.repository.value.adoptInstructions(detail.id);
  }, { immediate: true });
  // Entering Edit selects Block Preview, where the text is edited. Leaving it with a conflict (Cancel
  // dropped the draft) reads the saved instructions, so the page does not go on showing the older text.
  watch(() => workspace.editing.value, editing => { if (editing) ui.value.view = "blocks";else if (ui.value.snapshot?.conflict) void reload(); });
  // After every save attempt the repository may hold a rebased selection, or a conflict.
  watch(() => edit.value.busy, busy => { if (!busy) sync(); });
  watch(() => ui.value.snapshot?.conflict === true, conflict => { if (conflict) ui.value.view = "blocks";else ui.value.reload = "idle"; });
  // The prompt or its instructions block moved (a save found applied, a rebase, a reload): the loaded published prompt is stale.
  watch(() => `${ui.value.snapshot?.revision}/${ui.value.snapshot?.blockRevision}/${ui.value.snapshot?.included}`, () => retirePreview());
  // In a conflict the draft cannot be saved until Reload instructions, so the leave dialog must not offer
  // Save as its main action: a guard without `save` makes Discard the main action and disables Save.
  // It blocks only leaving the agent; Cancel and a section change are the shell's as usual.
  const leavesAgent = (path: string) => { const pathname = new URL(path, window.location.origin).pathname, agentId = ui.value.agentId;return !pathname.includes(`/${agentId}/`) && !pathname.endsWith(`/${agentId}`); };
  onScopeDispose(workspace.registerLeaveGuard({
    label: conflictGuardLabel,
    advice: "The saved instructions changed after you started editing, so this draft can’t be saved from here. Discard or keep editing.",
    blocks: target => live.value && ui.value.snapshot?.conflict === true && draftDirty() && target.kind !== "done" && (target.kind === "leave" || leavesAgent(target.path)),
    discard() {},
  }));
  // One owner for the conflict: Block Preview states it beside Reload instructions. The page's save alert
  // says it where Save was pressed, so it is dropped where Block Preview is (Instructions) and in the leave dialog.
  // Which alert that is comes from the refusal itself (`conflictRefusal`), never from its text, so any other
  // save alert is left alone. It is set aside, not lost: back on another section it is shown again while
  // the conflict stands.
  let setAside: string | null = null;
  // In the leave dialog it is set aside only while the dialog itself states the conflict (this guard's advice).
  const dialogStatesIt = () => workspace.leaveOpen.value && workspace.leaveChoice.value.unsavable.includes(conflictGuardLabel);
  watch(() => [workspace.saveError.value, workspace.route.value.section, conflictRefusal.value, ui.value.snapshot?.conflict === true, dialogStatesIt(), workspace.editing.value] as const, ([message, section, refusal, conflict, leaving, editing]) => {
    if (!refusal || !conflict || !editing) { setAside = null;return; }
    const stated = section === "instructions" || leaving;
    if (stated && message) { setAside = message;workspace.saveError.value = null; }
    else if (!stated && !message && setAside) { workspace.saveError.value = setAside;setAside = null; }
  });
  // The leave dialog's own Save found the conflict: that button is now disabled, which would drop focus onto
  // the page behind. It goes to Keep editing, the dialog's safe way back to the draft.
  watch(() => [conflictRefusal.value, workspace.busy.value, workspace.leaveOpen.value] as const, async ([refusal, saving, leaving]) => {
    if (!refusal || saving || !leaving) return;
    await nextTick();await new Promise(resolve => setTimeout(resolve, 0));
    if (workspace.leaveOpen.value && !document.activeElement?.closest("acorn-dialog")) document.querySelector<HTMLElement>("acorn-dialog .agents-dialog [data-acorn-dialog-close]")?.focus();
  }, { flush: "post" });
  // "Go to Instructions" is for a Save pressed elsewhere: on Instructions the user is already there.
  let targetAside: typeof workspace.saveErrorTarget.value = null;
  const own = (selector: string | undefined) => selector === instructionsFieldTarget.selector;
  watch(() => [workspace.saveErrorTarget.value, workspace.route.value.section, workspace.saveError.value] as const, ([target, section, message]) => {
    if (!message) { targetAside = null;return; }
    if (section === "instructions" && target && own(target.selector)) { targetAside = target;workspace.saveErrorTarget.value = null; }
    else if (section !== "instructions" && !target && targetAside) { workspace.saveErrorTarget.value = targetAside;targetAside = null; }
  });
  // A save produced a newer saved detail: the workspace shows it, and the published prompt is no longer current.
  onScopeDispose(onInstructionsDetail(({ kind, detail }) => {
    if (kind === "saved") workspace.acceptSaved(detail, "instructions");else workspace.acceptBaseline(detail);
    sync();
  }));
}

// ---- Full Preview: the published prompt --------------------------------------------------------
const modeLabels: Record<InvocationMode, string> = { direct: "Agent Direct", delegated: "Agent Delegated" };
const modeHelp: Record<InvocationMode, string> = { direct: "The prompt used when a person chats with this agent.", delegated: "The prompt used when another agent hands this agent a task." };
const modeSelect = ref<AcornSelectRef | null>(null);
function reasonFor(error: unknown) {
  const code = (error as { status_code?: unknown } | null)?.status_code;
  return code === 403 ? "You don’t have access to this agent’s prompt." : code === 404 ? "This agent’s prompt wasn’t found." : "AgentFlow didn’t respond.";
}
async function loadPreview() {
  const state = ui.value, agentId = state.agentId, mode = state.mode;
  if (!agentId) return;
  state.request?.controller.abort();
  const request = state.request = markRaw({ controller: new AbortController() });
  state.preview = { status: "loading", text: "", reason: "" };
  // Only the latest request for this agent and mode may answer; an earlier one was retired above.
  const current = () => ui.value === state && state.request === request && state.agentId === agentId && state.mode === mode;
  try {
    const result = await scene.repository.value.publishedPrompt(agentId, mode, request.controller.signal);
    if (current()) { state.preview = { status: "ready", text: result.system_prompt, reason: "" };state.request = null; }
  } catch (error) {
    if (current()) { state.preview = { status: "error", text: "", reason: reasonFor(error) };state.request = null; }
  }
}
function setMode(event: CustomEvent<SelectChangeRequestDetail>) {
  const mode = event.detail.value;
  if ((mode !== "direct" && mode !== "delegated") || ui.value.mode === mode) return;
  const select = event.currentTarget as SelectElement;
  select.value = mode;
  ui.value.mode = mode;
  void loadPreview();
}
async function retry() {
  if (ui.value.preview.status === "loading") return;
  await loadPreview();await nextTick();
  if (ui.value.preview.status !== "error" && (!document.activeElement || document.activeElement === document.body)) {
    modeSelect.value?.element?.querySelector<HTMLButtonElement>("[data-acorn-select-trigger]")?.focus();
  }
}
function changeView(event: CustomEvent<TabsChangeRequestDetail>) { if (event.detail.value === "full" || event.detail.value === "blocks") ui.value.view = event.detail.value; }
if (props.region === "detail-instructions") {
  // The prompt is read when Full Preview is shown and nothing is loaded for it; switching views alone reads nothing.
  watch(() => [ui.value.view, ui.value.agentId, ui.value.preview.status] as const, ([view, agentId, status]) => { if (view === "full" && agentId && status === "idle") void loadPreview(); }, { immediate: true });
  // Entering Edit here puts the cursor in the instructions once Block Preview is showing.
  watch(() => workspace.editing.value, async editing => {
    if (!editing) return;
    for (let attempt = 0; attempt < 20 && workspace.editing.value; attempt++) {
      await nextTick();await new Promise(resolve => requestAnimationFrame(resolve));
      const field = document.getElementById("agent-instructions");
      if (!field) continue;
      field.focus();
      if (document.activeElement === field) return;
    }
  });
}
const preview = computed(() => ui.value.preview);
const unsavedNote = computed(() => workspace.editing.value && workspace.dirty.value);

// ---- Block Preview: the custom text and the other included blocks ----------------------------------
const saved = computed(() => ui.value.snapshot);
const editable = computed(() => workspace.editing.value && workspace.canEdit.value && saved.value?.editable === true);
const busy = computed(() => workspace.busy.value || edit.value.busy);
const conflict = computed(() => saved.value?.conflict === true);
/** The field grows with its text (../instructions-field.ts). */
const { field, rows } = useGrowingRows(() => workspace.draftInstructions.value, props.region === "detail-instructions");
/** Text longer than AgentFlow accepts: stated on the field, and Save is refused before anything is sent (lib/agents/scenes/p09.ts). */
const tooLong = computed(() => instructionsLengthError(workspace.draftInstructions.value));
// A Save refused because the text is too long, while Instructions is showing: the field already states it, and focus goes there.
if (props.region === "detail-instructions") {
  let pending = false;
  const lengthRefusal = computed(() => {
    const outcome = edit.value.lastOutcome;
    if (!outcome || outcome.status !== "rejected") return null;
    const error = outcome.error, own = error instanceof InstructionsSaveError ? error : error instanceof SaveRefusedError && error.cause instanceof InstructionsSaveError ? error.cause : null;
    return own?.kind === "tooLong" ? own : null;
  });
  watch(lengthRefusal, refusal => { pending = refusal !== null; });
  watch(() => [lengthRefusal.value, workspace.busy.value || edit.value.busy] as const, async ([refusal, saving]) => {
    if (!refusal || saving || !pending) return;
    pending = false;
    if (!workspace.leaveOpen.value && promptBuilder?.ui.value.open) promptBuilder.back();
    await nextTick();await new Promise(resolve => setTimeout(resolve, 0));await nextTick();
    if (!workspace.leaveOpen.value) field.value?.focus();
  }, { flush: "post" });
}
// A Save refused for the conflict while Instructions is showing: nothing else on the page changes, so the
// conflict's message is announced again and focus goes to the way out.
if (props.region === "detail-instructions") {
  let announce = false;
  const recovery = computed(() => {
    const outcome = edit.value.lastOutcome;
    return outcome?.status === "partial" && outcome.failed === "instructions" && conflict.value ? outcome : conflictRefusal.value;
  });
  // A refused Save also ends an earlier "couldn’t reload" state: the alert states the conflict again.
  watch(recovery, refusal => { if (refusal) { announce = true;ui.value.refusals++;if (ui.value.reload === "error") ui.value.reload = "idle"; } });
  // Once the Save has ended (Reload is disabled while it runs, and the shell settles its own focus first).
  watch(() => [recovery.value, busy.value] as const, async ([refusal, saving]) => {
    if (!refusal || saving || !announce) return;
    announce = false;
    if (!workspace.leaveOpen.value && promptBuilder?.ui.value.open) promptBuilder.back();
    await nextTick();await new Promise(resolve => setTimeout(resolve, 0));await nextTick();
    // Never out of the leave dialog, and never away from text the user has gone back to typing.
    if (workspace.leaveOpen.value || document.activeElement === field.value) return;
    document.getElementById("p09-reload-instructions")?.focus();
  }, { flush: "post" });
}
function typed(event: Event) { workspace.draftInstructions.value = (event.target as HTMLTextAreaElement).value; }
/** On leaving the field: surrounding whitespace is not part of the text, and blank text is no text. */
function settled(event: Event) {
  const value = (event.target as HTMLTextAreaElement).value, trimmed = value.trim();
  if (trimmed !== value && !busy.value) workspace.draftInstructions.value = trimmed;
}
function toggled(event: CustomEvent<DisclosureToggleDetail>, blockId: string) {
  const open = ui.value.open.filter(item => item !== blockId);
  ui.value.open = event.detail.open ? [...open, blockId] : open;
}
/** Reload instructions: the latest saved text replaces the draft, and the conflict ends, only once the read has succeeded. */
async function reload() {
  const state = ui.value, agentId = state.agentId;
  if (state.reload === "loading" || busy.value || !agentId) return;
  state.reload = "loading";
  const ticket = session().beginRead();
  try {
    const latest = await scene.repository.value.loadInstructions(agentId, new AbortController().signal);
    if (ui.value !== state || state.agentId !== agentId) return;
    state.snapshot = latest;state.reload = "idle";
    workspace.draftInstructions.value = latest.text;
    const active = session();
    if (edit.value.editing && !edit.value.busy) active.change(instructionsSlice, latest.text);
    if (!active.hydrate(instructionsSlice, latest.text, ticket)) active.hydrate(instructionsSlice, latest.text, active.beginRead());
    const detail = workspace.detail.value;
    if (detail) workspace.acceptBaseline({ ...detail, instructions: latest.text, instructionsEditable: latest.editable });
    retirePreview();
    if (workspace.editing.value) { await nextTick();document.getElementById("agent-instructions")?.focus(); }
  } catch {
    if (ui.value !== state || state.agentId !== agentId) return;
    state.reload = "error";
    // The button was disabled while the read ran, which drops focus onto the page. It goes back to the
    // button, beside the message that now says the read failed, unless the user has moved on meanwhile.
    await nextTick();
    if (!document.activeElement || document.activeElement === document.body) document.getElementById("p09-reload-instructions")?.focus();
  }
}
</script>

<template>
  <div v-if="region === 'detail-instructions'" class="p09">
    <div class="p09-header">
      <AcornHeading size="xl"><h2>Instructions</h2></AcornHeading>
      <div v-if="saved && ui.view === 'full'" class="p09-mode">
        <label :for="`${id}-mode`"><AcornText size="sm"><span>Preview as</span></AcornText></label>
        <AcornSelect ref="modeSelect" :value="ui.mode" size="sm" controlled fit-content @select-change-request="setMode">
          <select :id="`${id}-mode`" :aria-describedby="`${id}-mode-help`" data-acorn-select-control>
            <option v-for="(label, mode) in modeLabels" :key="mode" :value="mode">{{ label }}</option>
          </select>
        </AcornSelect>
      </div>
    </div>
    <AcornTabs v-if="saved" class="surface-tabs" label="Instruction views" :value="ui.view" controlled @tabs-change-request="changeView">
      <div data-acorn-tabs-list="grouped">
        <button type="button" data-acorn-tabs-tab="full">Full Preview</button>
        <button type="button" data-acorn-tabs-tab="blocks">Block Preview</button>
      </div>
      <div data-acorn-tabs-panels>
        <section data-acorn-tabs-panel="full">
          <div class="p09-panel">
            <AcornText size="sm" tone="secondary"><p :id="`${id}-mode-help`">{{ modeHelp[ui.mode] }}</p></AcornText>
            <AcornText v-if="unsavedNote" size="sm" tone="secondary"><p>The published prompt doesn’t include unsaved changes.</p></AcornText>
            <div v-if="preview.status === 'loading' || preview.status === 'idle'" class="p09-stack" aria-busy="true">
              <AcornText size="sm" tone="secondary" role="status"><p>Loading the published prompt…</p></AcornText>
              <AcornSkeleton :rows="6" :columns="1" />
            </div>
            <AcornInlineAlert v-else-if="preview.status === 'error'" tone="critical" announcement="assertive">
              <div data-acorn-inline-alert-message><p>Couldn’t load the published prompt. {{ preview.reason }}</p></div>
              <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="retry">Retry</button></AcornButton></div>
            </AcornInlineAlert>
            <AcornEmptyState v-else-if="!preview.text.trim()" :value="{
              heading: 'No published prompt preview',
              headingLevel: 3,
              description: `The published prompt for ${modeLabels[ui.mode]} has no text.`,
            }" />
            <div v-else class="p09-stack" role="group" aria-label="Published prompt">
              <div v-if="!live"><AcornBadge size="sm">Sample data</AcornBadge></div>
              <AcornContentPreview class="p09-preview" label="Published prompt" variant="header" expansion="inline" :source="preview.text">
                <div class="p09-preview-text" data-acorn-content-preview-rendered>
                  <AcornText size="sm"><p class="p09-text">{{ preview.text }}</p></AcornText>
                </div>
              </AcornContentPreview>
            </div>
          </div>
        </section>

        <section data-acorn-tabs-panel="blocks">
          <div class="p09-panel p09-sections">
            <section :aria-labelledby="`${id}-custom`" class="p09-section">
              <div class="p09-intro">
                <AcornHeading size="sm"><h3 :id="`${id}-custom`">Agent instructions</h3></AcornHeading>
                <AcornText v-if="editable" size="sm" tone="secondary"><p :id="`${id}-custom-help`">Leave it empty to remove it from the prompt.</p></AcornText>
              </div>
              <template v-if="editable">
                <!-- The conflict's one message, with its action and the result of that action. -->
                <AcornInlineAlert v-if="conflict" :key="`conflict-${ui.refusals}`" tone="critical" announcement="assertive">
                  <div data-acorn-inline-alert-message><p>{{ ui.reload === 'error' ? 'Couldn’t reload instructions. The saved instructions changed after you started editing, and your draft is unchanged.' : (nothingSaved ? 'The saved instructions changed after you started editing. Nothing was saved. Reloading replaces your draft.' : 'The saved instructions changed after you started editing. Reloading replaces your draft.') }}</p></div>
                  <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm" :loading="ui.reload === 'loading'"><button id="p09-reload-instructions" type="button" :disabled="ui.reload === 'loading' || busy" @click="reload">Reload instructions</button></AcornButton></div>
                </AcornInlineAlert>
                <AcornForm layout="vertical" control-size="sm">
                  <form @submit.prevent>
                    <AcornTextArea>
                      <AcornFormField label="Agent instructions" label-visibility="visually-hidden" :error-message="tooLong">
                        <textarea id="agent-instructions" ref="field" :rows="rows" placeholder="Describe how this agent should respond." :aria-invalid="tooLong ? 'true' : undefined" :aria-labelledby="`${id}-custom`" :aria-describedby="`${id}-custom-help`" :value="workspace.draftInstructions.value" :disabled="busy || ui.reload === 'loading'" @input="typed" @change="settled"></textarea>
                      </AcornFormField>
                    </AcornTextArea>
                  </form>
                </AcornForm>
                <!-- What Reload would bring in, to compare with or copy from before the draft is replaced. -->
                <AcornDisclosure v-if="conflict && saved.conflictText !== null" label="Saved text" size="sm" summary-width="full" content-gap="--acorn-space-sm">
                  <div role="group" aria-label="Saved instructions">
                    <AcornText v-if="saved.conflictText.trim()" size="sm"><p class="p09-text">{{ saved.conflictText }}</p></AcornText>
                    <AcornText v-else size="sm" tone="secondary"><p>The saved agent instructions are now empty.</p></AcornText>
                  </div>
                </AcornDisclosure>
              </template>
              <template v-else>
                <!-- Edit was left during a conflict and the saved instructions could not be read: the text below is the older one. -->
                <AcornInlineAlert v-if="conflict && ui.reload === 'error'" tone="warning" announcement="assertive">
                  <div data-acorn-inline-alert-message><p>Couldn’t load the latest saved instructions. The text shown may be out of date.</p></div>
                  <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="reload">Reload instructions</button></AcornButton></div>
                </AcornInlineAlert>
                <AcornText v-if="saved.text.trim()" size="sm"><p class="p09-text">{{ saved.text }}</p></AcornText>
                <AcornText v-else size="sm" tone="secondary"><p>No agent instructions.</p></AcornText>
                <AcornText v-if="!saved.editable" size="sm" tone="secondary"><p>{{ instructionsMessages.managed }}</p></AcornText>
              </template>
            </section>

            <div :id="instructionsBuilderSlotId" class="p09-slot"></div>

            <section :aria-labelledby="`${id}-others`" class="p09-section">
              <div class="p09-intro">
                <AcornHeading size="sm"><h3 :id="`${id}-others`">Other prompt blocks</h3></AcornHeading>
                <AcornText size="sm" tone="secondary"><p>Included in this agent’s prompt, in this order.</p></AcornText>
              </div>
              <AcornList v-if="saved.blocks.length">
                <ul aria-label="Included prompt blocks" class="p09-blocks">
                  <li v-for="block in saved.blocks" :key="block.id">
                    <AcornDisclosure :label="block.label" size="sm" summary-width="full" content-gap="--acorn-space-sm" :open="ui.open.includes(block.id)" @disclosure-toggle="toggled($event, block.id)">
                      <div class="p09-stack">
                        <AcornText v-if="block.description" size="sm" tone="secondary"><p>{{ block.description }}</p></AcornText>
                        <div v-if="block.source !== null" role="group" :aria-label="`${block.label} source`"><AcornText size="sm"><p class="p09-text">{{ block.source }}</p></AcornText></div>
                        <AcornText v-else size="sm" tone="secondary"><p>No source text. This block is filled in when the agent runs.</p></AcornText>
                        <AcornText v-if="block.kind === 'managed' && block.source !== null" size="sm" tone="secondary"><p>Managed block. Its source can’t be edited.</p></AcornText>
                      </div>
                    </AcornDisclosure>
                  </li>
                </ul>
              </AcornList>
              <AcornText v-else size="sm" tone="secondary"><p>No additional prompt blocks are configured.</p></AcornText>
            </section>
          </div>
        </section>
      </div>
    </AcornTabs>
    <slot v-else />
  </div>
</template>

<style scoped>
/* Arrangement only: where the section's parts sit. Every control, text style and color is Acorn's.
   Each Block Preview section is a single column: heading, then the content. Prompt text keeps
   its line breaks. */
.p09 { position: relative; display: grid; gap: var(--acorn-space-md); min-inline-size: 0; }
.p09-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--acorn-space-sm) var(--acorn-space-md); }
.p09-mode { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-xs) var(--acorn-space-sm); }
.p09-preview { --acorn-content-preview-background: var(--acorn-app-surface-background); }
.p09-preview-text { padding: var(--acorn-space-sm) var(--acorn-space-md); }
.p09-panel { display: grid; gap: var(--acorn-space-md); min-inline-size: 0; padding-block-start: var(--acorn-space-lg); }
.p09-sections { gap: var(--acorn-space-xl); }
.p09-section { display: grid; gap: var(--acorn-space-md); min-inline-size: 0; }
.p09-intro { display: grid; gap: var(--acorn-space-xs); min-inline-size: 0; }
.p09-stack { display: grid; gap: var(--acorn-space-sm); min-inline-size: 0; }
.p09-blocks { display: grid; gap: var(--acorn-space-sm); }
.p09-slot { min-inline-size: 0; }
.p09-slot:empty { display: none; }
/* A readable measure for prompt text (Acorn Text has no measure option; region width is the app's to set). */
.p09-text { white-space: pre-wrap; overflow-wrap: anywhere; max-inline-size: 80ch; }
</style>
