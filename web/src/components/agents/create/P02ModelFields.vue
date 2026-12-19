<script setup lang="ts">
import { computed } from "vue";
import type { ModelInfo } from "../../../lib/responses/models.ts";
import { AcornButton, AcornInlineAlert, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { ModelPickerOption } from "@esconsulting-io/acorn-ui-vue";
import AgentModelPicker from "../AgentModelPicker.vue";
import ReadOnlyModelField from "../ReadOnlyModelField.vue";
import { reasoningEfforts, type ModelDraft } from "../../../lib/agents/config";
import { reasoningChoiceLabel } from "../../../lib/agents/reasoning";
import { executable } from "../../../lib/agents/create";
import { useAgentScene } from "../scene-context";
import { useModelRead } from "./P02Models";
import { formatModelName } from "../../../lib/model-display";

const props = defineProps<{
  value: ModelDraft;
  savedReasoning: string;
  editing: boolean;
  disabled: boolean;
  error?: string;
  requestChange: (draft: ModelDraft) => boolean;
}>();
const scene = useAgentScene();
const { store, load } = useModelRead(scene);
if (store.value.status === "idle") void load();

const models = computed(() => store.value.items);
const chosen = computed(() => models.value.find(model => model.id === props.value.model));
const status = computed(() => store.value.status === "error" ? "error" as const : store.value.status === "ready" ? "ready" as const : "loading" as const);
/** The catalogue loaded and nothing in it can run here: Default has nothing to resolve to. */
const noneCanRun = computed(() => status.value === "ready" && !models.value.some(executable));
const showModel = computed(() => Boolean(props.value.model && (chosen.value || status.value === "ready")));
const reason = (model: ModelInfo) => model.available === false ? model.availability_reason || "Not available in this workspace" : model.provider_access_reason || "The provider can’t be reached from this workspace";
const options = computed<ModelPickerOption[]>(() => [
  // Default is offered only while a model exists for it to become.
  ...(noneCanRun.value ? [] : [{ value: "", label: "Default", optionLabel: "Default (first available workspace model)" }]),
  ...models.value.map(model => ({
    value: model.id, model: model.id, label: model.name || model.id, provider: model.provider ?? undefined,
    ...(executable(model) ? {} : { disabledReason: reason(model), disabled: true }),
  })),
  // A saved model the catalogue no longer lists stays visible, and is never swapped for another.
  ...(props.value.model && status.value === "ready" && !chosen.value ? [{ value: props.value.model, model: props.value.model, label: props.value.model, disabledReason: "No longer in the model catalogue", disabled: true }] : []),
]);
const modelLabel = computed(() => {
  if (!props.value.model) return noneCanRun.value ? "No model available" : "Default";
  if (showModel.value) return chosen.value?.name || props.value.model;
  return status.value === "error" ? "Current model (name unavailable)" : "Loading models…";
});

const efforts = computed(() => [...new Set(["", ...reasoningEfforts, props.value.reasoning, props.savedReasoning])]
  .map(value => ({ value, label: reasoningChoiceLabel(value) })));
const pickerModels = computed(() => options.value.some(option => option.value === props.value.model)
  ? options.value : [...options.value, { value: props.value.model, label: modelLabel.value, disabled: true }]);
const savedLabel = computed(() => {
  const model = showModel.value ? formatModelName(props.value.model, modelLabel.value) : modelLabel.value;
  return `${model} · ${reasoningChoiceLabel(props.value.reasoning)} reasoning`;
});
</script>

<template>
  <AcornStack>
    <ReadOnlyModelField v-if="!editing" label="Model and reasoning" :model-label="savedLabel" />
    <AgentModelPicker v-else :models="pickerModels" :model="value.model" :efforts="efforts" :reasoning="value.reasoning"
      :loading-message="status === 'loading' ? 'Loading models…' : ''"
      :error="status === 'error' || noneCanRun ? undefined : error" :disabled="disabled"
      :request-change="requestChange" />
    <AcornInlineAlert v-if="editing && noneCanRun" tone="warning">
      <div data-acorn-inline-alert-message><p>No model can run in this workspace yet, so model and reasoning changes can’t be saved. Ask a workspace admin to enable a model.</p></div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="editing && store.status === 'error'" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>Models couldn’t be loaded. The current model is kept.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="disabled" @click="load">Retry loading models</button></AcornButton></div>
    </AcornInlineAlert>
  </AcornStack>
</template>
