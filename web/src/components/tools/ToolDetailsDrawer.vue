<script setup lang="ts">
import { ref } from 'vue';
import { AcornHeading } from '../AcornTypography';
import RecordIcon from '../RecordIcon.vue';
import type { RecordIconFields } from '../../lib/record-icons';
import ResourceDetailSurface from '../ResourceDetailSurface.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import ToolDetailsOverview from './ToolDetailsOverview.vue';
import ToolParameterBreakdown from './ToolParameterBreakdown.vue';

withDefaults(defineProps<{
  title: string;
  toolId: string;
  identity?: RecordIconFields | null;
  id?: string;
  label?: string;
  dismissLabel?: string;
  returnFocus?: HTMLElement | null;
  testing?: boolean;
  editing?: boolean;
  detail?: {
    description: string;
    availability: { label: string; tone: 'success' | 'neutral' | 'warning' };
    source?: string;
    group?: string;
    schema?: Record<string, unknown>;
    schemaLoading?: boolean;
    schemaError?: string;
  };
}>(), {
  id: 'tool-details-panel',
  label: 'Tool details',
  dismissLabel: 'Close tool details',
});
const emit = defineEmits<{ close: []; closeTest: []; retrySchema: [] }>();
const heading = ref<HTMLHeadingElement | null>(null);
defineExpose({ heading });
</script>

<template>
  <ResourceDetailSurface resource="tools" :id="id" :label="label" :dismiss-label="dismissLabel" size="lg"
    :companion-open="testing" companion-label="Tool test"
    :body-scroll="editing ? 'content' : 'drawer'" :initial-focus="heading" :return-focus="returnFocus"
    @close="emit('close')" @close-companion="emit('closeTest')">
    <template #heading>
      <AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1"><RecordIcon :record="identity" fallback="page.tools" data-acorn-heading-icon /><span>{{ title }}</span></h2></AcornHeading>
    </template>
    <template v-if="$slots.actions" #actions><slot name="actions" /></template>
    <DrawerSaveViewport :floating="editing">
      <slot v-if="$slots.editor" name="editor" />
      <ToolDetailsOverview v-else-if="detail" :tool-id="toolId" :description="detail.description"
        :availability="detail.availability" :source="detail.source" :group="detail.group">
        <template v-if="$slots.status" #status><slot name="status" /></template>
        <slot name="before-parameters" />
        <ToolParameterBreakdown :schema="detail.schema" :loading="detail.schemaLoading" :error="detail.schemaError" @retry="emit('retrySchema')" />
        <slot />
        <template v-if="$slots['context-details']" #context-details><slot name="context-details" /></template>
      </ToolDetailsOverview>
      <slot v-else name="fallback" />
      <slot name="dialogs" />
      <template v-if="$slots['save-bar']" #save-bar><slot name="save-bar" /></template>
    </DrawerSaveViewport>
    <template v-if="$slots.companion" #companion="scope"><slot name="companion" v-bind="scope" /></template>
  </ResourceDetailSurface>
</template>
