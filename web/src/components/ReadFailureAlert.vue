<script setup lang="ts">
import { ref, useId } from 'vue';
import { AcornButton, AcornInlineAlert } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from './AcornTypography';

defineProps<{ message: string; disabled?: boolean; actionLabel?: string; hideAction?: boolean }>();
const messageId = useId();
const action = ref<HTMLButtonElement | null>(null);
const emit = defineEmits<{ retry: [source: HTMLButtonElement] }>();
defineExpose({ focus: (options?: FocusOptions) => action.value?.focus(options) });
</script>

<template>
  <AcornInlineAlert tone="warning" announcement="assertive">
    <div data-acorn-inline-alert-message><AcornText size="sm"><p :id="messageId">{{ message }}</p></AcornText></div>
    <div v-if="!hideAction" data-acorn-inline-alert-actions>
      <AcornButton variant="secondary" size="sm">
        <button ref="action" type="button" :aria-describedby="messageId" :aria-disabled="disabled || undefined" @click="!disabled && emit('retry', $event.currentTarget as HTMLButtonElement)">{{ actionLabel ?? 'Try again' }}</button>
      </AcornButton>
    </div>
  </AcornInlineAlert>
</template>
