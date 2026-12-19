<script setup lang="ts">
import { useId, useTemplateRef } from "vue";
import { AcornButton, AcornStack, AcornTooltip } from "@esconsulting-io/acorn-ui-vue";
import { AcornItemManagement } from "@esconsulting-io/acorn-ui-vue/item-management";
import type { ItemManagementItem } from "@esconsulting-io/acorn-ui-vue/item-management";
import { AcornHeading } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";

interface RunItem extends ItemManagementItem {
  settingsLabel?: string;
}
defineProps<{
  baseline?: RunItem[];
  comparisonTitle?: string;
  items: RunItem[];
  editable: boolean;
  disabled?: boolean;
  editingId?: string | null;
  applyDisabled?: boolean;
  applyLabel: string;
  addLabel?: string;
}>();
const emit = defineEmits<{
  add: []; edit: [id: string]; apply: [id: string]; cancel: [id: string]; remove: [id: string];
  configure: [id: string, opener: HTMLElement];
}>();
const comparisonHeadingId = useId();
const addButton = useTemplateRef<HTMLButtonElement>("addButton");
</script>

<template>
  <AcornStack gap="--acorn-space-sm">
    <AcornItemManagement v-if="baseline?.length" label="Baseline run" :items="baseline">
      <template #leading="{ index }">
        <AcornTooltip v-if="baseline?.[index]?.settingsLabel">
          <AcornButton variant="ghost" size="icon-sm"><button type="button" :aria-label="baseline[index].settingsLabel"
            aria-haspopup="dialog" :disabled="disabled || !!editingId"
            @click="emit('configure', baseline[index].id, $event.currentTarget as HTMLElement)">
            <AppIcon name="area.configuration" data-acorn-button-icon="start" />
          </button></AcornButton>
          <template #content><span>Run settings</span></template>
        </AcornTooltip>
      </template>
    </AcornItemManagement>
    <section v-show="items.length || addLabel" :aria-labelledby="comparisonTitle ? comparisonHeadingId : undefined">
      <AcornStack :gap="comparisonTitle ? '--acorn-space-md' : '--acorn-space-sm'">
        <AcornHeading v-if="comparisonTitle" size="lg"><h3 :id="comparisonHeadingId">{{ comparisonTitle }}</h3></AcornHeading>
        <AcornItemManagement v-show="items.length" :label="comparisonTitle ?? 'Comparison runs'" :items="items" :editable="editable" icon-row-actions
          :disabled="disabled" :editing-id="editingId" :apply-disabled="applyDisabled" :apply-label="applyLabel"
          :fallback-focus-element="addButton" @edit="emit('edit', $event)" @apply="emit('apply', $event)"
          @cancel="emit('cancel', $event)" @remove="emit('remove', $event)">
          <template #leading="{ index }">
            <AcornTooltip v-if="items[index]?.settingsLabel && items[index].id !== editingId">
              <AcornButton variant="ghost" size="icon-sm"><button type="button" :aria-label="items[index].settingsLabel"
                aria-haspopup="dialog" :disabled="disabled || !!editingId"
                @click="emit('configure', items[index].id, $event.currentTarget as HTMLElement)">
                <AppIcon name="area.configuration" data-acorn-button-icon="start" />
              </button></AcornButton>
              <template #content><span>Run settings</span></template>
            </AcornTooltip>
          </template>
          <template #editor="{ item }"><slot name="editor" :id="item.id" /></template>
        </AcornItemManagement>
        <div v-if="addLabel">
          <AcornButton variant="secondary" size="sm"><button ref="addButton" type="button" :disabled="disabled || !!editingId" @click="emit('add')">
            <AppIcon name="action.add" data-acorn-button-icon="start" />{{ addLabel }}
          </button></AcornButton>
        </div>
      </AcornStack>
    </section>
  </AcornStack>
</template>
