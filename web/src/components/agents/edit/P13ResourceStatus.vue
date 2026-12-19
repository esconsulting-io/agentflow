<script setup lang="ts">
import { AcornButton, AcornEmptyState, AcornInlineAlert, AcornLoadingIndicator } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../../AcornTypography';
import DrawerRegion from '../../DrawerRegion.vue';
import ItemDetailLayout from '../../item-detail/ItemDetailLayout.vue';
import type { ResourceDetailView } from '../../../lib/agents/resource-details';
import P13Facts from './P13Facts.vue';

defineProps<{ status: 'loading' | 'error' | 'missing' | 'ready'; noun: string; title: string; view: ResourceDetailView | null; retrying: boolean }>();
const emit = defineEmits<{ retry: [] }>();
</script>

<template>
  <AcornText size="md" role="status" class="sr-only"><p>{{ status === 'loading' ? 'Loading details…' : '' }}</p></AcornText>
  <DrawerRegion v-if="status !== 'ready'">
    <div v-if="status === 'loading'" aria-busy="true"><AcornLoadingIndicator aria-hidden="true" /></div>
    <AcornInlineAlert v-else-if="status === 'error'" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>Couldn’t load this {{ noun }}.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm" :loading="retrying"><button type="button" @click="emit('retry')">Retry loading {{ noun }}</button></AcornButton></div>
    </AcornInlineAlert>
    <AcornEmptyState v-else :value="{
      heading: `This ${noun} is no longer in the catalog`,
      headingLevel: 3,
      description: `Its details aren’t available. To stop using it, remove it from this agent’s ${noun}s.`,
    }" />
  </DrawerRegion>
  <ItemDetailLayout v-else-if="view" :description="view.description">
    <template #information><P13Facts :label="`${title} details`" :facts="view.facts" /></template>
  </ItemDetailLayout>
</template>
