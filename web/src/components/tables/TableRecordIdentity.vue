<script setup lang="ts">
import { ref, useAttrs, useSlots, watch } from 'vue';
import { AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import RecordIcon from '../RecordIcon.vue';
import type { RecordIconFields } from '../../lib/record-icons';
import type { AppIconName } from '../../lib/icons';

defineOptions({ inheritAttrs: false });
const props = defineProps<{ name: string; icon?: AppIconName; recordIcon?: RecordIconFields | null; href?: string; actionLabel?: string; disabled?: boolean; description?: string; fillAvailableWidth?: boolean }>();
defineEmits<{ activate: [event: MouseEvent] }>();
const attrs = useAttrs();
const slots = useSlots();
const nameElement = ref<HTMLElement | null>(null), truncated = ref(false);
watch([nameElement, () => props.name], ([element], _previous, onCleanup) => {
  if (!element) return;
  const labelRange = slots.label ? document.createRange() : null;
  const measure = () => {
    if (labelRange) {
      labelRange.selectNodeContents(element);
      const width = element.getBoundingClientRect().width;
      truncated.value = width > 0 && labelRange.getBoundingClientRect().width > width + 0.5;
    } else {
      truncated.value = element.clientWidth > 0 && element.scrollWidth > element.clientWidth;
    }
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(element);
  document.fonts.addEventListener('loadingdone', measure);
  onCleanup(() => { observer.disconnect();document.fonts.removeEventListener('loadingdone', measure); });
}, { flush: 'post' });
</script>

<template>
  <AcornTooltip v-if="href || actionLabel" class="table-record-identity" :class="{ 'table-record-identity-fill': fillAvailableWidth }">
    <component :is="href ? 'a' : 'button'" v-bind="attrs" :href="href" :type="href ? undefined : 'button'" :disabled="href ? undefined : disabled" data-acorn-table-identity :aria-label="actionLabel || name" :title="disabled && truncated ? name : undefined" @click="$emit('activate', $event)">
      <slot name="icon"><span v-if="icon || recordIcon" data-acorn-table-icon aria-hidden="true"><RecordIcon v-if="recordIcon" :record="recordIcon" :fallback="icon" /><AppIcon v-else-if="icon" :name="icon" /></span></slot>
      <span ref="nameElement" class="table-record-name"><slot name="label">{{ name }}</slot></span>
    </component>
    <template #content><div class="table-record-tooltip"><template v-if="truncated"><div :aria-hidden="description ? 'true' : undefined">{{ name }}</div><div v-if="description">{{ description }}</div></template></div></template>
  </AcornTooltip>
  <span v-else v-bind="attrs" class="table-record-passive" data-acorn-table-identity :title="truncated ? name : undefined">
    <slot name="icon"><span v-if="icon || recordIcon" data-acorn-table-icon aria-hidden="true"><RecordIcon v-if="recordIcon" :record="recordIcon" :fallback="icon" /><AppIcon v-else-if="icon" :name="icon" /></span></slot><span ref="nameElement" class="table-record-name"><slot name="label">{{ name }}</slot></span>
  </span>
</template>

<style scoped>
.table-record-identity { display: flex; min-inline-size: 0; max-inline-size: 100%; }
.table-record-identity :where(.table-record-name) { max-inline-size: 24rem; }
:where(acorn-collection) .table-record-identity,
:where(acorn-collection) .table-record-passive {
  max-inline-size: var(--collection-primary-cell-max-width);
}
.table-record-identity-fill { inline-size: 0; min-inline-size: min(100%, var(--collection-primary-cell-max-width)); }
acorn-collection .table-record-name {
  min-inline-size: 0;
  max-inline-size: none;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.table-record-tooltip { white-space: normal; overflow-wrap: anywhere; }
</style>
