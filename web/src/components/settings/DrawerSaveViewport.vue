<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { vDrawerScrollFade } from '../../composables/drawer-scroll-fade';
import { toolsActiveElement } from '../../lib/tools-focus';

const props = withDefaults(defineProps<{ label?: string; floating?: boolean }>(), { label: 'Form content', floating: true });
const viewport = ref<HTMLElement | null>(null);
const scroller = ref<HTMLElement | null>(null);
const overlay = ref<HTMLElement | null>(null);
const barHeight = ref(0);
const viewportHeight = ref(0);
const clearance = computed(() => `${barHeight.value}px`);
let observer: ResizeObserver | undefined;

onMounted(() => {
  if (!overlay.value || !viewport.value) return;
  observer = new ResizeObserver(entries => {
    for (const entry of entries) {
      const height = entry.borderBoxSize?.[0]?.blockSize ?? entry.contentRect.height;
      if (entry.target === overlay.value) barHeight.value = height;
      else viewportHeight.value = height;
    }
  });
  observer.observe(overlay.value);
  observer.observe(viewport.value);
});
onBeforeUnmount(() => observer?.disconnect());
watch([barHeight, viewportHeight], async () => {
  await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  revealFocusedControl();
}, { flush: 'post' });

function revealFocusedControl() {
  const body = scroller.value;
  const bar = overlay.value;
  const focused = toolsActiveElement();
  if (!props.floating || !barHeight.value || !body || !bar || !focused || focused === body || !body.contains(document.activeElement)) return;
  const bounds = focused.getBoundingClientRect();
  const covered = bounds.bottom - bar.getBoundingClientRect().top;
  const available = bounds.top - body.getBoundingClientRect().top;
  if (covered >= 0 && available > 0) body.scrollTop += Math.min(covered + 1, available);
}
</script>

<template>
  <div ref="viewport" :class="{ 'drawer-save-viewport': floating, 'drawer-save-visible': floating && barHeight > 0 }">
    <div ref="scroller" v-drawer-scroll-fade class="drawer-save-scroller" :role="floating ? 'region' : undefined"
      :aria-label="floating ? label : undefined" :tabindex="floating ? 0 : undefined" @focusin="revealFocusedControl">
      <slot />
    </div>
    <div ref="overlay" class="drawer-save-overlay">
      <slot name="save-bar" />
    </div>
  </div>
</template>

<style scoped>
.drawer-save-viewport {
  position: relative;
  display: grid;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
  min-inline-size: 0;
  min-block-size: 0;
}

.drawer-save-viewport .drawer-save-scroller {
  overflow: auto;
  overscroll-behavior: contain;
}

.drawer-save-visible .drawer-save-scroller {
  scroll-padding-block-end: calc(v-bind(clearance) + var(--acorn-space-lg) + var(--acorn-space-sm));
  padding-block-end: calc(v-bind(clearance) + var(--acorn-space-lg) + var(--acorn-space-sm));
}

.drawer-save-viewport .drawer-save-overlay {
  position: absolute;
  z-index: 1;
  inset-inline: var(--acorn-space-md);
  inset-block-end: min(var(--acorn-space-lg), max(0px, calc(100% - v-bind(clearance))));
}
</style>
