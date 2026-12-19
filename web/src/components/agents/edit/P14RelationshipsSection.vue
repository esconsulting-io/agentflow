<script setup lang="ts">
// P14 · Agent relationships on the saved agent's Config page. Owner: the P14 scene session.
//
// Rendered by AgentConfigSection.vue as the last section of the Config page's section grid.
import { computed, nextTick, ref, useId, watch } from "vue";
import { AcornButton, AcornCombobox, AcornFormField, AcornInlineAlert, AcornInput, AcornLoadingIndicator } from "@esconsulting-io/acorn-ui-vue";
import type { ComboboxChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import SettingsSection from "../../settings/SettingsSection.vue";
import AppIcon from "../../AppIcon.vue";
import type { AgentDetail } from "../../../lib/agents";
import { hiddenParents, parentChoices, parentResources } from "../../../lib/agents/relationships";
import { scrollerOf } from "../scene-context";
import { immediateSaveLabel, sameIds, useP14Parents } from "./P14Parents";
import { useP17DeleteState } from "./P17Delete";
import P14ChildAgents from "./P14ChildAgents.vue";

const props = defineProps<{ detail: AgentDetail; editing: boolean }>();
const { scene, stateFor, choose, undo, retry, read, agents } = useP14Parents(), workspace = scene.workspace;
const state = computed(() => stateFor(props.detail.id));
/** True once the user has acted inside this section during this visit. Only then is a message brought into view: the read made when Edit begins, and its failure, must not move the page. */
const acted = ref(false);
const id = useId(), noticeElement = ref<HTMLElement | null>(null), group = ref<HTMLElement | null>(null), sectionElement = ref<HTMLElement | null>(null);
const search = ref<HTMLInputElement | null>(null);
const pickerOpen = ref(false);

const selected = computed(() => workspace.selected.value?.id === props.detail.id ? workspace.selected.value : null);
const isMain = computed(() => selected.value?.kind === "main");
const live = computed(() => scene.repository.value.mode === "live");
/** May change this agent's parents at all: a specialist of this workspace, with live data. */
const permitted = computed(() => live.value && !isMain.value && workspace.canEdit.value);

// Every detail read (and every save's confirming read) is a new `detail`: take the parents it read.
// The repository's cached config is that read. A write in flight keeps its own view until it settles.
watch(() => props.detail, detail => {
  const current = stateFor(detail.id), config = live.value ? scene.repository.value.cachedAgentConfig(detail.id) : null;
  // A "saved" line is about this page's last change. A read this page's write did not cause, or
  // coming back to the agent, makes it old news; its Undo would be about a set that may have moved on.
  if (current.notice?.kind === "saved") current.notice = null;
  if (!config || !("parent_ids" in config) || current.pending) return;
  // A detail read that began before this page's own write was confirmed can arrive after it, with
  // the older set. When the two disagree the page does not guess: it reads the parents again.
  if (current.wrote && current.confirmed && !sameIds(config.parent_ids, current.confirmed)) { void read(detail.id);return; }
  current.confirmed = [...config.parent_ids];
  // That read is the reconciliation an unconfirmed write was waiting for.
  if (current.notice?.kind === "unconfirmed") current.notice = null;
}, { immediate: true });
// Edit begins: a complete set is sent only from a set that was just read, so the parents are read
// again. Edit ends: a refusal is over (its Try again needs Edit). A saved line stays, without an
// action, and a write whose outcome is unknown stays until a read settles it.
watch([() => props.editing, permitted, () => props.detail.id], ([editing, allowed], previous) => {
  const current = state.value, was = Boolean(previous?.[0] && previous[1] && previous[2] === props.detail.id);
  if (editing && allowed) {
    if (was) return;
    // A saved line from an earlier Edit would get its Undo back here, about a set that may have moved on.
    if (current.notice?.kind === "saved") current.notice = null;
    acted.value = false;
    if (!current.pending) void read(props.detail.id, { show: true });
    return;
  }
  if (current.notice && current.notice.kind !== "unconfirmed" && current.notice.kind !== "saved") current.notice = null;
  if (current.read !== "ready" && !current.pending) current.read = "ready";
}, { immediate: true });

// A held message is about the agent's unsettled delete (P17). Once that is settled it has nothing left to say.
const deletes = useP17DeleteState();
watch(() => deletes.value.notices[props.detail.id]?.kind === "unconfirmed", unsettled => { if (!unsettled && state.value.notice?.kind === "held") state.value.notice = null; }, { immediate: true });

const editable = computed(() => props.editing && permitted.value && state.value.confirmed !== null);
const savedIds = computed(() => (state.value.confirmed ?? []).filter(id => id !== props.detail.id));
const canChange = computed(() => editable.value && state.value.read === "ready" && state.value.notice?.kind !== "unconfirmed" && !workspace.busy.value);
const resources = computed(() => parentResources(agents.value, props.detail.id, savedIds.value, state.value.blocked));
const savedOptions = computed(() => {
  if (editable.value) return resources.value.filter(item => savedIds.value.includes(item.id)).map(item => ({ value: item.id, label: item.label }));
  if (!state.value.confirmed) return props.detail.parents.map((label, index) => ({ value: `saved:${index}`, label }));
  const known = parentChoices(agents.value, props.detail.id, savedIds.value).filter(item => savedIds.value.includes(item.id))
    .map(item => ({ value: item.id, label: item.name }));
  const hidden = hiddenParents(agents.value, props.detail.id, savedIds.value).length;
  if (hidden) known.push({ value: "hidden", label: `${hidden} ${hidden === 1 ? "agent" : "agents"} not shown in this workspace` });
  return known;
});
const options = computed(() => {
  if (!editable.value) {
    const disabledReason = permitted.value ? "Edit the agent to change its parents" : "Parent agents can’t be changed here";
    return savedOptions.value.map(option => ({ ...option, disabled: true, disabledReason }));
  }
  return resources.value.map(item => {
    const reason = state.value.pending ? "Saving parent agents"
      : !savedIds.value.includes(item.id) ? item.unavailableReason : undefined;
    return { value: item.id, label: item.label, description: item.description, ...(reason ? { disabled: true, disabledReason: reason } : {}) };
  });
});
watch([editable, () => props.detail.id], () => { pickerOpen.value = false; });

const inView = (element: HTMLElement) => {
  const box = element.getBoundingClientRect();
  const viewport = scrollerOf(element)?.getBoundingClientRect();
  return box.top >= Math.max(0, viewport?.top ?? 0) && box.bottom <= Math.min(window.innerHeight, viewport?.bottom ?? window.innerHeight);
};
const noticeAction = () => noticeElement.value?.querySelector<HTMLButtonElement>("acorn-inline-alert button:not(:disabled)");

async function change(event: CustomEvent<ComboboxChangeDetail>) {
  const { reason, changed, state: proposal } = event.detail;
  if (reason !== "select" || !changed.includes("value")) return;
  event.preventDefault();
  if (!canChange.value || state.value.pending || !Array.isArray(proposal.value)) return;
  const allowed = new Set(options.value.filter(option => !option.disabled).map(option => option.value));
  const next = proposal.value.map(item => item.value).filter(value => allowed.has(value));
  const source = document.activeElement;
  const chip = source instanceof HTMLButtonElement && source.matches("[data-acorn-combobox-chip]") && group.value?.contains(source);
  const fromPicker = pickerOpen.value;
  acted.value = true;
  await choose(props.detail.id, next);
  await nextTick();
  requestAnimationFrame(() => {
    const active = document.activeElement;
    if (active !== source && active !== document.body && !group.value?.contains(active)) return;
    if (failed.value) {
      const action = noticeAction();
      if (fromPicker) (action ?? group.value)?.focus({ preventScroll: true });
      else if (chip && source.isConnected && inView(source)) source.focus({ preventScroll: true });
      else action?.focus({ preventScroll: true });
      return;
    }
    if (chip) search.value?.focus({ preventScroll: true });
  });
}

async function act(run: () => unknown) {
  acted.value = true;
  await run();
  await nextTick();
  if (document.activeElement !== document.body && document.activeElement !== null) return;
  (noticeElement.value?.querySelector<HTMLButtonElement>("button:not(:disabled)") ?? search.value)?.focus({ preventScroll: true });
}
// The message is under the list, so the control that was pressed stays where it is. With many
// parents it can be below the fold: it is brought into view without moving more than needed.
const noticeKey = computed(() => state.value.pending ? "saving" : state.value.read === "loading" ? "loading" : state.value.notice?.text ?? "");
watch(noticeKey, async key => { if (!key || !acted.value) return;await nextTick();noticeElement.value?.scrollIntoView({ block: "nearest" }); });
const failed = computed(() => state.value.notice && state.value.notice.kind !== "saved" ? state.value.notice : null);
const saving = computed(() => state.value.pending && !pickerOpen.value);
const loading = computed(() => editable.value && !state.value.pending && state.value.read === "loading");

// Cancel pressed here: the host's message that parent agents were already saved is at the top of the
// page, which can be far above this section. When the notice names this scene's save, the page goes
// back to it, as it does for a save message.
watch(() => workspace.cancelNotice.value, async notice => {
  if (!notice?.saved?.some(label => label === immediateSaveLabel || label === "Child agents") || !sectionElement.value) return;
  await nextTick();
  scrollerOf(sectionElement.value)?.scrollTo({ top: 0 });
});
</script>

<template>
  <section ref="sectionElement" class="agent-config-extra-section" data-agent-relationships :aria-labelledby="`${id}-heading`">
    <SettingsSection variant="card" :heading-level="3" :heading-id="`${id}-heading`" title="Agent relationships">
      <div data-acorn-settings-rows>
      <div v-if="!isMain" ref="group" role="group" aria-label="Parent relationships" tabindex="-1"
        :data-p14-parent-edit="editable ? '' : undefined" :aria-describedby="noticeKey ? `${id}-notice` : undefined">
        <AcornFormField v-if="editable || savedOptions.length" layout="vertical" label="Parent agents">
          <AcornCombobox :key="editable ? 'edit' : 'view'" :multiple="true" selection-layout="wrap" data-acorn-combobox-align-chips data-lock-disabled-combobox-chips
            :selection-only="editable && !canChange" :options="options" :value="savedOptions" search="local"
            :status="state.pending ? 'loading' : 'ready'" :status-message="state.pending ? 'Saving parent agents…' : undefined"
            @combobox-change-request="change" @combobox-change="pickerOpen = $event.detail.state.open">
            <input ref="search" type="text" autocomplete="off" data-acorn-combobox-input aria-label="Parent agents" placeholder="Search parent agents">
          </AcornCombobox>
        </AcornFormField>
        <AcornInput v-else>
          <AcornFormField layout="vertical" label="Parent agents">
            <input type="text" readonly value="None">
          </AcornFormField>
        </AcornInput>
      </div>
      <!-- One message about the parents, directly under them: reading, saving, saved, or what went wrong. -->
      <div v-if="!isMain && (loading || saving || state.notice)" :id="`${id}-notice`" ref="noticeElement">
        <div v-if="loading" class="p14-note" data-p14-notice="loading">
          <AcornLoadingIndicator variant="spinner" />
          <AcornText size="sm" role="status"><p>Loading parent agents…</p></AcornText>
        </div>
        <div v-else-if="saving" class="p14-note" data-p14-notice="saving">
          <AcornLoadingIndicator variant="spinner" />
          <AcornText size="sm" role="status"><p>Saving parent agents…</p></AcornText>
        </div>
        <div v-else-if="state.notice?.kind === 'saved'" class="p14-note" data-p14-notice="saved">
          <AppIcon name="status.success" />
          <AcornText size="sm" role="status"><p>{{ state.notice.text }}</p></AcornText>
          <!-- Undo is a parent write, so it is offered only where parents can be changed: in Edit. -->
          <AcornButton v-if="canChange && state.notice.undo" variant="secondary" size="sm"><button type="button" data-p14-undo :disabled="state.pending" @click="act(() => undo(detail.id))">Undo</button></AcornButton>
        </div>
        <AcornInlineAlert v-else-if="failed && !state.pending" :key="`${failed.kind}:${failed.text}`" :tone="failed.kind === 'unconfirmed' ? 'warning' : 'critical'" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ failed.text }}</p></div>
          <div v-if="permitted && (failed.kind === 'unconfirmed' || failed.kind === 'unread' || (failed.retry && editable))" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm">
            <button v-if="failed.kind === 'unconfirmed'" type="button" :disabled="failed.busy" @click="act(() => read(detail.id))">Check saved parent agents</button>
            <button v-else-if="failed.kind === 'unread'" type="button" :disabled="state.read === 'loading'" @click="act(() => read(detail.id, { show: true }))">Retry reading parent agents</button>
            <button v-else type="button" :disabled="state.pending" @click="act(() => retry(detail.id))">Try again</button>
          </AcornButton></div>
        </AcornInlineAlert>
      </div>
      <P14ChildAgents :agent-id="detail.id" :editing="editing" />
      </div>
    </SettingsSection>
  </section>
</template>

<style scoped>
/* Arrangement only: a message is one row (mark, text, action) that wraps on a narrow page, and wraps on a narrow page. */
.p14-note { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); min-inline-size: 0; }
</style>
