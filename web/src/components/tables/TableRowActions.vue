<script setup lang="ts">
import { ref, useId } from 'vue';
import { AcornButton, AcornMenu, AcornMenuItem } from '@es-agentflow/acorn-ui-vue';
import type { MenuSelectDetail } from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import type { AppIconName } from '../../lib/icons';

export interface TableRowAction {
  id: string;
  label: string;
  icon: AppIconName;
  accessibleLabel?: string;
  disabled?: boolean;
  reason?: string | null;
  destructive?: boolean;
}
const props = defineProps<{ name: string; loading?: boolean; actions: readonly TableRowAction[] }>();
const emit = defineEmits<{ select: [action: string, source: HTMLButtonElement] }>();
const source = ref<HTMLButtonElement | null>(null);
const id = useId();
function select(event: CustomEvent<MenuSelectDetail>) {
  const action = props.actions.find(action => action.id === event.detail.value);
  if (action && !action.disabled && source.value) emit('select', action.id, source.value);
}
defineExpose({ focus: () => source.value?.focus({ preventScroll: true }) });
</script>

<template>
  <AcornMenu v-if="actions.length" :label="`Actions for ${name}`" placement="bottom-end" @menu-select="select" @click.stop>
    <AcornButton :loading="loading" variant="ghost" size="sm"><button ref="source" type="button" data-acorn-menu-trigger :aria-label="`Actions for ${name}`"><AppIcon name="action.more" data-acorn-button-icon="start" /></button></AcornButton>
    <div data-acorn-menu-content hidden>
      <template v-for="(action, index) in actions" :key="action.id">
        <hr v-if="action.destructive && index > 0 && !actions[index - 1]?.destructive">
        <AcornMenuItem :value="action.id" :aria-label="action.accessibleLabel || action.label" :disabled="action.disabled" :destructive="action.destructive" :aria-describedby="action.reason ? `${id}-${action.id}` : undefined">
          <AppIcon :name="action.icon" />
          <span data-acorn-row-copy><span data-acorn-row-label>{{ action.label }}</span><span v-if="action.reason" :id="`${id}-${action.id}`" data-acorn-row-reason>{{ action.reason }}</span></span>
        </AcornMenuItem>
      </template>
    </div>
  </AcornMenu>
</template>
