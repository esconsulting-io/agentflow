<script setup lang="ts">
// P10 · Prompt Builder composition and preview. Owner: the P10 scene session (docs/workflows/scenes/README.md).
import { computed, nextTick, onScopeDispose, ref, watch } from "vue";
import { AcornBadge, AcornBox, AcornButton, AcornConfirmationDialog, AcornDrawer, AcornStack, AcornSurfaceHeader } from "@esconsulting-io/acorn-ui-vue";
import type { ConfirmationDialogActionDetail, DrawerOpenChangeDetail } from "@esconsulting-io/acorn-ui-elements";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import DrawerPaneLayout from "../../DrawerPaneLayout.vue";
import { PromptBuilderSaveError, compositionSlice, createdNotIncludedNote, onPromptCompositionSaved, promptBuilderTarget, savedComposition } from "../../../lib/agents/prompt-builder";
import { SaveRefusedError } from "../../../lib/agents/scenes/registry";
import { focusConfirmationCancel, settleToolsFocus, toolsActiveElement } from "../../../lib/tools-focus";
import { instructionsBuilderSlotId, instructionsViewState } from "./P09InstructionsState";
import { builderHeadingId, builderLauncherId, openedBlock, usePromptBuilder } from "./P10BuilderState";
import P10Builder from "./P10Builder.vue";
import P10BlockPanel from "./P10BlockPanel.vue";
import { newBlockState } from "./P11BlockState";
import type { AgentSceneRegion } from "../scene-context";

const props = defineProps<{ region: AgentSceneRegion; canSaveInstructions?: boolean }>();
const emit = defineEmits<{ "go-to-save-target": [] }>();
const builder = usePromptBuilder();
const { scene, workspace, ui, edit, editing, reloading } = builder;
const { busy, cancelEditing, dirty, save, saveBlocked, saveBlockedReason, saveStuck, savedNotice, savingFrom } = workspace;
const newBlock = newBlockState(scene);
const newBlockTransitioning = computed(() => newBlock.value.open || newBlock.value.closing !== null);
/** P09's view state: which of Full Preview and Block Preview is showing, and the saved instructions it lists. */
const instructions = instructionsViewState(scene);
const onInstructions = computed(() => workspace.route.value.kind === "detail" && workspace.route.value.section === "instructions");
const placed = computed(() => editing.value && onInstructions.value && instructions.value.snapshot !== null && ui.value.agentId !== "");
const showing = computed(() => placed.value && instructions.value.view === "blocks" && ui.value.open);
const opened = computed(() => openedBlock(scene));
const companion = computed(() => opened.value === null ? null : scene.companion.current.value);
const drawer = ref<InstanceType<typeof AcornDrawer> | null>(null);
const heading = ref<HTMLElement | null>(null);
const returnFocus = ref<HTMLElement | null>(null);
const canDismiss = computed(() => !edit.value.busy);

const slot = ref<HTMLElement | null>(null);
if (props.region === "detail-builder") {
  watch(placed, async here => {
    if (!here) { slot.value = null;return; }
    await nextTick();
    slot.value = placed.value ? document.getElementById(instructionsBuilderSlotId) : null;
  }, { immediate: true });
}

function closeBlock() {
  scene.companion.close({ fallback: heading.value });
}

function closeDrawer() {
  const opener = returnFocus.value ?? document.getElementById(builderLauncherId);
  const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  builder.back();
  void nextTick(() => settleToolsFocus(opener, true, () => !showing.value, [active, heading.value]));
}

function goToSaveTarget() {
  builder.back();
  emit("go-to-save-target");
}

function requestClose(event: CustomEvent<DrawerOpenChangeDetail>) {
  if (event.target !== drawer.value?.element || event.detail.open || !canDismiss.value) return;
  if (opened.value !== null) closeBlock();
  else closeDrawer();
}

function closeDrawerFromHeader(event: MouseEvent) {
  if (opened.value === null) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  closeDrawer();
}

// ---- overlays: shared state, kept by the always-mounted mount -----------------------------------
/** The last Save, when it was refused because the saved prompt changed: by the pre-save check or by the save step. */
const conflictRefusal = computed(() => {
  const outcome = edit.value.lastOutcome;
  if (!outcome || outcome.status !== "rejected") return null;
  const error = outcome.error, own = error instanceof PromptBuilderSaveError ? error : error instanceof SaveRefusedError && error.cause instanceof PromptBuilderSaveError ? error.cause : null;
  return own?.kind === "conflict" ? outcome : null;
});
const conflict = computed(() => ui.value.snapshot?.conflict === true);
const dialog = ref<InstanceType<typeof AcornConfirmationDialog> | null>(null);
if (props.region === "overlays") {
  const agentId = () => workspace.route.value.kind === "detail" ? workspace.route.value.agentId ?? "" : "";
  // Another agent: nothing of the previous one carries over, and its pending read can no longer answer.
  watch(agentId, id => { if (ui.value.agentId !== id) builder.reset(id); }, { immediate: true });
  // Edit ended (Cancel, a discard, a reload of the agent): the builder closes and what it read is dropped.
  watch(() => workspace.editing.value, now => { if (!now && (ui.value.status !== "idle" || ui.value.open)) builder.reset(ui.value.agentId); });
  watch(showing, (shown, wasShown) => {
    if (shown) {
      returnFocus.value = document.getElementById(builderLauncherId);
      return;
    }
    if (!wasShown) return;
    builder.cancelReload();
    if (!workspace.editing.value && onInstructions.value) {
      const active = toolsActiveElement();
      const target = workspace.control("editToggle") ?? workspace.pageHeading.value;
      returnFocus.value = target;
      void nextTick(() => settleToolsFocus(target, true, () => !showing.value, [active, heading.value]));
    }
  }, { flush: "sync" });
  // The details Panel belongs to the builder: hidden with it, and closed when its block is gone.
  watch(() => [showing.value, openedBlock(scene), builder.byId.value] as const, ([shown, id, known]) => {
    if (id === null || shown && known.has(id)) return;
    scene.companion.close({ returnFocus: false, fallback: document.getElementById(builderHeadingId) });
  });
  /**
   * A read of the agent arrived (a save by another section, a reconciling read, a reload). It also
   * read the prompt. Synchronously, because the read that settles an unconfirmed save is followed at
   * once by the retry: the composition must be settled before that retry decides what to send.
   *   - The builder's last save was never confirmed: the read says whether it was applied.
   *   - The composition has no unsaved changes: the read is where the next draft starts, so a save
   *     made here by Instructions does not look like someone else's change to the next builder save.
   */
  watch(() => workspace.detail.value, detail => {
    const state = ui.value;
    if (!detail || state.agentId !== detail.id || state.status !== "ready") return;
    const session = builder.session(), now = session.snapshot(), slice = now.slices[compositionSlice];
    if (!slice || slice.status !== "ready" || slice.draft === undefined) return;
    if (now.unreconciledDomains.includes("builder")) {
      const settled = scene.repository.value.settlePromptComposition(detail.id, slice.draft);
      if (!settled) return;
      const saved = savedComposition(settled.snapshot);
      // Applied: the draft is what is saved, so nothing is left to send. Otherwise the draft stays, against the saved prompt.
      if (settled.applied && now.editing && !now.busy) session.change(compositionSlice, saved);
      session.hydrate(compositionSlice, saved, session.beginRead());
    } else if (!slice.dirty) {
      const adopted = scene.repository.value.adoptPromptComposition(detail.id);
      if (adopted) session.hydrate(compositionSlice, savedComposition(adopted), session.beginRead());
    }
    builder.sync();
  }, { flush: "sync" });
  // After every save attempt the repository may hold a newer saved prompt, or a conflict.
  watch(() => edit.value.busy, busy => { if (!busy) builder.sync(); });
  /**
   * A builder save was confirmed. Block Preview's list of saved blocks, and the published prompt, follow
   * it (`followSavedPrompt`, which says when it does not).
   */
  /**
   * The blocks this Edit's saves created without including them. They are said once: with the page's
   * saved confirmation when the whole Save succeeded, or by the library (`createdStatus`) while Edit
   * stays open because a later section failed. They belong to that Edit: when it ends, by a Save, a
   * Cancel or another agent, nothing is carried into the next one. (`builder.reset` clears the
   * library's copy with the rest of the builder's state; this one outlives it by the one flush in
   * which the confirmation appears.)
   */
  let created: string[] = [];
  onScopeDispose(onPromptCompositionSaved(({ agentId: id, created: names }) => {
    created = [...created, ...names.filter(name => !created.includes(name))];
    ui.value.created = [...created];
    builder.sync();
    builder.followSavedPrompt(id);
  }));
  watch(() => [workspace.savedNotice.value, workspace.editing.value] as const, ([notice, inEdit]) => {
    const note = createdNotIncludedNote(created);
    // "Changes saved." is the page's; what the Save created besides is added to it, in the same place.
    // Only the whole Save's, which ends Edit. A section's own confirmation ("Config saved.") is about that
    // section: the library goes on saying what was created until the Edit ends.
    if (inEdit) return;
    if (notice && note && !notice.includes(note)) workspace.savedNotice.value = `${notice} ${note}`;
    if (notice && note) ui.value.created = [];
    created = [];
  });
  // In a conflict the builder is where the way out is: it opens, in Block Preview.
  watch(conflict, now => { if (now) { ui.value.open = true;instructions.value.view = "blocks"; } else ui.value.reload = "idle"; });
  watch(conflictRefusal, refusal => { if (refusal) { ui.value.refusals++;if (ui.value.reload === "error") ui.value.reload = "idle"; } });
  // One owner for the conflict: the builder states it beside Reload prompt blocks. The page's save alert
  // says it where Save was pressed, so it is set aside while the builder is on screen and shown again
  // on another section while the conflict stands. Which alert that is comes from the refusal itself,
  // never from its text.
  let setAside: string | null = null, targetAside: typeof workspace.saveErrorTarget.value = null;
  watch(() => [workspace.saveError.value, showing.value, conflictRefusal.value, conflict.value, workspace.editing.value, workspace.leaveOpen.value] as const, ([message, shown, refusal, standing, inEdit, leaving]) => {
    if (!refusal || !standing || !inEdit) { setAside = null;targetAside = null;return; }
    const stated = shown && !leaving;
    if (stated && message) { setAside = message;targetAside = workspace.saveErrorTarget.value;workspace.saveError.value = null; }
    else if (!stated && !message && setAside) { workspace.saveError.value = setAside;workspace.saveErrorTarget.value = targetAside;setAside = null;targetAside = null; }
  });
  // "Go to Prompt Builder" is for a Save pressed where the builder is not: while it is on screen the
  // offer is set aside, and it comes back with the alert on another section.
  let offerAside: typeof workspace.saveErrorTarget.value = null;
  watch(() => [workspace.saveErrorTarget.value, showing.value, workspace.saveError.value] as const, ([target, shown, message]) => {
    if (!message) { offerAside = null;return; }
    if (shown && target?.selector === promptBuilderTarget.selector) { offerAside = target;workspace.saveErrorTarget.value = null; }
    else if (!shown && !target && offerAside) { workspace.saveErrorTarget.value = offerAside;offerAside = null; }
  });
  // A Save refused for the conflict while the builder shows: focus goes to the way out, once the Save has
  // ended and the page has settled its own focus. Never out of the leave dialog.
  let announce = false;
  watch(conflictRefusal, refusal => { if (refusal) announce = true; });
  watch(() => [conflictRefusal.value, builder.busy.value, showing.value] as const, async ([refusal, saving, shown]) => {
    if (!refusal || saving || !announce || !shown) return;
    announce = false;
    await nextTick();await new Promise(resolve => setTimeout(resolve, 0));await nextTick();
    if (!workspace.leaveOpen.value) document.getElementById("p10-reload")?.focus();
  }, { flush: "post" });
}

// ---- The remove confirmation ----------------------------------------------------------------------
const removal = computed(() => ui.value.removal);
const removalOpener = ref<HTMLElement | null>(null);
watch(removal, asked => {
  if (asked) removalOpener.value = toolsActiveElement();
}, { flush: "sync" });

function decided(event: CustomEvent<ConfirmationDialogActionDetail>) {
  if (event.target !== dialog.value?.element) return;
  const asked = ui.value.removal;
  ui.value.removal = null;
  if (asked && event.detail.action === "confirm") builder.remove(asked.id);
  void settleToolsFocus(removalOpener.value, true, () => !removal.value, [heading.value]);
}
</script>

<template>
  <Teleport v-if="region === 'detail-builder' && slot" :to="slot">
    <section class="p10-launcher" aria-labelledby="p10-launcher-title">
      <div>
        <AcornHeading size="sm"><h3 id="p10-launcher-title">Prompt Builder</h3></AcornHeading>
        <AcornText size="sm" tone="secondary"><p>Choose the blocks this prompt includes and their order.</p></AcornText>
      </div>
      <AcornStack direction="inline" align="start">
        <AcornBadge v-if="builder.dirty.value" size="sm" tone="warning">Unsaved prompt changes</AcornBadge>
        <AcornButton variant="secondary" size="sm"><button :id="builderLauncherId" type="button" aria-haspopup="dialog" @click="builder.open()">Open Prompt Builder</button></AcornButton>
      </AcornStack>
    </section>
  </Teleport>
  <template v-else-if="region === 'overlays'">
    <AcornDrawer ref="drawer" class="p10-drawer" :open="showing" controlled size="lg" body-scroll="content"
      :initial-focus-element="heading" :final-focus-element="returnFocus" @drawer-open-change="requestClose">
      <section data-acorn-drawer-content>
        <DrawerPaneLayout :open="companion !== null" label="Prompt Builder" :companion-label="companion?.label ?? ''" @close="closeBlock">
          <header>
            <AcornSurfaceHeader>
              <AcornHeading slot="heading" size="sm"><h2 :id="builderHeadingId" ref="heading" tabindex="-1" data-acorn-drawer-title>Prompt Builder</h2></AcornHeading>
              <AcornText v-if="showing && savedNotice" slot="actions" size="sm" tone="secondary" role="status" aria-live="off"><span>{{ savedNotice }}</span></AcornText>
              <AcornText v-if="showing" slot="actions" size="sm" tone="secondary" role="status"><span>{{ dirty ? 'Unsaved changes' : 'No unsaved changes' }}</span></AcornText>
              <AcornButton slot="dismiss" variant="ghost" size="icon-sm">
                <button type="button" data-acorn-drawer-close aria-label="Back to Block Preview" :disabled="!canDismiss" @click.capture="closeDrawerFromHeader"><AppIcon name="action.close" data-acorn-button-icon="start" /></button>
              </AcornButton>
            </AcornSurfaceHeader>
          </header>
          <div data-acorn-drawer-body data-content-scroll>
            <P10Builder :heading="heading" @go-to-save-target="goToSaveTarget" />
          </div>
          <footer v-if="showing">
            <AcornButton variant="ghost" size="sm" :loading="busy && savingFrom === 'section'">
              <button type="button" :disabled="newBlockTransitioning || reloading || busy && savingFrom !== 'section' || !busy && !canSaveInstructions" @click="save('instructions')">Save instructions</button>
            </AcornButton>
            <AcornButton variant="secondary" size="sm"><button type="button" :disabled="newBlockTransitioning || busy" @click="cancelEditing()">{{ dirty ? 'Discard agent changes' : 'Cancel agent edit' }}</button></AcornButton>
            <AcornButton variant="primary" size="sm" :loading="busy && savingFrom === 'header'">
              <button type="button" :disabled="newBlockTransitioning || reloading || busy && savingFrom !== 'header' || !dirty || saveStuck || saveBlocked" :aria-description="saveBlockedReason ?? undefined" @click="save('all', 'header')">Save changes</button>
            </AcornButton>
          </footer>
          <template #companion="scope">
            <P10BlockPanel v-if="companion" :compact="scope.compact" @close="closeBlock" />
          </template>
        </DrawerPaneLayout>
      </section>
    </AcornDrawer>
    <AcornConfirmationDialog ref="dialog" :open="removal !== null" :final-focus-element="removalOpener" @confirmation-action="decided">
    <section data-acorn-confirmation-dialog-content class="agents-dialog" @focus="focusConfirmationCancel">
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove {{ removal?.label ?? 'block' }}?</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>This removes {{ removal?.label ?? 'the block' }} from this prompt only. You can add it again from the block library.</p></AcornText></AcornBox></div>
      <footer class="agents-dialog-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
        <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove block</button></AcornButton>
      </footer>
    </section>
    </AcornConfirmationDialog>
  </template>
  <slot v-else />
</template>

<style scoped>
.p10-launcher {
  display: flex;
  flex-wrap: wrap;
  align-items: start;
  justify-content: space-between;
  gap: var(--acorn-space-sm) var(--acorn-space-md);
}
.p10-drawer { --acorn-drawer-width-lg: 76rem; }
</style>
