<script setup lang="ts">
import { AcornDisclosure } from '@es-agentflow/acorn-ui-vue';
import { AcornText } from './AcornTypography';

defineProps<{ label: string; summary: string }>();
const open = defineModel<boolean>('open', { required: true });
</script>

<template>
  <AcornDisclosure :label="label" size="sm" content-alignment="edge"
    content-gap="--acorn-space-sm" :open="open" @disclosure-toggle="open = $event.detail.open">
    <AcornText slot="label" size="sm"><span>{{ label }}</span></AcornText>
    <AcornText v-if="!open" slot="trailing" size="sm" tone="secondary" expandable expansion="tooltip" :max-lines="1"><span>{{ summary }}</span></AcornText>
    <slot />
  </AcornDisclosure>
</template>
