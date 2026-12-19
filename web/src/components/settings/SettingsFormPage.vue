<script setup lang="ts">
import { ref } from 'vue';
import { AcornMainContent, AcornPageContent } from '@esconsulting-io/acorn-ui-vue';

defineProps<{
  variant: 'constrained' | 'full-width';
  page?: InstanceType<typeof AcornPageContent>['$props']['value'];
}>();

const body = ref<InstanceType<typeof AcornMainContent> | InstanceType<typeof AcornPageContent> | null>(null);

function restoreFocus(field: HTMLElement | null, fallback: HTMLElement | null) {
  const viewport = body.value?.element?.getBoundingClientRect();
  const bounds = field?.getBoundingClientRect();
  const visible = viewport && bounds && bounds.height > 0 &&
    bounds.top >= viewport.top && bounds.bottom <= viewport.bottom;
  const target = visible && !field?.matches(':disabled') ? field : fallback;
  target?.focus({ preventScroll: true });
}
</script>

<template>
  <div class="settings-form-page">
    <component :is="page ? AcornPageContent : AcornMainContent" ref="body"
      v-bind="page ? { value: { ...page, variant } } : { variant }" class="settings-form-body">
      <slot />
    </component>
    <slot name="footer" :restore-focus="restoreFocus" />
  </div>
</template>

<style scoped>
.settings-form-page {
  display: grid;
  flex: 1;
  grid-template-rows: minmax(0, 1fr) auto;
  inline-size: 100%;
  min-block-size: 0;
  min-inline-size: 0;
}

.settings-form-body {
  overflow: auto;
}
</style>
