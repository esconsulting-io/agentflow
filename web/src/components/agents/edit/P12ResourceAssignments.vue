<script setup lang="ts">
// P12 · Existing resource assignments and recovery. Owner: the P12 scene session (docs/workflows/scenes/README.md).
// In `detail-resources` it renders the wrapped AgentResourcesCollection / AgentResourcesSection, which P12
// rebuilt on edit/P12Assignments.vue. The Manage assignments dialog it wraps in `assignments-dialog`
// is not rendered: assignment is immediate, so nothing opens that dialog any more.
import type { AgentSceneRegion } from "../scene-context";

const props = defineProps<{ region: AgentSceneRegion }>();
</script>

<template>
  <slot v-if="props.region !== 'assignments-dialog'" />
</template>
