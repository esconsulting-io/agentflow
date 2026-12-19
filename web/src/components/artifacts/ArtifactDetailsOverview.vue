<script setup lang="ts">
import { computed } from 'vue';
import { AcornDisclosure, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import DrawerRegion from '../DrawerRegion.vue';
import ItemDetailInformation from '../item-detail/ItemDetailInformation.vue';
import ArtifactDrawerPreview from './ArtifactDrawerPreview.vue';
import { artifactDisplayMode, artifactSource, type ArtifactTypeRecord } from '../../lib/artifacts';

const props = defineProps<{ record: ArtifactTypeRecord }>();
const emit = defineEmits<{ dismiss: [] }>();

const rows = computed(() => [
  { key: 'available', label: 'Status', value: props.record.available ? 'Available' : 'Unavailable' },
  { key: 'source', label: 'Source', value: artifactSource(props.record) },
  { key: 'display_mode', label: 'Display mode', value: artifactDisplayMode(props.record) },
]);
const technicalRows = computed(() => {
  const type = props.record;
  return [
    { key: 'id', label: 'Technical id', value: type.name },
    { key: 'icon', label: 'Icon', value: type.icon.trim() },
    { key: 'default', label: 'Default status', value: type.default_status.trim() },
    { key: 'progress', label: 'In progress status', value: type.in_progress_status.trim() },
    { key: 'streaming', label: 'Supports streaming', value: type.supports_streaming ? 'Yes' : 'No' },
    { key: 'actions', label: 'Actions', value: Object.keys(type.actions).join(', ') },
  ];
});
</script>

<template>
  <DrawerRegion fill rail-label="Artifact details" data-resource-detail="artifacts">
    <AcornStack gap="--acorn-space-lg" class="artifact-detail-main">
      <AcornStack gap="--acorn-space-sm">
        <AcornHeading size="sm"><h3>Description</h3></AcornHeading>
        <AcornText size="md"><p class="artifact-description">{{ record.description?.trim() || 'No description provided.' }}</p></AcornText>
      </AcornStack>
      <section class="artifact-detail-preview" aria-label="Preview">
        <AcornStack gap="--acorn-space-sm" class="artifact-detail-main">
          <AcornHeading size="sm"><h3>Preview</h3></AcornHeading>
          <ArtifactDrawerPreview :key="record.id" :record="record" @dismiss="emit('dismiss')" />
        </AcornStack>
      </section>
    </AcornStack>
    <template #rail>
      <AcornStack gap="--acorn-space-md">
        <AcornHeading size="sm"><h3>Details</h3></AcornHeading>
        <ItemDetailInformation :rows="rows" stacked />
        <slot name="context-details" />
        <AcornDisclosure :key="record.id" label="Technical details" size="sm" content-alignment="edge"
          content-gap="--acorn-space-sm">
          <ItemDetailInformation :rows="technicalRows" stacked />
        </AcornDisclosure>
      </AcornStack>
    </template>
  </DrawerRegion>
</template>

<style scoped>
.artifact-detail-main { block-size: 100%; }
.artifact-detail-preview { flex: 1; min-block-size: 0; }
.artifact-description { white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
