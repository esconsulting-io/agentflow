<script setup lang="ts">
import { AcornButton, AcornDrawer, AcornSurfaceHeader } from '@esconsulting-io/acorn-ui-vue';
import type { DrawerOpenChangeDetail, DrawerSize } from '@esconsulting-io/acorn-ui-vue';
import { ref } from 'vue';
import { vDrawerScrollFade } from '../composables/drawer-scroll-fade';
import { AcornHeading } from './AcornTypography';
import AppIcon from './AppIcon.vue';
import DrawerRegion from './DrawerRegion.vue';
import DrawerPaneLayout from './DrawerPaneLayout.vue';

const props = withDefaults(defineProps<{
  open: boolean;
  size?: DrawerSize;
  companionOpen?: boolean;
  companionLabel?: string;
  title: string;
  headingId: string;
  formId: string;
  submitLabel: string;
  submitVisible?: boolean;
  submitDisabled?: boolean;
  closeAriaLabel?: string;
  closeDisabled?: boolean;
  busy?: boolean;
  initialFocus: HTMLElement | null;
  returnFocus: HTMLElement | null;
}>(), { size: 'md', submitVisible: true, submitDisabled: false, closeAriaLabel: 'Close drawer' });

const emit = defineEmits<{ close: []; 'close-companion': [] }>();
const drawer = ref<InstanceType<typeof AcornDrawer> | null>(null);
const heading = ref<HTMLElement | null>(null);
defineExpose({ focusHeading: () => heading.value?.focus({ preventScroll: true }) });
function dismissFromControl(event: MouseEvent) {
  if (!props.companionOpen || !(event.target instanceof Element)) return;
  const control = event.target.closest('button[data-acorn-drawer-close]:not(:disabled)');
  if (!control || control.closest('acorn-drawer') !== drawer.value?.element) return;
  event.preventDefault();
  event.stopPropagation();
  emit('close');
}

function requestClose(event: CustomEvent<DrawerOpenChangeDetail>) {
  if (event.target !== drawer.value?.element || event.detail.open) return;
  if (props.companionOpen) emit('close-companion');
  else if (!props.closeDisabled && !props.busy) emit('close');
}
</script>

<template>
  <AcornDrawer ref="drawer" :open="open" controlled :size="companionOpen ? 'lg' : size" :initial-focus-element="initialFocus ?? heading"
    :final-focus-element="returnFocus" @drawer-open-change="requestClose">
    <section class="create-drawer-content" data-acorn-drawer-content @click.capture="dismissFromControl">
      <DrawerPaneLayout :open="Boolean(companionOpen)" :label="title" :companion-label="companionLabel ?? ''"
        @close="emit('close-companion')">
      <header>
        <AcornSurfaceHeader>
          <AcornHeading slot="heading" size="sm">
            <h2 :id="headingId" ref="heading" tabindex="-1" data-acorn-drawer-title>{{ title }}</h2>
          </AcornHeading>
          <AcornButton slot="dismiss" variant="ghost" size="icon-sm">
            <button type="button" data-acorn-drawer-close :disabled="busy || closeDisabled" :aria-label="closeAriaLabel">
              <AppIcon name="action.close" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
        </AcornSurfaceHeader>
      </header>
      <div v-drawer-scroll-fade data-acorn-drawer-body>
        <DrawerRegion><slot /></DrawerRegion>
      </div>
      <footer v-if="submitVisible || $slots['footer-actions']">
        <!-- eslint-disable-next-line acorn/footer-buttons-only -- Consumers supply task buttons through this slot. -->
        <slot name="footer-actions" />
        <AcornButton v-if="submitVisible" variant="primary" size="sm" :loading="busy">
          <button type="submit" :form="formId" :disabled="busy || submitDisabled">{{ submitLabel }}</button>
        </AcornButton>
      </footer>
      <template v-if="$slots.companion" #companion="scope"><slot name="companion" v-bind="scope" /></template>
      </DrawerPaneLayout>
    </section>
  </AcornDrawer>
</template>

<style scoped>
.create-drawer-content {
  overflow: clip;
}
</style>
