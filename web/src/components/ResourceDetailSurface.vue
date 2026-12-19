<script setup lang="ts">
import { AcornPanel } from '@esconsulting-io/acorn-ui-vue';
import type { DrawerSize } from '@esconsulting-io/acorn-ui-vue';
import { vDrawerScrollFade } from '../composables/drawer-scroll-fade';
import CollectionDetailDrawer from './CollectionDetailDrawer.vue';
import type { ResourceSection } from '../lib/agents';

defineProps<{
  id?: string;
  resource: ResourceSection;
  label: string;
  dismissLabel: string;
  size?: DrawerSize;
  presentation?: 'modal' | 'companion';
  bodyScroll?: 'drawer' | 'content';
  dismissDisabled?: boolean;
  initialFocus?: HTMLElement | null;
  returnFocus?: HTMLElement | null;
  companionOpen?: boolean;
  companionLabel?: string;
}>();
const emit = defineEmits<{ close: []; closeCompanion: [] }>();
defineSlots<{
  default(): unknown;
  heading(props: { nativeSlot?: string }): unknown;
  actions?(props: { nativeSlot?: string }): unknown;
  companion?(props: { compact: boolean }): unknown;
}>();
</script>

<template>
  <AcornPanel v-if="presentation === 'companion'" v-drawer-scroll-fade:panel :id="id" :data-resource-drawer="resource" :label="label"
    :body-scroll="bodyScroll === 'content' ? 'content' : 'panel'"
    :dismiss-action="dismissDisabled ? 'none' : 'close'" :dismiss-label="dismissLabel"
    @panel-dismiss-request="emit('close')">
    <slot name="heading" native-slot="header" />
    <slot name="actions" native-slot="actions" />
    <slot />
  </AcornPanel>
  <CollectionDetailDrawer v-else :id="id" :data-resource-drawer="resource" :label="label" :dismiss-label="dismissLabel" :size="size"
    :body-scroll="bodyScroll" :initial-focus="initialFocus" :return-focus="returnFocus"
    :companion-open="companionOpen" :companion-label="companionLabel"
    @close="!dismissDisabled && emit('close')" @close-companion="emit('closeCompanion')">
    <template #heading><slot name="heading" /></template>
    <template v-if="$slots.actions" #actions><slot name="actions" /></template>
    <slot />
    <template v-if="$slots.companion" #companion="scope"><slot name="companion" v-bind="scope" /></template>
  </CollectionDetailDrawer>
</template>
