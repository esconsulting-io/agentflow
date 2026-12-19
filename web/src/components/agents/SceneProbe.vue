<script setup lang="ts">
// Renders nothing in the application. The local browser-test server replaces this component with
// tests/browser/probes/SceneProbe.vue so the mount regions and shell seams can be tested before
// a scene uses them. Foundation-owned; scenes never edit or rely on it.
import type { AgentSceneRegion } from "./scene-context";

defineProps<{ region: AgentSceneRegion }>();
</script>

<template>
  <slot />
</template>
