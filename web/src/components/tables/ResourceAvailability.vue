<script setup lang="ts">
import AppIcon from "../AppIcon.vue";
import { computed, ref, useId, watch } from 'vue';
import { AcornButton, AcornPopover, AcornRadio, AcornStack, AcornSwitch, AcornTooltip } from '@es-agentflow/acorn-ui-vue';
import type { AvailabilitySource } from '../../lib/resource-availability';

const props = defineProps<{ name: string; enabled: boolean; source?: AvailabilitySource; fixed?: string; disabled?: boolean; reason?: string }>();
const emit = defineEmits<{ save: [value: boolean | null, trigger: HTMLElement] }>();
const trigger = ref<HTMLElement>();
const open = ref(false), inherit = ref(false), draft = ref(false);
const group = useId();
const word = (value: boolean) => value ? 'On' : 'Off';
const parent = computed(() => props.source?.parent);
const inherited = computed(() => parent.value?.enabled === undefined ? 'From ' + parent.value?.name : word(parent.value.enabled) + ' from ' + parent.value.name);
const hint = computed(() => props.fixed || (props.source?.local ? 'Overridden for ' + props.source.target + '. Inherited setting: ' + inherited.value + '.' : props.reason));
const unchanged = computed(() => inherit.value ? !props.source?.local :
  (!parent.value || props.source?.local) && draft.value === props.enabled);
function changeOpen(value: boolean) {
  if (value) {
    draft.value = props.enabled;
    inherit.value = !!parent.value && !props.source?.local;
  }
  open.value = value;
}
watch([() => props.name, () => props.enabled, () => props.disabled, () => props.source?.target, () => props.source?.local, () => props.fixed], () => { open.value = false; });
function save() {
  if (!trigger.value || props.disabled || props.fixed || unchanged.value) return;
  open.value = false;
  emit('save', inherit.value ? null : draft.value, trigger.value);
}
defineExpose({ trigger });
</script>

<template>
  <div class="availability-cell" @click.stop @keydown.space.stop @keydown.enter.stop>
    <AcornTooltip v-if="fixed">
      <span ref="trigger" :tabindex="hint ? 0 : undefined" :aria-description="hint">{{ word(enabled) }}</span>
      <template #content><span>{{ hint || 'Availability is read-only.' }}</span></template>
    </AcornTooltip>
    <AcornTooltip v-else-if="disabled">
      <AcornButton variant="ghost" size="sm">
        <button type="button" ref="trigger" disabled :aria-label="name + ' availability, ' + word(enabled)" :aria-description="hint">
          <AppIcon v-if="source?.local" name="availability.override" data-acorn-button-icon="start" />{{ word(enabled) }}
        </button>
      </AcornButton>
      <template #content><span>{{ hint || 'Availability is read-only.' }}</span></template>
    </AcornTooltip>
    <AcornPopover v-else controlled :open="open" placement="bottom-end" @popover-open-change="changeOpen($event.detail.open)">
      <AcornTooltip>
      <AcornButton variant="ghost" size="sm">
        <button ref="trigger" type="button" data-acorn-popover-trigger :aria-label="name + ' availability, ' + word(enabled)" :aria-description="hint || (parent ? inherited : undefined)">
          <AppIcon v-if="source?.local" name="availability.override" data-acorn-button-icon="start" />
          {{ word(enabled) }}
          <AppIcon name="action.dropdown" data-acorn-button-icon="end" />
        </button>
      </AcornButton>
      <template #content><span>{{ open ? '' : hint }}</span></template>
      </AcornTooltip>
      <div data-acorn-popover-content hidden :aria-label="name + ' availability'" class="availability-editor">
        <AcornStack v-if="open">
          <strong>Availability</strong>
          <span>{{ name }} · {{ source?.target || 'This tenant' }}</span>
          <AcornRadio v-if="parent"><label><input type="radio" :name="group" :checked="inherit" @change="inherit = true">
            <span>Use inherited setting<br>{{ inherited }}</span></label></AcornRadio>
          <div class="availability-actions">
            <AcornRadio v-if="parent"><label><input type="radio" :name="group" :checked="!inherit" @change="inherit = false">
              <span>Override for {{ source?.target }}</span></label></AcornRadio>
            <span v-else>Available</span>
            <span class="availability-word">{{ word(draft) }}</span>
            <AcornSwitch size="sm"><input type="checkbox" role="switch" :aria-label="'Available: ' + name" :checked="draft" @change="inherit = false; draft = !draft"></AcornSwitch>
          </div>
          <div class="availability-actions">
            <AcornButton variant="secondary" size="sm"><button type="button" @click="open = false">Cancel</button></AcornButton>
            <AcornButton variant="primary" size="sm"><button type="button" :disabled="unchanged" @click="save">{{ inherit && source?.local ? (parent?.enabled === undefined ? 'Reset' : 'Reset to ' + word(parent.enabled)) : 'Save' }}</button></AcornButton>
          </div>
        </AcornStack>
      </div>
    </AcornPopover>
  </div>
</template>

<style scoped>
.availability-cell { display: inline-flex; align-items: center; }
.availability-editor { inline-size: min(22rem, 90vw); white-space: normal; overflow-wrap: anywhere; padding: var(--acorn-space-md); }
.availability-actions { display: flex; gap: var(--acorn-space-sm); align-items: center; justify-content: flex-end; }
.availability-actions > :first-child:not(acorn-button) { margin-inline-end: auto; min-inline-size: 0; }
.availability-word { white-space: nowrap; flex-shrink: 0; }
</style>
