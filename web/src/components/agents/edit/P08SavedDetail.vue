<script setup lang="ts">
// P08 · Saved detail, edit session and leaving. Owner: the P08 scene session (docs/workflows/scenes/README.md).
// detail-header: the edit status and one group of edit actions. Cancel leaves Edit and drops the
// agent's drafts directly, with no whole-agent confirmation (config.agents.edit.cancel, done-dirty).
// Save changes is the header's one primary action: the save-all path (builder, Instructions, Config).
// The section Save that AgentsWorkspace passes in the `actions` slot (P15's region, the standalone
// per-section adaptation) joins the same group as the quiet (ghost) action, before Cancel; P15 owns the
// aggregate save's semantics. The standalone leave dialog (leave-dialog region) still guards navigation away.
// detail-notices adds Cancel's visible result. Other regions render the wrapped UI.
import { computed, nextTick, onScopeDispose, ref, watch } from "vue";
import { AcornBadge, AcornButton, AcornButtonGroup, AcornInlineAlert, AcornTooltip } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { AgentSceneRegion } from "../scene-context";
import { useAgentScene } from "../scene-context";
import { accessMessages, accessOf, isReadOnlySystemAgent, systemEditLocked } from "../../../lib/agents/access";
import { reloadInstructionsTarget } from "../../../lib/agents/instructions";

const props = defineProps<{ region: AgentSceneRegion }>();
const { workspace, repository } = useAgentScene();
const { selected, editing, dirty, canEdit, busy, saveStuck, cancelNotice, savingFrom, savedNotice, saveBlocked, saveBlockedReason, startEditing, cancelEditing, save } = workspace;
const inlineConfig = computed(() => workspace.route.value.section === "config" && canEdit.value && (!editing.value || workspace.inlineConfigSession.value));
const aggregateActions = computed(() => !inlineConfig.value || workspace.otherDraftsDirty.value);
const toggle = ref<HTMLButtonElement | null>(null);
if (props.region === "detail-header") onScopeDispose(workspace.registerControl("editToggle", () => toggle.value));
/** The group of edit actions, by ref: what counts as "inside the header's actions" is not looked up by selector (Fix A). */
const group = ref<{ element: HTMLElement | null } | null>(null);

// Cancel keeps its element (it becomes Edit agent), so focus stays unless the button was disabled while
// busy (Cancel reading back an unconfirmed save, or a save). A save can also leave its button disabled
// (nothing left to save). Either drops focus to the page. Recover it (composition.md focus recovery); leave focus alone if the user moved it.
let focusedAtSave: Element | null = null;
watch(busy, async (running, wasRunning) => {
  if (props.region !== "detail-header") return;
  const root = group.value?.element ?? null;
  if (running) { focusedAtSave = root?.contains(document.activeElement) ? document.activeElement : null;return; }
  if (!wasRunning || !focusedAtSave) return;
  const from = focusedAtSave;focusedAtSave = null;
  await nextTick();
  const active = document.activeElement, usable = (element: Element) => element.isConnected && !(element as HTMLButtonElement).disabled;
  // A press on a control that is disabled while busy gives focus to the nearest focusable container: that is
  // focus lost to the page, not focus the user moved to another control.
  const moved = active instanceof HTMLElement && active !== document.body && active !== from && active.matches("a[href], button, input, select, textarea, summary, [contenteditable], [tabindex]:not([tabindex='-1'])");
  if (moved) return;
  if (active === from && usable(from)) return;
  // Back to the pressed button when it can be used again (the save failed). When Save changes is unavailable because
  // the Save found an instructions conflict, to Reload instructions if it is on the page (the way out; Fix A). Otherwise to Cancel.
  const reload = saveBlocked.value ? document.querySelector<HTMLElement>(reloadInstructionsTarget.selector) : null;
  const target = usable(from) ? from as HTMLElement : reload?.getClientRects().length ? reload : toggle.value;
  if (target?.isConnected) target.focus({ preventScroll: true });
  else if (workspace.route.value.section === "config" && canEdit.value) workspace.focusControl("nameField");
});
</script>

<template>
  <template v-if="props.region === 'detail-header'">
    <!-- A Save's confirmation is said here, beside the edit status, whichever Save it was: the header stays in view
         however far down the page the user was, and the page is not scrolled to show it (Fix A; review F3). A section
         Save that leaves other sections unsaved says what it saved ("Config saved."). The polite status announcement
         already carries it to assistive technology, so this text is not a second live region. -->
    <AcornText v-if="savedNotice && canEdit" size="sm" tone="secondary"><span>{{ savedNotice }}</span></AcornText>
    <AcornText v-if="editing && (!inlineConfig || dirty)" size="sm" tone="secondary"><span>{{ dirty ? 'Unsaved changes' : 'No unsaved changes' }}</span></AcornText>
    <!-- While Save changes is unavailable for an instructions conflict, the button carries the reason as its description on
         every section (the visible statement is the page's alert, or Block Preview's on Instructions), so the words are on the page once. -->
    <!-- While its own Save runs, Save changes is not natively disabled: Acorn's loading state marks it busy and unavailable
         (aria-busy, aria-disabled) and ignores presses, so focus stays on the pressed button instead of falling to the page (P15 review F4). -->
    <AcornButtonGroup v-if="selected?.editable && !isReadOnlySystemAgent(selected) && (!inlineConfig || dirty || busy)" ref="group" treatment="spaced" size="sm" gap="xs" aria-label="Edit actions">
      <!-- One primary action, last: Save changes saves every section and finishes Edit. The section Save (the `actions`
           slot; row config.agents.edit.save-tab keeps it as its own command) comes first as the quiet one. -->
      <slot name="actions" />
      <AcornButton v-if="aggregateActions" variant="secondary" size="sm"><button ref="toggle" type="button" :disabled="!canEdit || busy" @click="editing ? cancelEditing() : startEditing()"><AppIcon v-if="!editing" name="action.edit" data-acorn-button-icon="start" />{{ editing ? 'Cancel' : 'Edit agent' }}</button></AcornButton>
      <AcornButton v-if="editing && aggregateActions" variant="primary" size="sm" :loading="busy && savingFrom === 'header'"><button type="button" :disabled="(busy && savingFrom !== 'header') || !dirty || saveStuck || saveBlocked" :aria-description="saveBlockedReason ?? undefined" @click="save('all', 'header')">Save changes</button></AcornButton>
    </AcornButtonGroup>
    <AcornTooltip v-else-if="systemEditLocked(selected, accessOf(repository), repository.mode)">
      <AcornButton variant="secondary" size="sm">
        <button type="button" aria-disabled="true" :aria-description="accessMessages.system"><AppIcon name="action.edit" data-acorn-button-icon="start" />Edit agent</button>
      </AcornButton>
      <template #content><span>{{ accessMessages.system }}</span></template>
    </AcornTooltip>
    <AcornBadge v-else-if="selected && !isReadOnlySystemAgent(selected) && !canEdit" size="sm">Read only</AcornBadge>
  </template>
  <template v-else-if="props.region === 'detail-notices'">
    <!-- An agent that cannot be edited here has no save message; why it cannot is said once, by P16's mount after this one. -->
    <slot v-if="canEdit" />
    <AcornInlineAlert v-if="cancelNotice?.tone === 'warning'"><div data-acorn-inline-alert-message><p>{{ cancelNotice.message }}</p></div></AcornInlineAlert>
    <AcornText v-else-if="cancelNotice" size="sm"><p>{{ cancelNotice.message }}</p></AcornText>
  </template>
  <slot v-else />
</template>
