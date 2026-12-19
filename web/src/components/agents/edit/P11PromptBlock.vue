<script setup lang="ts">
// P11 · New or edited prompt block. Owner: the P11 scene session (docs/workflows/scenes/README.md).
// Mounted once per region by AgentsWorkspace.vue. Everything P11 shows lives inside P10's Prompt
// Builder, so one mount does the work: `overlays`, which is always there (./P11Blocks.vue places
// "Create block" and the block text field in the builder and renders the new-block form). Every
// other region renders the UI it wraps. P11 has no save of its own: it stages block mutations in
// P10's draft ("builder.composition"), which the page's Save changes sends (lib/agents/scenes/p10.ts).
import type { AgentSceneRegion } from "../scene-context";
import P11Blocks from "./P11Blocks.vue";

defineProps<{ region: AgentSceneRegion }>();
</script>

<template>
  <P11Blocks v-if="region === 'overlays'" />
  <slot v-else />
</template>
