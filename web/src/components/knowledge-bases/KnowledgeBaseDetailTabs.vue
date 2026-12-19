<script setup lang="ts" generic="Extra extends string = never">
import { computed } from 'vue';
import { AcornStack, AcornTabs } from '@esconsulting-io/acorn-ui-vue';
import type { TabsChangeRequestDetail, TabsElement } from '@esconsulting-io/acorn-ui-vue';
import { vDrawerScrollFade } from '../../composables/drawer-scroll-fade';
import DrawerRegion from '../DrawerRegion.vue';
import type { KnowledgeBaseDetailTab } from '../../lib/knowledge-bases';

const props = defineProps<{
  modelValue: KnowledgeBaseDetailTab | Extra;
  extraTabs?: readonly { id: Extra; label: string }[];
  fill?: boolean;
}>();
const emit = defineEmits<{ 'update:modelValue': [tab: KnowledgeBaseDetailTab | Extra] }>();
const standardTabs = [
  { id: 'overview', label: 'Overview' },
  { id: 'files', label: 'Files' },
  { id: 'content', label: 'Content' },
] as const;
const tabs = computed(() => [...standardTabs, ...(props.extraTabs ?? []).filter(tab => !standardTabs.some(standard => standard.id === tab.id))]);

function changeTab(event: CustomEvent<TabsChangeRequestDetail>) {
  const tab = tabs.value.find(tab => tab.id === event.detail.value);
  if (!tab) return;
  (event.currentTarget as TabsElement).value = tab.id;
  emit('update:modelValue', tab.id);
}
</script>

<template>
  <AcornTabs class="surface-tabs" :class="{ 'surface-tabs-fill': fill }" label="Knowledge base sections"
    :value="modelValue" controlled data-resource-detail="knowledge-bases" @tabs-change-request="changeTab">
    <div data-acorn-tabs-list="underline">
      <button v-for="tab in tabs" :key="tab.id" type="button" :data-acorn-tabs-tab="tab.id">{{ tab.label }}</button>
    </div>
    <div v-drawer-scroll-fade data-acorn-tabs-panels>
      <section v-for="tab in tabs" :key="tab.id" :data-acorn-tabs-panel="tab.id">
        <DrawerRegion><AcornStack><slot :tab="tab.id" /></AcornStack></DrawerRegion>
      </section>
    </div>
  </AcornTabs>
</template>
