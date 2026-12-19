<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref } from 'vue';
import { AcornButton, AcornDrawer, AcornSurfaceHeader } from '@esconsulting-io/acorn-ui-vue';
import type { ConfirmationDialogActionDetail, DrawerOpenChangeDetail, DrawerSize } from '@esconsulting-io/acorn-ui-vue';
import { startupLoadingKey } from '../composables/startup-readiness';
import { vDrawerScrollFade } from '../composables/drawer-scroll-fade';
import { toolsActiveElement } from '../lib/tools-focus';
import AppIcon from './AppIcon.vue';
import DrawerPaneLayout from './DrawerPaneLayout.vue';

defineOptions({ inheritAttrs: false });
const props = withDefaults(defineProps<{
  label: string;
  dismissLabel: string;
  size?: DrawerSize;
  companionOpen?: boolean;
  companionLabel?: string;
  initialFocus?: HTMLElement | null;
  returnFocus?: HTMLElement | null;
  bodyScroll?: 'drawer' | 'content';
  dismissDisabled?: boolean;
  closeOnOutsidePointer?: boolean;
  headerDismissesCompanion?: boolean;
}>(), { size: 'md', bodyScroll: 'drawer', closeOnOutsidePointer: true });
const emit = defineEmits<{ close: [origin?: HTMLElement]; 'close-companion': [] }>();
const surfaceSize = computed<DrawerSize>(() => props.companionOpen ? 'lg' : props.size);
const drawer = ref<InstanceType<typeof AcornDrawer> | null>(null);
const content = ref<HTMLElement | null>(null);
const mounted = ref(false);
const startupLoading = inject(startupLoadingKey, null);
const open = computed(() => mounted.value && !startupLoading?.value);
const opener = toolsActiveElement();
const finalFocus = computed(() => props.returnFocus ?? opener);
let lastFocused: HTMLElement | undefined;
let confirmation: HTMLElement | null = null;
let confirmationOpener: HTMLElement | undefined;
function dismissFromHeader(event: MouseEvent) {
  if (!props.companionOpen || props.headerDismissesCompanion) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  emit('close', event.currentTarget as HTMLElement);
}

function requestClose(event: CustomEvent<DrawerOpenChangeDetail>) {
  if (event.target === drawer.value?.element && !event.detail.open && !props.dismissDisabled) {
    if (props.companionOpen) {
      emit('close-companion');
      return;
    }
    const active = toolsActiveElement();
    const origin = active && content.value?.contains(active) ? active : lastFocused;
    if (origin && origin !== active && origin.isConnected) origin.focus({ preventScroll: true });
    emit('close', origin);
  }
}

function trackModalFocus(event: FocusEvent) {
  const target = toolsActiveElement(event.target instanceof Element ? event.target : null);
  if (!target || !content.value) return;
  if (content.value.contains(target)) {
    lastFocused = target;
    return;
  }
  const nested = target.closest<HTMLElement>('[data-acorn-confirmation-dialog-content][data-state="open"]');
  if (!nested || !content.value.hasAttribute('data-has-nested')) return;
  if (confirmation !== nested) {
    confirmation = nested;
    confirmationOpener = lastFocused;
  }
  if (target !== nested) return;
  queueMicrotask(() => {
    if (toolsActiveElement() === target) target.querySelector<HTMLElement>('[data-acorn-confirmation-dialog-cancel]:not(:disabled)')?.focus({ preventScroll: true });
  });
}

function returnFromConfirmation(event: Event) {
  if (event.target !== confirmation?.closest('acorn-confirmation-dialog')) return;
  const previous = confirmationOpener;
  confirmation = null;
  confirmationOpener = undefined;
  if ((event as CustomEvent<ConfirmationDialogActionDetail>).detail.action !== 'cancel') return;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const active = toolsActiveElement();
    if (content.value?.contains(previous ?? null) && (active === content.value || active === document.body) &&
      !content.value.hasAttribute('data-has-nested')) previous?.focus({ preventScroll: true });
  }));
}

onMounted(() => {
  requestAnimationFrame(() => { mounted.value = true; });
  document.addEventListener('focusin', trackModalFocus);
  document.addEventListener('confirmation-action', returnFromConfirmation);
});
onBeforeUnmount(() => {
  document.removeEventListener('focusin', trackModalFocus);
  document.removeEventListener('confirmation-action', returnFromConfirmation);
  const element = drawer.value?.element;
  if (!element?.open) return;
  const focused = toolsActiveElement();
  const target = finalFocus.value;
  element.open = false;
  void nextTick(() => requestAnimationFrame(() => requestAnimationFrame(() => {
    const current = toolsActiveElement();
    if ((current === document.body || current === focused) && target?.isConnected && target.getClientRects().length &&
      !target.closest('[inert], [aria-hidden="true"]')) target.focus({ preventScroll: true });
  })));
});
</script>

<template>
  <Teleport to="body">
    <AcornDrawer ref="drawer" :open="open" controlled :size="surfaceSize" :close-on-outside-pointer="closeOnOutsidePointer"
      :body-scroll="bodyScroll" :initial-focus-element="initialFocus ?? null"
      :final-focus-element="finalFocus" @drawer-open-change="requestClose">
      <section ref="content" v-bind="$attrs" data-acorn-drawer-content :data-collection-detail="label">
        <DrawerPaneLayout :open="Boolean(companionOpen)" :label="label" :companion-label="companionLabel ?? ''"
          @close="emit('close-companion')">
        <header>
          <AcornSurfaceHeader>
            <template #heading><slot name="heading" /></template>
            <template v-if="$slots.actions" #actions><slot name="actions" /></template>
            <AcornButton slot="dismiss" variant="ghost" size="sm">
              <button type="button" data-acorn-drawer-close :aria-label="dismissLabel" :disabled="dismissDisabled"
                @click.capture="dismissFromHeader">
                <AppIcon name="action.close" data-acorn-button-icon="start" />
              </button>
            </AcornButton>
          </AcornSurfaceHeader>
        </header>
        <div v-drawer-scroll-fade data-acorn-drawer-body role="region" :aria-label="label + ' content'"
          :data-content-scroll="bodyScroll === 'content' ? '' : undefined">
          <slot />
        </div>
        <template v-if="$slots.companion" #companion="scope"><slot name="companion" v-bind="scope" /></template>
        </DrawerPaneLayout>
      </section>
    </AcornDrawer>
  </Teleport>
</template>
