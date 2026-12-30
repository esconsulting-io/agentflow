<script setup lang="ts">
import { acceptSynchronousRequest, AcornFormField, AcornInlineAlert, AcornModelPicker } from "@es-agentflow/acorn-ui-vue";
import type { AcornModelPickerRef, ModelPickerChangeRequestDetail, ModelPickerSettingChangeRequestDetail } from "@es-agentflow/acorn-ui-vue";
import { computed, onMounted, ref, useId } from "vue";
import type { ModelChoice } from "../lib/model-display";

const props = defineProps<{
  choices: readonly ModelChoice[];
  reasoningChoices: readonly { value: string; label: string }[];
  label?: string;
  disabled?: boolean;
  defaultReasoning?: string;
  notice?: string;
}>();
const model = defineModel<string>({ required: true });
const reasoning = defineModel<string>("reasoning", { required: true });
const picker = ref<AcornModelPickerRef | null>(null);
const noticeId = useId();
const key = (value: string) => `choice:${value}`;
const choices = computed(() => props.choices.filter(choice => !choice.disabled).map(choice => {
  const needsReasoning = choice.value === model.value && props.reasoningChoices.length > 0 && !reasoning.value;
  return {
    ...choice,
    value: key(choice.value),
    model: choice.model ?? null,
    ...(needsReasoning ? { label: `${choice.label} · Choose reasoning`, optionLabel: choice.label } : {}),
  };
}));
const pickerValue = computed<string | null>({
  get: () => {
    const selected = props.choices.find(choice => choice.value === model.value);
    if (!selected) return null;
    return selected.disabled ? selected.label : key(selected.value);
  },
  set: value => { model.value = value?.slice("choice:".length) ?? ""; },
});

onMounted(() => {
  picker.value?.element?.querySelector("button[data-acorn-model-menu-trigger]")?.setAttribute("data-acorn-item-initial-focus", "");
});

function chooseModel(event: CustomEvent<ModelPickerChangeRequestDetail>) {
  const element = picker.value?.element;
  const value = event.detail.value;
  if (props.disabled || !element || !value || !choices.value.some(choice => choice.value === value && !choice.disabled)) {
    event.preventDefault();
    return;
  }
  const changed = pickerValue.value !== value;
  if (acceptSynchronousRequest({ name: "model-picker-change-request", event, element, state: pickerValue }) && changed) {
    reasoning.value = props.defaultReasoning ?? "";
    element.reasoningEffort = reasoning.value || null;
  }
}

function chooseReasoning(event: CustomEvent<ModelPickerSettingChangeRequestDetail>) {
  const element = picker.value?.element;
  const value = event.detail.value;
  if (props.disabled || !element || !value || !props.reasoningChoices.some(choice => choice.value === value)) {
    event.preventDefault();
    return;
  }
  acceptSynchronousRequest({
    name: "model-picker-reasoning-effort-change-request", event, element, state: reasoning, field: "reasoningEffort",
  });
}
</script>

<template>
  <fieldset data-acorn-model-picker-presentation="menu" data-acorn-fieldset :disabled="disabled" :aria-describedby="notice ? noticeId : undefined">
    <legend class="sr-only">{{ label ?? "Candidate model and reasoning" }}</legend>
    <AcornFormField :label="label ?? 'Model and reasoning'">
      <AcornModelPicker ref="picker" :options="choices" :value="pickerValue"
        :reasoning-effort-options="reasoningChoices" :reasoning-effort="reasoning || null"
        @model-picker-change-request="chooseModel" @model-picker-reasoning-effort-change-request="chooseReasoning" />
    </AcornFormField>
    <AcornInlineAlert v-if="notice" tone="warning">
      <p :id="noticeId" data-acorn-inline-alert-message>{{ notice }}</p>
    </AcornInlineAlert>
  </fieldset>
</template>
