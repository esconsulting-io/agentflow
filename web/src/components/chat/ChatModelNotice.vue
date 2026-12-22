<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { AcornBox, AcornButton, AcornInlineAlert } from '@esconsulting-io/acorn-ui-vue';
import type { ModelAccessRepository } from '../../lib/model-access-repository';

const props = defineProps<{ repository: ModelAccessRepository; href: string }>();
const emit = defineEmits<{ navigate: [event: MouseEvent] }>();
const missing = ref(false);
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());
props.repository.hostAndSnapshot?.(lifetime.signal).then(({ config }) => { missing.value = config?.available_chat_models.length === 0; }, () => {});
</script>

<template>
  <AcornBox v-if="missing" inset="sm">
    <AcornInlineAlert tone="warning">
      <div data-acorn-inline-alert-message><p><strong>No chat model is available.</strong> Add a provider key or enable a model to start chatting.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton variant="secondary"><a :href="href" @click="emit('navigate', $event)">Open Model Access</a></AcornButton></div>
    </AcornInlineAlert>
  </AcornBox>
</template>
