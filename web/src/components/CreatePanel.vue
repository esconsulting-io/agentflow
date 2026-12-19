<script setup lang="ts">
import { AcornBox, AcornPanel } from '@esconsulting-io/acorn-ui-vue';
import { ref, useId } from 'vue';
import { vDrawerScrollFade } from '../composables/drawer-scroll-fade';
import { AcornHeading } from './AcornTypography';

withDefaults(defineProps<{
  title: string;
  label?: string;
  dismissLabel: string;
  headingId?: string;
  standalone?: boolean;
}>(), { standalone: false });

defineEmits<{ close: [] }>();

const generatedId = useId();
const heading = ref<HTMLElement | null>(null);
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
</script>

<template>
  <AcornPanel v-drawer-scroll-fade:panel :label="label ?? title" dismiss-action="close" :dismiss-label="dismissLabel"
    @panel-dismiss-request="$emit('close')">
    <div slot="header" class="create-panel-header">
      <slot name="leading" />
      <AcornHeading size="sm">
        <h2 :id="headingId ?? generatedId" ref="heading" tabindex="-1">
          <slot name="icon" />
          <span>{{ title }}</span>
        </h2>
      </AcornHeading>
    </div>
    <AcornBox>
      <div :role="standalone ? 'main' : undefined" :aria-labelledby="standalone ? headingId ?? generatedId : undefined">
        <slot />
      </div>
    </AcornBox>
    <slot name="actions" />
  </AcornPanel>
</template>

<style scoped>
.create-panel-header {
  display: flex;
  align-items: center;
  gap: var(--acorn-space-sm);
  min-inline-size: 0;
}
</style>
