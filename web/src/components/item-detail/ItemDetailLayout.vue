<script setup lang="ts">
import { computed } from 'vue';
import { AcornHeading, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import DrawerRegion from '../DrawerRegion.vue';
import ItemDetailInformation from './ItemDetailInformation.vue';

const props = defineProps<{ description?: string; editing?: boolean }>();
const descriptionRows = computed(() => props.description === undefined ? [] : [{
  key: 'description',
  label: 'Description',
  value: props.description.trim() || 'No description provided.',
  maxLines: 3,
}]);
</script>

<template>
  <div class="item-detail-content" :class="{ 'item-detail-editing': editing }">
    <DrawerRegion v-if="descriptionRows.length || $slots.notice || $slots.information || $slots.sections">
      <AcornStack gap="--acorn-space-md">
        <slot name="notice" />
        <AcornHeading v-if="descriptionRows.length || $slots.information" size="sm"><h3>Details</h3></AcornHeading>
        <ItemDetailInformation v-if="descriptionRows.length" :rows="descriptionRows" stacked />
        <hr v-if="descriptionRows.length && $slots.information" data-acorn-renderer-divider>
        <slot name="information" />
        <hr v-if="$slots.sections && (descriptionRows.length || $slots.information)" data-acorn-renderer-divider>
        <slot name="sections" />
      </AcornStack>
    </DrawerRegion>
    <slot />
  </div>
</template>

<style scoped>
.item-detail-editing {
  display: flex;
  flex-direction: column;
  block-size: 100%;
  min-block-size: 0;
}
</style>
