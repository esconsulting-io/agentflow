<script setup lang="ts">
import { ref } from 'vue';
import { AcornHeading } from '../AcornTypography';
import RecordIcon from '../RecordIcon.vue';
import ResourceDetailSurface from '../ResourceDetailSurface.vue';
import KnowledgeBaseDetailTabs from './KnowledgeBaseDetailTabs.vue';
import KnowledgeBaseOverview from './KnowledgeBaseOverview.vue';
import type { KnowledgeBaseDetailTab, KnowledgeBaseRecord } from '../../lib/knowledge-bases';

withDefaults(defineProps<{
  id?: string;
  label?: string;
  dismissLabel?: string;
  title: string;
  record?: KnowledgeBaseRecord | null;
  tab: KnowledgeBaseDetailTab | 'search';
  extraTabs?: readonly { id: 'search'; label: string }[];
  showTabs: boolean;
  hideOverview?: boolean;
  returnFocus?: HTMLElement | null;
  companionOpen?: boolean;
  companionLabel?: string;
  configurationManaged?: boolean;
}>(), { label: 'Knowledge base details', dismissLabel: 'Close knowledge base details' });
const emit = defineEmits<{ close: []; closeCompanion: []; tab: [tab: KnowledgeBaseDetailTab | 'search'] }>();
const heading = ref<HTMLHeadingElement | null>(null);
defineExpose({ heading });
</script>

<template>
  <ResourceDetailSurface resource="knowledge-bases" :id="id" :label="label" :dismiss-label="dismissLabel" size="md"
    body-scroll="content" :companion-open="companionOpen" :companion-label="companionLabel"
    :initial-focus="heading" :return-focus="returnFocus" @close="emit('close')" @close-companion="emit('closeCompanion')">
    <template #heading>
      <AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1"><RecordIcon :record="record" fallback="page.knowledge-bases" data-acorn-heading-icon /><span>{{ record?.name ?? title }}</span></h2></AcornHeading>
    </template>
    <template v-if="$slots.actions" #actions><slot name="actions" /></template>
    <KnowledgeBaseDetailTabs v-if="showTabs" :model-value="tab" :extra-tabs="extraTabs" fill @update:model-value="emit('tab', $event)">
      <template #default="{ tab: panel }">
        <slot name="panel-status" :tab="panel" />
        <template v-if="panel === 'overview' && record && !hideOverview">
          <KnowledgeBaseOverview :record="record" :configuration-managed="configurationManaged">
            <template v-if="$slots.availability" #availability><slot name="availability" /></template>
            <template v-if="$slots.configuration" #configuration><slot name="configuration" /></template>
          </KnowledgeBaseOverview>
          <slot name="overview-end" />
        </template>
        <slot v-else name="tab-content" :tab="panel" />
      </template>
    </KnowledgeBaseDetailTabs>
    <slot v-else name="fallback" />
    <template v-if="$slots.companion" #companion="scope"><slot name="companion" v-bind="scope" /></template>
  </ResourceDetailSurface>
</template>
