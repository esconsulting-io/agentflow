<script setup lang="ts">
import { ref } from "vue";
import { AcornFormField, AcornSelect } from "@esconsulting-io/acorn-ui-vue";
defineProps<{ label: string; choices: { value: string; label: string; disabled?: boolean }[]; disabled?: boolean; helpText?: string }>();
const value = defineModel<string>({ required: true });
const control = ref<HTMLSelectElement | null>(null);
defineExpose({ focus: () => control.value?.parentElement?.querySelector<HTMLElement>("[data-acorn-select-trigger]")?.focus() });
</script>
<template>
  <AcornFormField :label="label" :help-text="helpText">
    <AcornSelect :value="value || null" @select-change-request="value = $event.detail.value ?? ''">
      <select ref="control" data-acorn-select-control :disabled="disabled">
        <option v-for="choice in choices" :key="choice.value" :value="choice.value" :disabled="choice.disabled">{{ choice.label }}</option>
      </select>
    </AcornSelect>
  </AcornFormField>
</template>
