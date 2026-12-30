<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornPanel } from '@es-agentflow/acorn-ui-vue';
import { vDrawerScrollFade } from '../composables/drawer-scroll-fade';
import { AcornHeading, AcornText } from './AcornTypography';

const props = defineProps<{
  open: boolean;
  compact: boolean;
  id: string;
  title: string;
  subject?: string;
  closeLabel?: string;
  returnLabel?: string;
  bodyScroll?: 'panel' | 'content';
  focusKey?: string;
  suppressOpenFocus?: boolean;
  headerControls?: boolean;
  returnFocus: () => HTMLElement | null;
  fallbackFocus?: HTMLElement | null;
}>();
const emit = defineEmits<{ close: [] }>();
const heading = ref<HTMLHeadingElement | null>(null);
const headerGroup = ref<HTMLElement | null>(null);
const titleActions = ref<HTMLElement | null>(null);
const actions = ref<HTMLElement | null>(null);
const titleHovered = ref(false);
const headerTargets = computed(() => ({ titleActions: titleActions.value, actions: actions.value }));
const mounted = ref(props.open);
let focusRequest = 0;

function focusHeading() {
  const title = heading.value;
  if (!title) return;
  // Focusing a clipped Acorn heading opens its tooltip over the verdict.
  const target = headerGroup.value && title.scrollWidth > title.clientWidth ? headerGroup.value : title;
  target.focus({ preventScroll: true });
}

watch(() => props.open, (open, previous, cleanup) => {
  if (!open && !previous) return;
  if (open) mounted.value = true;
  const request = ++focusRequest;
  const source = document.activeElement;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (request !== focusRequest) return;
    const current = document.activeElement;
    const host = heading.value?.closest('acorn-split-layout');
    if (!host?.isConnected || (current !== document.body && !host.contains(current))) return;
    if (open) {
      if (!props.suppressOpenFocus) focusHeading();
      return;
    }
    const nativePane = current === host && host.shadowRoot?.activeElement?.getAttribute('role') === 'group';
    const target = props.returnFocus();
    const launcherRow = current?.matches('tr[data-acorn-collection-row]') && current.contains(target);
    if (current === source || current === document.body || current === props.fallbackFocus || nativePane || launcherRow) {
      target?.focus({ preventScroll: true });
    }
  }));
  cleanup(() => { focusRequest++; });
}, { immediate: true });
watch(() => props.focusKey, (key, previous) => {
  if (props.open && key && previous && !props.suppressOpenFocus) focusHeading();
}, { flush: 'post' });

defineExpose({ focusHeading, headerTargets });
</script>

<template>
  <AcornPanel v-if="mounted" v-drawer-scroll-fade:panel :id="id" :label="title"
    :body-scroll="bodyScroll"
    :dismiss-action="compact ? 'return' : 'close'"
    :dismiss-label="compact ? (returnLabel ?? 'Back to details') : (closeLabel ?? 'Close ' + title.toLowerCase())"
    :dismiss-icon-only="compact && headerControls"
    @panel-dismiss-request.stop="emit('close')">
    <div v-if="headerControls" ref="headerGroup" slot="header" role="group" :aria-label="title" tabindex="-1"
      class="drawer-companion-heading" :data-title-hovered="titleHovered ? '' : undefined"
      @pointerenter="titleHovered = true" @pointerleave="titleHovered = false">
      <AcornHeading size="sm"><h2 ref="heading" tabindex="-1">{{ title }}</h2></AcornHeading>
      <div ref="titleActions" class="drawer-companion-title-actions"></div>
    </div>
    <AcornHeading v-else slot="header" size="sm"><h2 ref="heading" tabindex="-1">{{ title }}</h2></AcornHeading>
    <div v-if="headerControls" ref="actions" slot="actions" class="drawer-companion-actions"></div>
    <AcornText v-if="subject" slot="header-description" size="sm"><p>{{ subject }}</p></AcornText>
    <div v-if="$slots.header" slot="header-content"><slot name="header" /></div>
    <slot />
  </AcornPanel>
</template>

<style scoped>
.drawer-companion-heading { display: flex; align-items: center; gap: var(--acorn-space-xs); }
.drawer-companion-title-actions { flex: none; }
.drawer-companion-actions:empty, .drawer-companion-title-actions:empty { display: none; }
@media (hover: hover) {
  .drawer-companion-heading:not([data-title-hovered]) .drawer-companion-title-actions:not(:focus-within) {
    clip-path: inset(50%);
  }
}
</style>
