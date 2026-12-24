<script setup lang="ts">
import { computed, ref, useId } from 'vue';
import { AcornCombobox, AcornFormField, AcornModelChip, AcornModelPicker } from '@es-agentflow/acorn-ui-vue';
import type { FormControlSize, ModelPickerChangeRequestDetail, ModelPickerOption } from '@es-agentflow/acorn-ui-vue';
import type { ModelChoice } from '../lib/model-display';

type ModelIdentity = Pick<ModelChoice, 'label' | 'model' | 'provider'>;
const props = defineProps<{
  label: string;
  choices: readonly ModelChoice[];
  selection?: ModelIdentity;
  disabled?: boolean;
  helpText?: string;
  errorMessage?: string;
  omitSelectionDescription?: boolean;
  controlId?: string;
  size?: FormControlSize;
  layout?: "horizontal" | "vertical";
  triggerLabel?: string;
  searchLabel?: string;
  status?: 'ready' | 'loading' | 'error';
  statusMessage?: string;
  emptyMessage?: string;
  required?: boolean;
}>();
const value = defineModel<string>({ required: true });
const trigger = ref<HTMLButtonElement | null>(null);
defineExpose({ trigger });
const selectedId = useId();
const descriptionId = useId();
const key = (value: string) => `choice:${value}`;
const selected = computed(() => props.selection ?? props.choices.find(choice => choice.value === value.value));
const fieldLabel = computed(() => props.required ? `${props.label} (required)` : props.label);
const searchLabel = computed(() => props.searchLabel ?? `Search ${props.label.toLowerCase()} options`);
const options = computed<readonly ModelPickerOption[]>(() => props.choices.map(choice => ({
  ...choice,
  value: key(choice.value),
  model: choice.model || null,
  provider: choice.provider?.trim() || undefined,
})));

function choose(event: CustomEvent<ModelPickerChangeRequestDetail>) {
  const requested = event.detail.value;
  const choice = props.choices.find(choice => key(choice.value) === requested);
  if (event.defaultPrevented || props.disabled || !choice || choice.disabled) {
    event.preventDefault();
    return;
  }
  value.value = choice.value;
}
</script>

<template>
  <AcornFormField :layout="layout" :label="fieldLabel" :help-text="helpText" :error-message="errorMessage">
    <AcornModelPicker :options="options" :value="key(value)" show-unavailable-models @model-picker-change-request="choose">
      <AcornCombobox search="local" :size="size" :status="status" :status-message="statusMessage" :empty-message="emptyMessage">
        <button :id="controlId" ref="trigger" type="button" data-acorn-combobox-control :aria-label="triggerLabel ?? fieldLabel"
          :aria-describedby="[!omitSelectionDescription && selectedId, $slots.description && descriptionId].filter(Boolean).join(' ') || undefined"
          :aria-invalid="errorMessage ? 'true' : undefined" :disabled="disabled">
          <AcornModelChip v-if="selected?.model" :id="selectedId" :model="selected.model" :data-model-picker-fallback-label="selected.label" :provider="selected.provider" presentation="inline" />
          <span v-else :id="selectedId" data-model-selection-label>{{ selected?.label ?? 'Choose a model' }}</span>
        </button>
        <input type="text" autocomplete="off" data-acorn-combobox-input :aria-label="searchLabel" :aria-invalid="errorMessage ? 'true' : undefined" :disabled="disabled">
      </AcornCombobox>
      <div v-if="$slots.description" :id="descriptionId" class="picker-description">
        <slot name="description" />
      </div>
    </AcornModelPicker>
  </AcornFormField>
</template>

<style scoped>
.picker-description {
  margin-block-start: var(--acorn-space-xs);
  overflow-wrap: anywhere;
}
</style>
