<script setup lang="ts">
import { computed, reactive, ref, shallowRef, useId, useTemplateRef, watch } from "vue";
import { acceptSynchronousRequest, AcornButton, AcornFormField, AcornSelect, AcornStack, AcornTooltip } from "@esconsulting-io/acorn-ui-vue";
import type { AcornSelectRef, SelectChangeRequestDetail } from "@esconsulting-io/acorn-ui-vue";
import type { AgentRuntimeOverrides } from "../../lib/responses/agents.ts";
import { AcornHeading } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import ExperimentAgentField from "./ExperimentAgentField.vue";
import ExperimentRunItems from "./ExperimentRunItems.vue";
import ExperimentRunSettings from "./ExperimentRunSettings.vue";
import ExperimentRunSettingsDialog from "./ExperimentRunSettingsDialog.vue";
import { maxExperimentCandidates, type ExperimentCandidate, type ExperimentKind, type ExperimentSetupRun, type ExperimentsRepository } from "../../lib/experiments";
import { runModelDescription } from "../../lib/experiment-settings";

const props = defineProps<{
  kind: ExperimentKind;
  candidates: ExperimentCandidate[];
  repository: ExperimentsRepository;
  disabled: boolean;
}>();
const emit = defineEmits<{ change: [runs: ExperimentSetupRun[] | null] }>();
const baselineHeading = useId();
const baselineId = ref(props.candidates[0]?.id ?? "");
const baselineOverrides = shallowRef<AgentRuntimeOverrides | null>();
type Run = { id: string; candidateId: string; overrides?: AgentRuntimeOverrides | null };
const drafts = reactive<Record<ExperimentKind, Run[]>>({ agents: [], configurations: [newRun()], consistency: [] });
const comparisons = computed({
  get: () => drafts[props.kind],
  set: runs => { drafts[props.kind] = runs; },
});
const edit = ref<Run | null>(null);
const editValid = ref(false);
const editOverrides = shallowRef<AgentRuntimeOverrides | null>(null);
const adding = ref(false);
const repetitions = ref<string | null>("3");
const runsSelect = useTemplateRef<AcornSelectRef>("runsSelect");
const pickRuns = (event: CustomEvent<SelectChangeRequestDetail>) => acceptSynchronousRequest({
  name: "select-change-request", event, element: runsSelect.value?.element, state: repetitions,
});
const configureId = ref<string | null>(null);
const returnFocus = shallowRef<HTMLElement | null>(null);

function candidate(id: string, overrides?: AgentRuntimeOverrides | null) {
  const entry = props.candidates.find(item => item.id === id);
  return entry && (overrides === undefined ? entry : { ...entry, overrides });
}
const baseline = computed(() => candidate(baselineId.value, baselineOverrides.value));
const baselineChoices = computed(() => props.candidates.filter(item => !comparisons.value.some(run => run.candidateId === item.id)));
const choices = computed(() => props.candidates.filter(item => item.id !== baselineId.value &&
  !comparisons.value.some(run => run.id !== edit.value?.id && run.candidateId === item.id)));
const runCandidate = (run: Run) => candidate(props.kind === "configurations" ? baselineId.value : run.candidateId, run.overrides);
const editCandidate = computed(() => edit.value && runCandidate(edit.value));
const rows = computed(() => comparisons.value.map((run, index) => {
  const entry = runCandidate(run);
  const label = entry ? `Run ${index + 2} · ${entry.name}` : "New comparison run";
  return { id: run.id, label, description: entry && runModelDescription(entry), settingsLabel: entry && `Configure Run ${index + 2}` };
}));
const mayAdd = computed(() => props.kind !== "consistency" && comparisons.value.length < maxExperimentCandidates - 1 &&
  (props.kind === "configurations" || choices.value.length > 0));
const configured = computed(() => {
  if (configureId.value === "baseline") return baseline.value ?? null;
  const run = comparisons.value.find(item => item.id === configureId.value);
  return run ? runCandidate(run) ?? null : null;
});

function newRun(): Run {
  return { id: crypto.randomUUID(), candidateId: "" };
}
function chooseBaseline(id: string) {
  if (baselineId.value === id) return;
  baselineId.value = id;
  baselineOverrides.value = undefined;
  drafts.agents = drafts.agents.filter(run => run.candidateId !== id);
  drafts.configurations = drafts.configurations.map(run => ({ ...run, overrides: undefined }));
}
function add() {
  const run = newRun();
  comparisons.value.push(run);
  startEdit(run.id);
  adding.value = true;
}
function startEdit(id: string) {
  const run = comparisons.value.find(item => item.id === id);
  if (!run) return;
  adding.value = false;
  edit.value = { ...run };
  editOverrides.value = null;
  editValid.value = !props.repository.listModels;
}
function pickAgent(id: string) {
  if (edit.value && edit.value.candidateId !== id) {
    edit.value.candidateId = id;
    edit.value.overrides = undefined;
    editOverrides.value = null;
    editValid.value = !props.repository.listModels;
  }
}
function apply(id: string) {
  const index = comparisons.value.findIndex(run => run.id === id);
  if (index < 0 || !edit.value || !editCandidate.value || !editValid.value) return;
  if (props.repository.listModels && (editOverrides.value || editCandidate.value.overrides)) {
    edit.value.overrides = editOverrides.value;
  }
  comparisons.value[index] = edit.value;
  edit.value = null;
}
function remove(id: string) {
  comparisons.value = comparisons.value.filter(run => run.id !== id);
}
function cancel(id: string) {
  if (adding.value) remove(id);
  edit.value = null;
}
function openSettings(id: string, opener: HTMLElement) {
  returnFocus.value = opener;
  configureId.value = id;
}
function saveSettings(overrides: AgentRuntimeOverrides | null) {
  if (configureId.value === "baseline") baselineOverrides.value = overrides;
  else {
    const run = comparisons.value.find(item => item.id === configureId.value);
    if (run) run.overrides = overrides;
  }
  configureId.value = null;
}
watch(() => props.kind, (_, previous) => {
  if (adding.value && edit.value) drafts[previous] = drafts[previous].filter(run => run.id !== edit.value?.id);
  edit.value = null;
});
watch(() => {
  const first = props.candidates.find(item => item.id === baselineId.value);
  if (!first || edit.value || configureId.value) return null;
  const firstRun = { candidate: first, overrides: baselineOverrides.value };
  if (props.kind === "consistency") return Array.from({ length: Number(repetitions.value) }, () => firstRun);
  if (props.kind === "configurations" && !comparisons.value.length) return null;
  return [firstRun, ...comparisons.value.flatMap(run => {
    const entry = runCandidate(run);
    return entry ? [{ candidate: entry, overrides: run.overrides }] : [];
  })];
}, runs => emit("change", runs), { immediate: true, flush: "sync" });
</script>

<template>
  <AcornStack gap="--acorn-space-xl">
    <section :aria-labelledby="baselineHeading">
      <AcornStack gap="--acorn-space-md">
        <AcornHeading size="lg"><h3 :id="baselineHeading">Agent configuration</h3></AcornHeading>
        <ExperimentAgentField :label="kind === 'agents' ? 'Baseline agent' : 'Agent'" :choices="kind === 'agents' ? baselineChoices : candidates"
          :model-value="baselineId" :disabled="disabled || !!edit" @update:model-value="chooseBaseline">
          <template #actions>
            <AcornTooltip v-if="baseline">
              <AcornButton variant="secondary" size="icon"><button type="button" :aria-label="`Configure ${baseline.name}`"
                aria-haspopup="dialog" :disabled="disabled || !!edit"
                @click="openSettings('baseline', $event.currentTarget as HTMLElement)">
                <AppIcon name="area.configuration" data-acorn-button-icon="start" />
              </button></AcornButton>
              <template #content><span>Run settings</span></template>
            </AcornTooltip>
          </template>
        </ExperimentAgentField>
        <AcornFormField v-if="kind === 'consistency'" label="Runs">
          <AcornSelect ref="runsSelect" :value="repetitions ?? '3'" controlled @select-change-request="pickRuns">
            <select data-acorn-select-control :disabled="disabled"><option value="2">2 runs</option><option value="3">3 runs</option></select>
          </AcornSelect>
        </AcornFormField>
      </AcornStack>
    </section>
    <ExperimentRunItems :items="rows"
      :comparison-title="kind === 'agents' ? 'Comparison agents' : kind === 'configurations' ? 'Comparison configurations' : undefined"
      editable :disabled="disabled"
      :editing-id="edit?.id" :apply-disabled="!editCandidate || !editValid"
      :apply-label="kind === 'agents' ? 'Apply agent' : 'Save configuration'"
      :add-label="mayAdd || edit ? (kind === 'agents' ? 'Add comparison agent' : 'Add configuration') : undefined"
      @add="add" @edit="startEdit" @apply="apply" @cancel="cancel" @remove="remove" @configure="openSettings">
      <template #editor>
        <ExperimentAgentField v-if="kind === 'agents'" label="Comparison agent" :choices="choices" :model-value="edit?.candidateId ?? null"
          initial-focus :disabled="disabled" @update:model-value="pickAgent" />
        <ExperimentRunSettings v-if="edit && editCandidate" :key="editCandidate.id" :candidate="editCandidate"
          :repository="repository" editable compact :busy="disabled" @change="(overrides, valid) => { editOverrides = overrides; editValid = valid; }" />
      </template>
    </ExperimentRunItems>
  </AcornStack>
  <ExperimentRunSettingsDialog :candidate="configured" :repository="repository" :return-focus="returnFocus"
    editable :can-save="!disabled" @close="configureId = null" @save="saveSettings" />
</template>
