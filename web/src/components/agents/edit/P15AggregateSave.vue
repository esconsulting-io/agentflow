<script setup lang="ts">
// P15 · Aggregate Save and partial completion. Owner: the P15 scene session (docs/workflows/scenes/README.md).
// Placeholder: renders the existing UI it wraps and nothing else. Mounted once per region by
// AgentsWorkspace.vue and create/CreateSceneMounts.vue; use `useAgentScene()` for shared state.
import type { AgentSceneRegion } from "../scene-context";

defineProps<{ region: AgentSceneRegion }>();
</script>

<template>
  <slot />
</template>
