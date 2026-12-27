<script setup lang="ts">
import { ref } from 'vue';
import { AcornBadge, AcornInput } from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../components/AppIcon.vue';
import { splitRecipients, validRecipient } from './email-content';

defineProps<{ label: string }>();
const value = defineModel<string>({ required: true });
const pending = defineModel<string>('pending', { required: true });
const input = ref<HTMLInputElement>();
function commit(text = pending.value) {
  if (!text) return;
  value.value = [...new Set([...splitRecipients(value.value), ...splitRecipients(text)])].join(', ');
  pending.value = '';
}
function remove(index: number) {
  value.value = splitRecipients(value.value).filter((_, i) => i !== index).join(', ');
  input.value?.focus();
}
function keydown(event: KeyboardEvent) {
  if (event.isComposing) return;
  if (event.key === 'Backspace' && !pending.value && value.value) {
    event.preventDefault();
    remove(splitRecipients(value.value).length - 1);
  }
  if (['Enter', ',', ';'].includes(event.key)) {
    event.preventDefault();
    commit();
  }
}
function paste(event: ClipboardEvent) {
  const text = event.clipboardData?.getData('text/plain');
  if (!text || event.clipboardData?.files.length) return;
  event.preventDefault();
  const field = input.value!;
  commit(pending.value.slice(0, field.selectionStart ?? 0) + text + pending.value.slice(field.selectionEnd ?? pending.value.length));
}
</script>
<template>
  <div class="recipients" data-acorn-input-group>
    <AcornBadge v-for="(address, i) in splitRecipients(value)" :key="i + address" size="sm" overflow="wrap"
      :tone="validRecipient(address) ? 'neutral' : 'danger'">
      <span data-acorn-badge-primary><span data-acorn-badge-label>{{ address }}</span></span>
      <button type="button" data-acorn-badge-action :aria-label="'Remove ' + address" @click="remove(i)">
        <AppIcon name="action.close" />
      </button>
    </AcornBadge>
    <AcornInput class="entry" :class="{ typing: pending }" size="sm">
        <input ref="input" :aria-label="label" v-model="pending" inputmode="email" :placeholder="value ? undefined : 'Email address'"
          @keydown="keydown" @paste="paste" @blur="commit()" />
    </AcornInput>
  </div>
</template>
<style scoped>
.recipients {
  flex: 1;
  min-inline-size: 0;
  flex-wrap: wrap;
  align-items: center;
  padding: var(--acorn-space-xs);
  gap: var(--acorn-space-xs);
}
.recipients > .entry { flex: 1 1 2ch; min-inline-size: 0; }
.recipients > .typing { flex-basis: 12ch; }
</style>
