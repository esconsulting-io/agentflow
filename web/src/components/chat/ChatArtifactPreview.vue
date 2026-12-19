<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import { mountChatArtifactBody } from '@esconsulting-io/acorn-ui-elements';
import { AcornInlineAlert } from '@esconsulting-io/acorn-ui-vue';
import type { ChatArtifactSelection } from '../../lib/live-chat';
import { projectChatArtifact } from '../../lib/live-chat-workspace-view';
import './chat-csv-artifact-preview.css';

const props = defineProps<{ selection: ChatArtifactSelection }>();
const emit = defineEmits<{ close: [] }>();
const body = ref<HTMLElement | null>(null);
const actions = ref<HTMLElement | null>(null);
const artifact = computed(() => projectChatArtifact(props.selection, false, () => emit('close')));

watch([body, actions], ([target, toolbar], _, cleanup) => {
  if (!target || !toolbar) return;
  const view = mountChatArtifactBody(target, toolbar);
  const stop = watch(artifact, next => {
    view.update(next?.status === 'ready' ? next : undefined);
  }, { immediate: true });
  cleanup(() => { stop(); view.dispose(); });
}, { flush: 'post' });

watch(() => props.selection, (_, previous) => previous.release?.(), { flush: 'post' });
onUnmounted(() => props.selection.release?.());
</script>

<template>
  <AcornInlineAlert v-if="artifact && artifact.status !== 'ready'" :tone="artifact.status === 'error' ? 'critical' : 'info'"
    :announcement="artifact.status === 'error' ? 'assertive' : 'polite'">
    <div data-acorn-inline-alert-message><p>{{ artifact.status === 'error' ? artifact.message : 'This artifact is still being generated.' }}</p></div>
  </AcornInlineAlert>
  <template v-else>
    <div ref="actions" />
    <div ref="body" />
  </template>
</template>
