<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import type { ModelInfo } from "../../lib/responses/models.ts";
import type { AgentRuntimeOverrides } from "../../lib/responses/agents.ts";
import { AcornButton, AcornFormField, AcornInformationList, AcornInput, AcornModelChip, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import { reasoningEfforts, samplingDraft, samplingFields, samplingUpdate, supportedEfforts } from "../../lib/agents/config";
import { executable } from "../../lib/agents/create";
import type { ExperimentCandidate, ExperimentCandidateDetails, ExperimentsRepository } from "../../lib/experiments";
import { experimentResourceKinds } from "../../lib/experiments";

import { reasoningChoice, reasoningChoiceLabel, reasoningFromChoice } from "../../lib/agents/reasoning";
import ModelReasoningPicker from "../ModelReasoningPicker.vue";
import { formatModelName, type ModelChoice } from "../../lib/model-display";
const props = defineProps<{ experimentId?: string; compact?: boolean; candidate: ExperimentCandidate; repository: ExperimentsRepository; editable: boolean; busy: boolean }>();
const emit = defineEmits<{ change: [overrides: AgentRuntimeOverrides | null, valid: boolean] }>();
const details = shallowRef<ExperimentCandidateDetails | null>(null);
const models = shallowRef<ModelInfo[] | null>(null);
const detailError = ref(false), modelsError = ref(false);
const model = ref(props.candidate.overrides?.model ?? "");
const defaultReasoning = "__default";
const savedReasoning = reasoningChoice(props.candidate.overrides?.reasoning);
const reasoning = ref(savedReasoning || defaultReasoning);
const selectedModel = computed({
  get: () => model.value || "__default",
  set: updateModel,
});
const fields = ref(samplingDraft(props.candidate.overrides ?? {}));
const baseline = samplingDraft(props.candidate.overrides ?? {});
const errors = ref("");
const resetToDefaults = ref(false);
const initialModel = computed(() => props.candidate.runtimeDefaults?.model || details.value?.runtime?.model || "");
const effective = computed(() => models.value?.find(item => item.id === (model.value || initialModel.value)));
const options = computed(() => models.value?.filter(executable) ?? []);
const efforts = computed(() => reasoningEfforts.filter(effort => supportedEfforts(effective.value).includes(effort)));
const reasoningChoices = computed(() => [
  ...(savedReasoning && reasoning.value === savedReasoning && !efforts.value.some(effort => effort === savedReasoning)
    ? [savedReasoning] : []),
  ...efforts.value,
]);
const reasoningOptions = computed(() => reasoningChoices.value.length ? [
  { value: defaultReasoning, label: model.value ? "Default" : "Agent default" },
  ...reasoningChoices.value.map(value => ({ value, label: reasoningChoiceLabel(value) })),
] : []);
const displayReasoning = computed(() => reasoningChoice(props.candidate.overrides?.reasoning ?? props.candidate.runtimeDefaults?.reasoning ?? details.value?.runtime?.reasoning));
const displayModelId = computed(() => model.value || initialModel.value);
const displayModel = computed(() => displayModelId.value ? formatModelName(displayModelId.value, effective.value?.name) : "Agent default");
const modelChoices = computed<ModelChoice[]>(() => [
  { value: "__default", label: "Agent default" },
  ...(model.value && !options.value.some(item => item.id === model.value)
    ? [{ value: model.value, model: model.value, label: model.value, disabled: true, disabledReason: "Unavailable" }]
    : []),
  ...options.value.map(item => ({ value: item.id, model: item.id, label: item.name || item.id, provider: item.provider ?? undefined })),
]);
const controller = new AbortController();

async function loadDetails() {
  const id = props.experimentId;
  if (!id || props.compact || !props.candidate.available || !props.repository.getCandidateDetails || props.repository.executionUnavailable) return;
  detailError.value = false;
  try { details.value = await props.repository.getCandidateDetails(id, props.candidate.id, controller.signal); }
  catch { if (!controller.signal.aborted) detailError.value = true; }
}
async function loadModels() {
  if (!props.repository.listModels || !props.editable) return;
  modelsError.value = false;
  try { models.value = await props.repository.listModels(controller.signal); }
  catch { if (!controller.signal.aborted) modelsError.value = true; }
}
function updateModel(value: string) {
  model.value = value === "__default" ? "" : value;
  for (const field of samplingFields) {
    if (!supported(field)) fields.value[field.key] = "";
  }
}
function reset() {
  resetToDefaults.value = true;
  model.value = "";
  reasoning.value = defaultReasoning;
  fields.value = samplingDraft({});
}
function supported(field: typeof samplingFields[number]) {
  return !field.sampling || !effective.value || effective.value.capabilities.supported_sampling_parameters.includes(field.wire);
}
watch([model, reasoning, fields, effective, resetToDefaults], () => {
  const original = resetToDefaults.value ? {} : props.candidate.overrides ?? {};
  const overrides: AgentRuntimeOverrides = Object.fromEntries(Object.entries(original).filter(([, value]) => value != null));
  try {
    if (model.value) overrides.model = model.value;
    else delete overrides.model;
    const selectedReasoning = reasoningFromChoice(reasoning.value === defaultReasoning ? "" : reasoning.value);
    if (selectedReasoning) overrides.reasoning = selectedReasoning;
    else delete overrides.reasoning;
    const changed = samplingUpdate(fields.value, baseline, effective.value);
    for (const field of samplingFields) {
      if (!Object.hasOwn(changed, field.wire)) continue;
      if (changed[field.wire] === null) delete overrides[field.wire];
      else overrides[field.wire] = changed[field.wire];
    }
    errors.value = "";
    const valid = !model.value || model.value === original.model || options.value.some(item => item.id === model.value);
    emit("change", Object.keys(overrides).length ? overrides : null, valid);
  } catch (error) {
    errors.value = error instanceof Error ? error.message : "Check the run settings.";
    emit("change", null, false);
  }
}, { deep: true, immediate: true });
void loadDetails();
void loadModels();
onBeforeUnmount(() => controller.abort());
</script>

<template>
  <AcornStack>
    <AcornText v-if="!candidate.available"><p>This candidate is available in saved runs only.</p></AcornText>
    <AcornText v-else-if="repository.executionUnavailable" size="sm"><p>{{ repository.executionUnavailable }}</p></AcornText>
    <AcornText v-if="details?.description"><p>{{ details.description }}</p></AcornText>
    <AcornText v-if="detailError" role="alert" size="sm"><p>Couldn’t load agent details.</p></AcornText>
    <AcornButton v-if="detailError" variant="secondary" size="sm"><button type="button" @click="loadDetails">Retry agent details</button></AcornButton>
    <AcornText v-if="modelsError" role="alert" size="sm"><p>Couldn’t load available models.</p></AcornText>
    <AcornButton v-if="modelsError" variant="secondary" size="sm"><button type="button" @click="loadModels">Retry models</button></AcornButton>
    <ModelReasoningPicker v-if="editable && repository.listModels" v-model="selectedModel" v-model:reasoning="reasoning"
      label="Model and reasoning" :choices="modelChoices" :reasoning-choices="reasoningOptions"
      :default-reasoning="defaultReasoning" :disabled="!models || busy" />
    <template v-if="editable && !compact">
      <AcornInput v-for="field in samplingFields" :key="field.key">
        <AcornFormField :label="field.label" :help-text="supported(field) ? '' : 'Unavailable for this model'">
          <input v-model="fields[field.key]" type="text" :inputmode="field.integer ? 'numeric' : 'decimal'"
            :placeholder="String((model ? undefined : candidate.runtimeDefaults?.[field.wire]) ?? 'Agent default')" :disabled="busy || !supported(field)">
        </AcornFormField>
      </AcornInput>
      <AcornText v-if="errors" role="alert" size="sm"><p>{{ errors }}</p></AcornText>
      <AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="reset">Reset run settings</button></AcornButton>
    </template>
    <AcornInformationList v-if="details || !editable"><dl>
      <div v-if="!editable"><dt>Model</dt><dd><AcornModelChip v-if="displayModelId" :model="displayModelId" :label="displayModel" :provider="effective?.provider ?? undefined" overflow="wrap" /><span v-else>{{ displayModel }}</span></dd></div>
      <div v-if="!editable && displayReasoning"><dt>Reasoning effort</dt><dd>{{ reasoningChoiceLabel(displayReasoning) }}</dd></div>
      <template v-if="details">
        <div v-for="resource in experimentResourceKinds" :key="resource.id">
          <dt>{{ resource.label }}</dt>
          <dd class="lab-message-content">{{ details.resources[resource.id]?.map(item => item.name).join(', ') ||
            (details.resources[resource.id] ? 'None assigned' : 'Unavailable') }}</dd>
        </div>
      </template>
    </dl></AcornInformationList>
  </AcornStack>
</template>
