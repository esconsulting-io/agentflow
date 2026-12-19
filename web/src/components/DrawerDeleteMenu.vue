<script setup lang="ts">
import { ref, useId } from 'vue';
import { AcornButton, AcornMenu, AcornMenuItem } from '@esconsulting-io/acorn-ui-vue';
import type { MenuSelectDetail } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from './AppIcon.vue';

const props = defineProps<{ label: string; disabledReason?: string }>();
const emit = defineEmits<{ select: [trigger: HTMLButtonElement] }>();
const trigger = ref<HTMLButtonElement | null>(null);
const reasonId = useId();

function select(event: CustomEvent<MenuSelectDetail>) {
  if (event.target === event.currentTarget && event.detail.value === 'delete' && !props.disabledReason && trigger.value) {
    emit('select', trigger.value);
  }
}

defineExpose({ trigger });
</script>

<template>
  <AcornMenu label="More actions" placement="bottom-end" @menu-select="select">
    <AcornButton variant="ghost" size="sm">
      <button ref="trigger" type="button" data-acorn-menu-trigger aria-label="More actions"
        :aria-describedby="disabledReason ? reasonId : undefined">
        <AppIcon name="action.more" data-acorn-button-icon="start" />
      </button>
    </AcornButton>
    <div data-acorn-menu-content hidden>
      <AcornMenuItem value="delete" destructive :aria-label="label" :disabled="Boolean(disabledReason)"
        :aria-describedby="disabledReason ? reasonId : undefined">
        <AppIcon name="action.remove" />
        <span data-acorn-row-copy>
          <span data-acorn-row-label>{{ label }}</span>
          <span v-if="disabledReason" :id="reasonId" data-acorn-row-reason>{{ disabledReason }}</span>
        </span>
      </AcornMenuItem>
    </div>
  </AcornMenu>
</template>
