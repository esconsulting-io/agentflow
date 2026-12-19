<script setup lang="ts">
import { AcornBadge, AcornInformationList, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import DrawerRegion from '../DrawerRegion.vue';

defineProps<{
  description: string;
  availability: { label: string; tone: 'success' | 'neutral' | 'warning' };
  source?: string;
  group?: string;
  toolId: string;
}>();
</script>

<template>
  <DrawerRegion rail-label="Tool details" data-resource-detail="tools">
    <AcornStack gap="--acorn-space-lg">
      <slot name="status" />
      <AcornText v-if="description" size="md"><p class="agent-resource-full-description">{{ description }}</p></AcornText>
      <slot />
    </AcornStack>
    <template #rail>
      <AcornStack gap="--acorn-space-md">
        <AcornHeading size="sm"><h3>Tool details</h3></AcornHeading>
        <AcornInformationList layout="stacked" separators="none" value-width="full">
          <dl>
            <div><dt>Availability</dt><dd><AcornBadge :tone="availability.tone" size="sm">{{ availability.label }}</AcornBadge></dd></div>
            <div v-if="source"><dt>Source</dt><dd>{{ source }}</dd></div>
            <div v-if="group"><dt>Group</dt><dd>{{ group }}</dd></div>
            <div><dt>Tool ID</dt><dd>{{ toolId }}</dd></div>
            <slot name="context-details" />
          </dl>
        </AcornInformationList>
      </AcornStack>
    </template>
  </DrawerRegion>
</template>
