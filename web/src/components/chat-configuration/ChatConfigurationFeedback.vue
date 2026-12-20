<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { useId } from 'vue';
import { AcornButton, AcornInlineAlert } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';

defineProps<{ status: string; error: string; busy: boolean; action?: string; pending?: boolean; quiet?: boolean; loading?: boolean; view?: boolean }>();
const emit = defineEmits<{ recover: [source: HTMLButtonElement] }>();
const messageId = useId();
</script>

<template>
  <LoadingStatus :view="view" v-if="status && loading" :message="status" />
  <AcornText v-else-if="status" :class="{ 'sr-only': quiet }" role="status" size="sm"><p>{{ status }}</p></AcornText>
  <AcornInlineAlert v-if="error || pending" :tone="pending ? 'warning' : 'critical'" announcement="assertive">
    <div :id="messageId" data-acorn-inline-alert-message>{{ error }}</div>
    <div v-if="action" data-acorn-inline-alert-actions>
      <AcornButton size="sm" variant="secondary"><button type="button" data-chat-settings-recovery :aria-disabled="busy || undefined" :aria-describedby="messageId" @click="!busy && emit('recover', $event.currentTarget as HTMLButtonElement)">{{ action }}</button></AcornButton>
    </div>
  </AcornInlineAlert>
</template>
