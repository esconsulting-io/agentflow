<script setup lang="ts">
import { computed, nextTick, shallowRef } from 'vue';
import { AcornAppLayout, AcornMainWorkArea, AcornPageContent, AcornSurfaceHeader, AcornText } from '@esconsulting-io/acorn-ui-vue';
import ToolsCatalogTable from '../../src/components/tools/ToolsCatalogTable.vue';
import { createDemoToolsRepository } from '../../src/lib/demo-tools-repository';
import type { CatalogRow } from '../../src/lib/tools-catalog';
import type { ToolsHost } from '../../src/lib/tools-workspace';
import { sampleTools } from './sample-tools';
import ToolDrawerPreview from './ToolDrawerPreview.vue';
import type { PreviewTool } from './tool-edit-settings';

const host: ToolsHost = {
  state: 'ready',
  mainAgentId: null,
  permissions: { manage: false, approval: false, execute: false },
};
const tools = shallowRef(sampleTools);
const catalog = shallowRef<InstanceType<typeof ToolsCatalogTable> | null>(null);
const repository = {
  ...createDemoToolsRepository(),
  list: async () => tools.value,
};
const selectedId = shallowRef(new URLSearchParams(location.search).get('tool'));
const selected = computed(() => tools.value.find(tool => tool.id === selectedId.value));
const otherApiNames = computed(() => tools.value.flatMap(tool =>
  tool.id !== selectedId.value && tool.toolInfo ? [tool.toolInfo.name] : []));
const launcher = shallowRef<HTMLButtonElement | null>(null);

function open(tool: CatalogRow, source: HTMLButtonElement) {
  launcher.value = source;
  selectedId.value = tool.id;
}

function save(tool: PreviewTool) {
  tools.value = tools.value.map(current => current.id === tool.id ? tool : current);
  void catalog.value?.refresh();
}

async function close() {
  const id = selected.value?.id;
  selectedId.value = null;
  if (launcher.value || !id) return;
  await nextTick();
  document.getElementById('tool-manage-' + id)?.focus({ preventScroll: true });
}
</script>

<template>
  <AcornAppLayout>
    <AcornMainWorkArea variant="shell-navigation" main-content-scroll="auto">
      <template #surface-header>
        <AcornSurfaceHeader>
          <AcornText slot="heading" size="sm"><span>Tools drawer prototype</span></AcornText>
        </AcornSurfaceHeader>
      </template>
      <template #main-content>
        <AcornPageContent :value="{ title: 'Tools' }">
          <ToolsCatalogTable ref="catalog" section="tools" active :host="host" :repository="repository" context-key="tools-drawer-preview"
            target-label="Sample workspace" :selected-tool-id="selected?.id ?? null" :title-actions="null"
            @select-tool="open" />
        </AcornPageContent>
      </template>
    </AcornMainWorkArea>
  </AcornAppLayout>
  <ToolDrawerPreview v-if="selected" :key="selected.id" :tool="selected" :other-api-names="otherApiNames" :return-focus="launcher"
    @save="save" @close="close" />
</template>
