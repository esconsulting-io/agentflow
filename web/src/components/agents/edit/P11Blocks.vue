<script setup lang="ts">
// P11 · New or edited prompt block: the always-mounted part (the `overlays` mount of P11PromptBlock.vue).
// It works inside P10's Prompt Builder and puts its two controls where P10 leaves room for them:
//   "Create block"    in the block library (`#p10-block-create`), before the list it adds to
//   "Prompt text"     in a block's details Panel (`#p10-block-editor`), in the place of the source
// and renders the new-block form (./P11NewBlockForm.vue), a modal Drawer.
// When AgentFlow refuses a Save for a block's text, the reason is beside that block's Prompt text field,
// which may be closed or on another section: this mount brings the field into view, with focus.
import { computed, nextTick, onScopeDispose, watch } from "vue";
import { markRaw } from "vue";
import { ref } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog } from "@esconsulting-io/acorn-ui-vue";
import type { ConfirmationDialogActionDetail } from "@esconsulting-io/acorn-ui-elements";
import { AcornHeading, AcornText } from "../../AcornTypography";
import { PromptBuilderSaveError, discardStagedBlock, newBlockDirty, refusedTextReason } from "../../../lib/agents/prompt-builder";
import { SaveRefusedError } from "../../../lib/agents/scenes/registry";
import { focusConfirmationCancel, settleToolsFocus, toolsActiveElement } from "../../../lib/tools-focus";
import { instructionsViewState } from "./P09InstructionsState";
import { builderHeadingId, openedBlock, usePromptBuilder } from "./P10BuilderState";
import { closeNewBlock, createSlotId, editorSlotId, newBlockState, useSlotElement } from "./P11BlockState";
import P11BlockText from "./P11BlockText.vue";
import P11NewBlockForm from "./P11NewBlockForm.vue";

const builder = usePromptBuilder();
const { scene, workspace, ui, edit, editing, ready, draft, busy, byId, selected } = builder;
const state = newBlockState(scene);
const instructions = instructionsViewState(scene);
const onInstructions = computed(() => workspace.route.value.kind === "detail" && workspace.route.value.section === "instructions");
const building = computed(() => editing.value && onInstructions.value && instructions.value.snapshot !== null && ui.value.agentId !== "" && ui.value.open && ready.value);
const rendered = () => [ui.value.status, ui.value.view, instructions.value.view, draft.value, openedBlock(scene)];
const createSlot = useSlotElement(createSlotId, () => building.value, rendered);

/** The block the details Panel shows, when its text can be edited here: included, editable, and not the instruction text. */
const edited = computed(() => {
  const id = openedBlock(scene), block = id === null ? null : byId.value.get(id) ?? null;
  return building.value && block && block.kind === "editable" && !block.instructions && selected.value.has(block.id) ? block.id : null;
});
const editorSlot = useSlotElement(editorSlotId, () => edited.value !== null, rendered);

/** Said after Add to prompt, until the draft changes again. */
const added = computed(() => { const last = state.value.added, now = draft.value;return last && now && last.draft === JSON.stringify([now.blockIds, now.mutations]) ? last.text : ""; });
function openForm(event: Event) {
  if (busy.value || !building.value) return;
  const current = state.value;
  closeNewBlock(current);
  current.opener = markRaw(event.currentTarget as HTMLElement);current.open = true;
}

// ---- Discard one block that was never saved ----------------------------------------------------
const discardDialog = ref<InstanceType<typeof AcornConfirmationDialog> | null>(null);
const discardOpener = ref<HTMLElement | null>(null);
watch(() => state.value.discard, asked => {
  if (asked) discardOpener.value = toolsActiveElement();
}, { flush: "sync" });

function discardDecided(event: CustomEvent<ConfirmationDialogActionDetail>) {
  if (event.target !== discardDialog.value?.element) return;
  const asked = state.value.discard;
  state.value.discard = null;
  // The block goes from the draft; its details Panel closes itself and focus goes to the builder's heading (P10).
  if (asked && event.detail.action === "confirm" && draft.value) builder.change(discardStagedBlock(draft.value, asked.id));
  if (event.detail.action === "cancel") {
    void settleToolsFocus(discardOpener.value, true, () => building.value && state.value.discard === null, [toolsActiveElement()]);
  }
}

// ---- A Save AgentFlow refused for a block's text: bring that field into view ----------------------
/**
 * The block whose text the last Save was refused for, while the draft still holds that text. The
 * reason is said beside its Prompt text field (./P11BlockText.vue) and on the page's save alert.
 */
const refusedBlock = computed(() => {
  const outcome = edit.value.lastOutcome, error = outcome?.status === "rejected" ? outcome.error : null;
  const own = error instanceof PromptBuilderSaveError ? error : error instanceof SaveRefusedError && error.cause instanceof PromptBuilderSaveError ? error.cause : null;
  // The refusal names only the blocks that can be at fault (prompt-builder.ts `templateRefusal`); the first that still holds its text is shown.
  return Object.keys(own?.fields ?? {}).find(id => refusedTextReason(own, id, byId.value.get(id)?.body ?? null) !== "") ?? null;
});
let revealing = 0;
/**
 * Open Prompt Builder on Build and the block's details, then put focus in its Prompt text field and
 * centre it. A block that is left out has no field (its text is shown as source): its details open
 * with the reason (P10BlockPanel.vue), and focus is on their heading, as for any details Panel.
 */
async function revealRefused() {
  const id = refusedBlock.value, mine = ++revealing;
  if (id === null) return;
  instructions.value.view = "blocks";ui.value.open = true;ui.value.view = "build";
  for (let attempt = 0; attempt < 60; attempt++) {
    await nextTick();await new Promise(resolve => requestAnimationFrame(resolve));
    if (mine !== revealing || refusedBlock.value !== id || !onInstructions.value || workspace.leaveOpen.value) return;
    if (!building.value || !byId.value.has(id)) continue;
    if (openedBlock(scene) !== id) { builder.openBlock(id, document.getElementById(builderHeadingId));continue; }
    if (!selected.value.has(id)) return;
    const field = editorSlot.value?.querySelector<HTMLTextAreaElement>("textarea");
    if (!field) continue;
    field.focus({ preventScroll: true });field.scrollIntoView({ block: "center" });
    if (document.activeElement === field) return;
  }
}
// Each of these is a moment to bring the field up while the refusal stands: the Save has ended with it,
// Instructions is opened (the page alert's "Go to Prompt Builder", or the section link), or the leave
// dialog whose Save was refused has closed. Never under that dialog, and never while a Save runs.
// Each source is watched by its own value: a draft change (typing anywhere, a tick, another block's text)
// changes none of them, so it never takes focus back to the refused field.
watch([refusedBlock, () => edit.value.busy, onInstructions, () => workspace.leaveOpen.value], ([id, saving, here, leaving]) => {
  if (id !== null && !saving && here && !leaving) void revealRefused();
}, { flush: "post" });

// The form belongs to one Edit of one agent's builder: when that goes, so does the form.
watch([() => ui.value.agentId, () => workspace.editing.value, () => workspace.route.value.kind, () => workspace.route.value.section], () => { if (state.value.open || state.value.added || state.value.discard) { closeNewBlock(state.value);state.value.opener = null;state.value.discard = null; } });
// Input in an open form is asked about before a navigation that would drop it. It cannot be saved
// from the leave dialog (Add to prompt is the form's own step), so the choice is discard or stay.
onScopeDispose(workspace.registerLeaveGuard({ label: "the new prompt block", blocks: () => state.value.open && newBlockDirty(state.value.form), discard: () => { closeNewBlock(state.value); } }));
</script>

<template>
  <Teleport v-if="createSlot" :to="createSlot">
    <div class="p11-create">
      <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" aria-haspopup="dialog" @click="openForm">Create block</button></AcornButton>
      <!-- Always present, so its text is announced when a block is added. -->
      <div role="status"><AcornText v-if="added" size="sm" tone="secondary"><p>{{ added }}</p></AcornText></div>
    </div>
  </Teleport>
  <Teleport v-if="editorSlot && edited !== null" :to="editorSlot"><P11BlockText :block-id="edited" /></Teleport>
  <P11NewBlockForm />
  <AcornConfirmationDialog ref="discardDialog" :open="state.discard !== null" :final-focus-element="discardOpener" @confirmation-action="discardDecided">
    <section data-acorn-confirmation-dialog-content class="agents-dialog" @focus="focusConfirmationCancel">
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard {{ state.discard?.label ?? 'new block' }}?</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>This block isn’t saved yet. Its text and description will be discarded.</p></AcornText></AcornBox></div>
      <footer class="agents-dialog-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep block</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard block</button></AcornButton>
      </footer>
    </section>
  </AcornConfirmationDialog>
</template>

<style scoped>
/* Arrangement only. */
.p11-create { display: grid; gap: var(--acorn-space-xs); justify-items: start; min-inline-size: 0; }
.p11-create > [role="status"]:empty { display: none; }
</style>
