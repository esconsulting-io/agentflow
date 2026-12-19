<script setup lang="ts">
import { computed, useId } from "vue";
import { AcornCombobox, AcornFormField, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { ComboboxChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import RecordIcon from "../RecordIcon.vue";
import { recordIconSource, type RecordIconFields } from "../../lib/record-icons";

const props = defineProps<{
  label: string;
  modelValue: string | null;
  choices: readonly ({ id: string; name: string; agentId?: string } & RecordIconFields)[];
  disabled?: boolean;
  initialFocus?: boolean;
}>();
const emit = defineEmits<{ 'update:modelValue': [value: string] }>();
const selectionId = useId();
const options = computed(() => props.choices.map(choice => ({
  value: choice.id,
  label: choice.name,
  icon: choice.agentId ? recordIconSource(choice) : undefined,
})));
const selectedRecord = computed(() => props.choices.find(choice => choice.id === props.modelValue));
const selected = computed(() => options.value.find(option => option.value === props.modelValue) ?? null);

function choose(event: CustomEvent<ComboboxChangeDetail>) {
  const choice = event.detail.state.value;
  if (props.disabled || event.detail.reason !== "select" || !choice || !("value" in choice)) return;
  emit("update:modelValue", choice.value);
}
</script>

<template>
  <AcornFormField :label="label">
    <AcornCombobox :class="{ 'agent-field-with-actions': $slots.actions }" :options="options" :value="selected"
      search="none" @combobox-change-request="choose">
      <AcornStack class="agent-field-controls" direction="inline">
        <button type="button" class="agent-field-picker" data-acorn-combobox-control :aria-label="label" :aria-describedby="selectionId"
          :disabled="disabled" :data-acorn-item-initial-focus="initialFocus || undefined">
          <RecordIcon v-show="selected?.icon" :record="selectedRecord" data-acorn-button-icon="start" />
          <span :id="selectionId">{{ selected?.label ?? 'Choose an agent' }}</span>
        </button>
        <slot name="actions" />
      </AcornStack>
      <input type="text" autocomplete="off" data-acorn-combobox-input :aria-label="label" :disabled="disabled">
    </AcornCombobox>
  </AcornFormField>
</template>

<style scoped>
.agent-field-with-actions {
  inline-size: 100%;
}

.agent-field-controls {
  align-items: center;
  --acorn-stack-gap: var(--acorn-space-sm);
}

.agent-field-with-actions .agent-field-picker {
  flex-shrink: 0;
  inline-size: max-content;
}
</style>
