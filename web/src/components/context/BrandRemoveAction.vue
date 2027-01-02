<script setup lang="ts">
import { AcornButton, AcornTooltip } from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';

defineProps<{ label: string; disabled: boolean }>();
defineEmits<{ remove: [source: HTMLButtonElement] }>();
</script>

<template>
  <AcornTooltip>
    <AcornButton variant="ghost" size="sm">
      <button
        type="button"
        :aria-label="label"
        :disabled="disabled"
        @click="$emit('remove', $event.currentTarget as HTMLButtonElement)"
      >
        <AppIcon name="action.remove" data-acorn-button-icon="start" />
      </button>
    </AcornButton>
    <template #content
      ><span>{{ label }}</span></template
    >
  </AcornTooltip>
</template>
