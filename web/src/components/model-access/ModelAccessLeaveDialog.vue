<script setup lang="ts">
import DiscardChangesDialog from '../DiscardChangesDialog.vue';

defineProps<{
  open: boolean;
  title: string;
  description: string;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ keep: []; discard: [] }>();
</script>

<template>
  <DiscardChangesDialog :open="open" :title="title" :message="description" :return-focus="returnFocus"
    @decide="$event ? emit('discard') : emit('keep')" />
</template>
