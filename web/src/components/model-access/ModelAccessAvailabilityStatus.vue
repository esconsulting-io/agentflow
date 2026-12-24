<script setup lang="ts">
import LoadingStatus from '../LoadingStatus.vue';
import {AcornButton,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import type {ModelAvailabilityView} from '../../lib/model-access-availability.ts';
defineProps<{state:ModelAvailabilityView}>();
defineEmits<{retry:[];reconcile:[]}>();
</script>
<template>
 <AcornStack>
  <LoadingStatus v-if="state.busy" message="Saving availability…" />
  <template v-if="state.dirty"><AcornText size="sm"><p>Unsaved availability changes.</p></AcornText><AcornText size="sm"><p>Saved model selections: {{state.savedCount}}. Pending model selections: {{state.pendingCount}}.</p></AcornText></template>
  <AcornText v-if="state.error" size="sm" role="alert"><p>{{state.error}}</p></AcornText>
  <AcornText v-if="state.status" size="sm" role="status"><p>{{state.status}}</p></AcornText>
  <AcornButton v-if="state.uncertain" variant="secondary" size="sm"><button type="button" :disabled="state.busy" @click="$emit('reconcile')">Check saved availability</button></AcornButton>
  <AcornButton v-else-if="state.error&&state.dirty&&!state.hasBlockingSelections" variant="secondary" size="sm"><button type="button" :disabled="state.busy||!state.canEdit" @click="$emit('retry')">Retry availability</button></AcornButton>
 </AcornStack>
</template>
