<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";
import { AcornButton, AcornCombobox, AcornFormField, AcornInlineAlert, AcornInput, AcornLoadingIndicator } from "@esconsulting-io/acorn-ui-vue";
import type { ComboboxChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import { DeleteUnsettledError } from "../../../lib/agents/delete";
import type { ChildAgent } from "../../../lib/agents/relationships";
import { parentRefusal } from "../../../lib/agents/relationships";
import { outcomeOf, WriteRejectedError } from "../../../lib/agents/write-outcome";
import { useAgentScene } from "../scene-context";

const props = defineProps<{ agentId: string; editing: boolean }>();
const scene = useAgentScene(), workspace = scene.workspace;
const region = ref<HTMLElement | null>(null);
const search = ref<HTMLInputElement | null>(null), alert = ref<HTMLElement | null>(null), check = ref<HTMLButtonElement | null>(null);
const children = ref<ChildAgent[]>([]);
const read = ref<"loading" | "ready" | "error">("loading");
const pickerOpen = ref(false);
let readRequest: AbortController | undefined;

type Change = { child: ChildAgent; assigned: boolean };
type WriteState = { pending: boolean; unknown?: Change; error?: string };
const writes = scene.state<Record<string, WriteState>>("p14.children", () => reactive({}));
const current = computed(() => writes.value[props.agentId] ??= { pending: false });
const candidates = computed(() => {
  const parent = workspace.selected.value;
  if (!parent || parent.id !== props.agentId || parent.kind === "system") return [];
  return (workspace.catalog.value?.agents ?? []).filter(agent => agent.id !== props.agentId && agent.kind === "specialist" && agent.editable);
});
const editable = computed(() => props.editing && workspace.canEdit.value && read.value === "ready" && candidates.value.length > 0);
const savedOptions = computed(() => children.value.map(child => ({ value: child.id, label: child.name })));
const childOptions = computed(() => {
  if (!editable.value) {
    const disabledReason = workspace.canEdit.value && candidates.value.length
      ? "Edit the agent to change its children" : "Child agents can’t be changed here";
    return savedOptions.value.map(option => ({ ...option, disabled: true, disabledReason }));
  }
  const options = new Map(children.value.map(child => [child.id, child]));
  for (const child of candidates.value) options.set(child.id, child);
  return [...options.values()].map(child => {
    const reason = current.value.unknown ? "Check the previous change first"
      : !candidates.value.some(candidate => candidate.id === child.id) ? "This agent can’t be changed in this scope" : undefined;
    return { value: child.id, label: child.name, ...(reason ? { disabled: true, disabledReason: reason } : {}) };
  });
});
const pendingMessage = computed(() => current.value.unknown ? "Checking saved child agents…" : "Saving child agents…");

function focusChildField() {
  (search.value ?? region.value?.querySelector<HTMLElement>("button, input[readonly]"))?.focus({ preventScroll: true });
}

async function load(restoreFocus = false) {
  readRequest?.abort();
  const request = readRequest = new AbortController();
  read.value = "loading";
  pickerOpen.value = false;
  try {
    const saved = await scene.repository.value.readChildAgentAssignments(props.agentId, request.signal);
    if (request.signal.aborted) return;
    children.value = saved;
    read.value = "ready";
  } catch {
    if (request.signal.aborted) return;
    read.value = "error";
  }
  await nextTick();
  if (restoreFocus && !request.signal.aborted && document.activeElement === region.value) focusChildField();
}

function retry(event: MouseEvent) {
  const restoreFocus = document.activeElement === event.currentTarget;
  if (restoreFocus) region.value?.focus({ preventScroll: true });
  void load(restoreFocus);
}

function updateSelection(child: ChildAgent, assigned: boolean) {
  const remaining = children.value.filter(saved => saved.id !== child.id);
  children.value = assigned ? [...remaining, child] : remaining;
}

async function save(change: Change) {
  const agentId = props.agentId, state = current.value, repository = scene.repository.value;
  const { child, assigned } = change;
  const source = document.activeElement;
  const fromChip = !assigned && Boolean(source?.matches("[data-acorn-combobox-chip]") && region.value?.contains(source));
  const chipFocusLost = () => fromChip && (document.activeElement === source || document.activeElement === document.body);
  state.pending = true;
  state.error = undefined;
  const outcome = await outcomeOf(() => repository.setChildAssignment(agentId, child.id, assigned));
  state.pending = false;
  if (repository !== scene.repository.value || agentId !== props.agentId) return;
  if (outcome.status === "confirmed") {
    updateSelection(child, outcome.value);
    scene.noteImmediateSave("Child agents");
    await nextTick();
    if (chipFocusLost()) focusChildField();
    return;
  }
  const action = assigned ? `add ${child.name} as a child agent` : `remove ${child.name} as a child agent`;
  if (outcome.status === "unconfirmed") {
    if (typeof outcome.observed === "boolean") {
      updateSelection(child, outcome.observed);
      state.error = `Couldn’t ${action}. The picker shows the saved relationships.`;
    } else {
      state.unknown = change;
      state.error = `The request to ${action} may have been saved.`;
    }
  } else {
    const reason = parentRefusal(outcome.error, () => undefined, assigned ? [agentId] : []);
    const error = outcome.error;
    const message = reason ?? (error instanceof WriteRejectedError || error instanceof DeleteUnsettledError
      ? error.message : "The relationship wasn’t changed. Try again.");
    state.error = `Couldn’t ${action}. ${message}`;
  }
  await nextTick();
  if (document.activeElement === search.value || chipFocusLost()) (check.value ?? alert.value)?.focus({ preventScroll: true });
}

function requestChange(event: CustomEvent<ComboboxChangeDetail>) {
  if (event.detail.reason !== "select" || !event.detail.changed.includes("value")) return;
  event.preventDefault();
  const selection = event.detail.state.value;
  if (!editable.value || !Array.isArray(selection) || current.value.pending || current.value.unknown || workspace.busy.value) return;
  const changed = childOptions.value.filter(option => selection.some(item => item.value === option.value) !== children.value.some(child => child.id === option.value));
  if (changed.length !== 1 || changed[0].disabled) return;
  const option = changed[0];
  void save({ child: { id: option.value, name: option.label }, assigned: selection.some(item => item.value === option.value) });
}

async function checkSaved() {
  const state = current.value, pending = state.unknown;
  if (!pending || state.pending) return;
  const agentId = props.agentId, repository = scene.repository.value;
  const restoreFocus = document.activeElement === check.value;
  if (restoreFocus) region.value?.focus({ preventScroll: true });
  state.pending = true;
  try {
    const assigned = await repository.readChildAssignment(agentId, pending.child.id, new AbortController().signal);
    if (repository !== scene.repository.value || agentId !== props.agentId) return;
    updateSelection(pending.child, assigned);
    state.unknown = undefined;
    state.error = assigned === pending.assigned ? undefined : "The child agent change wasn’t saved. The picker shows the saved relationships.";
    if (assigned === pending.assigned) scene.noteImmediateSave("Child agents");
  } catch {
    state.error = "Couldn’t check the saved child agents. The change may have been saved.";
  } finally {
    state.pending = false;
    await nextTick();
    if (restoreFocus && document.activeElement === region.value) {
      if (check.value) check.value.focus({ preventScroll: true });
      else focusChildField();
    }
  }
}

watch([() => props.agentId, scene.repository], () => void load(), { immediate: true });
watch(editable, () => { pickerOpen.value = false; });
const removeGuard = workspace.registerLeaveGuard({
  label: "Child agents",
  blocks: () => false,
  isBusy: () => current.value.pending,
  discard: () => {},
});
onBeforeUnmount(() => {
  readRequest?.abort();
  removeGuard();
});
</script>

<template>
  <div ref="region" role="group" aria-label="Child agents" tabindex="-1">
    <AcornFormField v-if="read === 'ready' && (editable || children.length)" layout="vertical" label="Child agents">
      <AcornCombobox :key="editable ? 'edit' : 'view'" :multiple="true" selection-layout="wrap" data-acorn-combobox-align-chips data-lock-disabled-combobox-chips :options="childOptions"
        :value="savedOptions" :status="current.pending ? 'loading' : 'ready'"
        :status-message="current.pending ? pendingMessage : undefined"
        search="local" @combobox-change-request="requestChange" @combobox-change="pickerOpen = $event.detail.state.open">
        <input ref="search" type="text" autocomplete="off" data-acorn-combobox-input aria-label="Child agents" placeholder="Search child agents">
      </AcornCombobox>
    </AcornFormField>
    <AcornInput v-else-if="read === 'ready'">
      <AcornFormField layout="vertical" label="Child agents">
        <input type="text" readonly value="None">
      </AcornFormField>
    </AcornInput>
    <AcornInlineAlert v-else-if="read === 'error'" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>Couldn’t load child agents.</p></div>
      <div data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm"><button type="button" @click="retry">Retry child agents</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <div v-else class="child-loading" role="status">
      <AcornLoadingIndicator variant="spinner" />
      <AcornText size="sm"><p>Loading child agents…</p></AcornText>
    </div>
    <AcornText v-if="current.pending && !pickerOpen" size="sm" role="status"><p>{{ pendingMessage }}</p></AcornText>
    <div v-if="current.error" ref="alert" tabindex="-1">
      <AcornInlineAlert :key="current.error" :tone="current.unknown ? 'warning' : 'critical'" announcement="assertive">
        <div data-acorn-inline-alert-message><p>{{ current.error }}</p></div>
        <div v-if="current.unknown" data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm">
            <button ref="check" type="button" :disabled="current.pending" @click="checkSaved">Check saved child agents</button>
          </AcornButton>
        </div>
      </AcornInlineAlert>
    </div>
  </div>
</template>

<style scoped>
.child-loading { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
</style>
