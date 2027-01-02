<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import { AcornBox, AcornButton, AcornDialog, AcornHeading, AcornInlineAlert, AcornStack, AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatGoalDetails } from '../../lib/live-chat.js';
import { readFailure, retryRead } from '../../lib/read-recovery.js';
import { TablerIcon } from '@es-agentflow/acorn-ui-vue';
import LoadingStatus from '../LoadingStatus.vue';

const props = defineProps<{
  open: boolean;
  conversationId?: string;
  load: (conversationId: string, signal: AbortSignal) => Promise<ChatGoalDetails>;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ close: [] }>();
const heading = ref<HTMLElement | null>(null);
const goal = shallowRef<ChatGoalDetails | null>(null);
const failure = ref<'denied' | 'error' | null>(null);
const labels: Readonly<Record<string, string>> = {
  in_progress: 'In progress', waiting: 'Waiting', blocked: 'Blocked', paused: 'Paused',
  completed: 'Completed', cancelled: 'Cancelled', pending: 'Pending', satisfied: 'Satisfied',
  failed: 'Failed', skipped: 'Skipped',
};
let request: AbortController | undefined;

async function read() {
  const conversationId = props.conversationId;
  if (!props.open || !conversationId) return;
  request?.abort();
  const current = request = new AbortController();
  failure.value = null;
  goal.value = null;
  try {
    const value = await retryRead(signal => props.load(conversationId, signal), current.signal);
    if (!current.signal.aborted) goal.value = value;
  } catch (error) {
    const { status } = readFailure(error);
    if (!current.signal.aborted) failure.value = status === 401 || status === 403 || status === 404 ? 'denied' : 'error';
  }
}

watch([() => props.open, () => props.conversationId], ([open]) => {
  if (open) void read();
  else request?.abort();
});
onBeforeUnmount(() => request?.abort());
</script>

<template>
  <Teleport to="body">
    <AcornDialog :open="open" controlled :initial-focus-element="heading" :final-focus-element="returnFocus"
      @dialog-open-change="!$event.detail.open && emit('close')">
      <section data-acorn-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 ref="heading" data-acorn-dialog-title tabindex="-1">Goal details</h2></AcornHeading>
          <AcornButton variant="ghost" size="sm">
            <button type="button" data-acorn-dialog-close aria-label="Close goal details"><TablerIcon name="x" data-acorn-button-icon="start" /></button>
          </AcornButton>
        </header>
        <div data-acorn-dialog-body>
          <AcornBox><AcornStack v-if="goal">
            <AcornHeading size="sm"><h3>{{ goal.objective }}</h3></AcornHeading>
            <AcornText v-if="labels[goal.status]" tone="secondary"><p>{{ labels[goal.status] }}</p></AcornText>
            <AcornText v-if="goal.summary"><p>{{ goal.summary }}</p></AcornText>
            <AcornText v-if="goal.criteria.length">
              <ul><li v-for="criterion in goal.criteria" :key="criterion.id">{{ criterion.title }} · {{ labels[criterion.status] }}</li></ul>
            </AcornText>
          </AcornStack>
          <AcornInlineAlert v-else-if="failure" tone="danger" announcement="assertive">
            <div data-acorn-inline-alert-message><p>{{ failure === 'denied' ? 'Goal details are unavailable.' : 'Couldn’t load goal details.' }}</p></div>
            <div v-if="failure === 'error'" data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm"><button type="button" @click="read">Try again</button></AcornButton>
            </div>
          </AcornInlineAlert>
          <LoadingStatus v-else message="Loading goal details…" />
          </AcornBox>
        </div>
      </section>
    </AcornDialog>
  </Teleport>
</template>
