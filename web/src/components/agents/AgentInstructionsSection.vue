<script setup lang="ts">
import { AcornText } from "../AcornTypography";
import SettingsSection from "../settings/SettingsSection.vue";
import { AcornTextArea } from "@esconsulting-io/acorn-ui-vue";
defineProps<{ modelValue: string; editing: boolean; busy: boolean; name: string; editable?: boolean }>();
defineEmits<{ "update:modelValue": [value: string] }>();
</script>
<template>
  <SettingsSection title="Agent instructions">
    <AcornText size="sm" tone="secondary"><p class="agent-help">Specific guidance for {{ name }}.</p></AcornText>
    <AcornText size="sm" tone="secondary" v-if="editable === false"><p class="agent-help">These instructions are read-only in this editor.</p></AcornText>
    <template v-if="editing">
      <label for="agent-instructions" class="sr-only">Agent instructions</label>
      <AcornTextArea><textarea id="agent-instructions" rows="12" :value="modelValue" :disabled="busy" @input="$emit('update:modelValue', ($event.target as HTMLTextAreaElement).value)"></textarea></AcornTextArea>
    </template>
    <AcornText size="sm" v-else-if="modelValue"><p class="agent-instruction-text">{{ modelValue }}</p></AcornText>
    <AcornText size="sm" tone="secondary" v-else><p class="agent-help">No agent instructions have been added.</p></AcornText>
  </SettingsSection>
</template>
