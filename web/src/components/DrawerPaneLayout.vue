<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornSplitLayout } from '@esconsulting-io/acorn-ui-vue';
import type { AcornSplitLayoutRef, SplitDismissDetail } from '@esconsulting-io/acorn-ui-vue';
import { toolsActiveElement } from '../lib/tools-focus';

defineOptions({ inheritAttrs: false });

const props = defineProps<{
  open: boolean;
  label: string;
  companionLabel: string;
}>();
const emit = defineEmits<{ close: []; 'close-drawer': [] }>();
const bounds = { primaryMin: 384, companionMin: 352 };
const split = ref<AcornSplitLayoutRef | null>(null);
const primary = ref<HTMLElement | null>(null);
let lastCompanionFocus: HTMLElement | null = null;
const width = ref(0);
const compact = computed(() => width.value < bounds.primaryMin + bounds.companionMin + 12);
const view = computed(() => props.open ? (compact.value ? 'companion' : 'split') : 'primary');

function rememberCompanionFocus(event: FocusEvent) {
  const element = split.value?.element;
  if (!props.open || !element || !(event.target instanceof HTMLElement) ||
    event.target === element || primary.value?.contains(event.target)) return;
  lastCompanionFocus = toolsActiveElement(event.target);
}

function layoutFocus(element: HTMLElement, active: Element | null) {
  return active?.localName === 'acorn-split-layout' && active.contains(element) &&
    active.shadowRoot?.activeElement?.getAttribute('role') === 'group';
}

watch(() => split.value?.element, (element, _, cleanup) => {
  if (!element) return;
  const measure = () => {
    const active = document.activeElement;
    const focused = layoutFocus(element, active) ? lastCompanionFocus : toolsActiveElement();
    const wasCompact = compact.value;
    width.value = element.clientWidth;
    if (!props.open || wasCompact === compact.value || !active ||
      (!element.contains(active) && !layoutFocus(element, active))) return;
    const fromPrimary = focused && primary.value?.contains(focused);
    if (fromPrimary && !compact.value) return;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (!props.open || wasCompact === compact.value || !element.isConnected) return;
      const current = document.activeElement;
      if (current !== document.body && current !== active && !layoutFocus(element, current)) return;
      const target = fromPrimary ? element.querySelector<HTMLElement>(':scope > [slot="companion"] :is(h2, h3)[tabindex="-1"]') : focused;
      if (target?.isConnected && target.getClientRects().length) target.focus({ preventScroll: true });
    }));
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(element);
  cleanup(() => observer.disconnect());
}, { flush: 'post' });

function dismiss(event: CustomEvent<SplitDismissDetail>) {
  if (event.target !== event.currentTarget) return;
  if (props.open) emit('close');
  else if (event.detail.pane === 'primary') emit('close-drawer');
}
</script>

<template>
  <AcornSplitLayout v-if="$slots.companion" ref="split" class="drawer-pane-layout" v-bind="$attrs"
    :view="view" :bounds="bounds" :primary-size="open ? Math.max(bounds.primaryMin, width - bounds.companionMin - 12) : null"
    :resizable="false" :primary-label="label" :companion-label="companionLabel"
    @split-dismiss-request="dismiss" @focusin="rememberCompanionFocus">
    <template #primary>
      <div ref="primary" class="drawer-primary-pane"><slot /></div>
    </template>
    <template #companion><slot name="companion" :compact="compact" /></template>
  </AcornSplitLayout>
  <slot v-else />
</template>

<style scoped>
.drawer-pane-layout {
  flex: 1;
  min-block-size: 0;
  min-inline-size: 0;
}

.drawer-primary-pane {
  display: flex;
  flex-direction: column;
  block-size: 100%;
  min-block-size: 0;
  min-inline-size: 0;
}

.drawer-primary-pane > :deep(header) {
  flex: none;
}

.drawer-primary-pane > :deep(footer) {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--acorn-space-sm);
  flex: none;
  padding: var(--acorn-app-footer-inset);
}

.drawer-primary-pane > :deep([data-acorn-drawer-body]) {
  flex: 1;
  min-block-size: 0;
  min-inline-size: 0;
  overflow: auto;
  overscroll-behavior: contain;
}

.drawer-primary-pane > :deep([data-acorn-drawer-body][data-content-scroll]) {
  display: flex;
  overflow: hidden;
}

.drawer-primary-pane > :deep([data-content-scroll] > *) {
  flex: 1;
  min-block-size: 0;
  min-inline-size: 0;
}
</style>
