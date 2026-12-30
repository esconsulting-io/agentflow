<script setup lang="ts">
import { computed, ref, useId, watchPostEffect } from "vue";
import { AcornModelPicker } from "@es-agentflow/acorn-ui-vue";
import type { AcornModelPickerRef, ModelPickerChoice, ModelPickerOption, ModelPickerSettingChangeRequestDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import type { ModelDraft } from "../../lib/agents/config";

const props = defineProps<{
  model: string;
  reasoning: string;
  models: readonly ModelPickerOption[];
  efforts: readonly ModelPickerChoice[];
  error?: string;
  loadingMessage?: string;
  disabled: boolean;
  requestChange: (draft: ModelDraft) => boolean;
}>();
const labelId = useId();
const errorId = useId();
const picker = ref<AcornModelPickerRef | null>(null);
const modelKey = (value: string) => `model:${value}`;
const effortKey = (value: string) => `effort:${value}`;
const selected = computed(() => props.models.find(choice => choice.value === props.model));
const options = computed(() => props.models.filter(choice => !choice.disabled).map(choice => ({ ...choice, value: modelKey(choice.value), model: choice.model ?? null })));
const efforts = computed(() => props.efforts.map(choice => ({ ...choice, value: effortKey(choice.value) })));

watchPostEffect(() => {
  const invalid = Boolean(props.error);
  const trigger = picker.value?.element?.querySelector("button[data-acorn-model-menu-trigger]");
  if (invalid) {
    trigger?.setAttribute("aria-invalid", "true");
    trigger?.setAttribute("aria-errormessage", errorId);
  } else {
    trigger?.removeAttribute("aria-invalid");
    trigger?.removeAttribute("aria-errormessage");
  }
});

function request(setting: "model" | "reasoningEffort", event: CustomEvent<ModelPickerSettingChangeRequestDetail>) {
  const value = event.detail.value;
  const element = picker.value?.element;
  const choice = setting === "model"
    ? props.models.find(option => modelKey(option.value) === value && !option.disabled)
    : props.efforts.find(option => effortKey(option.value) === value);
  if (event.defaultPrevented || props.disabled || !element || !value || !choice) {
    event.preventDefault();
    return;
  }

  const draft = {
    model: setting === "model" ? choice.value : props.model,
    reasoning: setting === "reasoningEffort" ? choice.value : props.reasoning,
  };
  if (!props.requestChange(draft)) {
    event.preventDefault();
    return;
  }
  element[setting === "model" ? "value" : setting] = value;
}
</script>

<template>
  <div class="model-settings-row" data-acorn-model-picker-presentation="menu" data-acorn-settings-action-row role="group" :aria-labelledby="labelId"
    :aria-describedby="error ? errorId : undefined">
    <div>
      <AcornText size="sm" weight="medium"><p :id="labelId">Model and reasoning</p></AcornText>
      <AcornText v-if="error" size="sm"><p :id="errorId">{{ error }}</p></AcornText>
    </div>
    <AcornModelPicker
      ref="picker"
      data-agent-model-picker
      :options="options"
      :value="selected?.disabled ? selected.label : modelKey(model)"
      :loading-message="loadingMessage ?? ''"
      :reasoning-effort-options="efforts"
      :reasoning-effort="effortKey(reasoning)"
      @model-picker-change-request="request('model', $event)"
      @model-picker-reasoning-effort-change-request="request('reasoningEffort', $event)"
    />
  </div>
</template>

<style scoped>
.model-settings-row > acorn-model-picker { min-inline-size: 0; }

@media (max-width: 600px) {
  .model-settings-row {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
