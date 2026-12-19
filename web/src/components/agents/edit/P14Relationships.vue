<script setup lang="ts">
// P14 · Parents and scoped availability. Owner: the P14 scene session (docs/workflows/scenes/README.md).
// Mounted once per region by AgentsWorkspace.vue. P14's own UI lives where the user acts:
//   - the Agents table (AgentsTable.vue with edit/P14Availability.ts): the availability switch saves
//     one scoped binding at once, so the shell's "Change availability?" dialog is not rendered;
//   - the Config page's "Agent relationships" section (edit/P14RelationshipsSection.vue, placed by
//     AgentConfigSection.vue as the last section of its grid): parent choices that save at once.
// The `overlays` mount, which exists on every section of an open agent, holds one thing: while a
// parent write is in flight the page cannot be left or Edit cancelled, as during any save, so its
// answer (a refusal included) always arrives where the user can see it.
// The other regions keep the UI they wrap.
import { onScopeDispose } from "vue";
import type { AgentSceneRegion } from "../scene-context";
import { useP14Parents } from "./P14Parents";

const props = defineProps<{ region: AgentSceneRegion }>();

if (props.region === "overlays") {
  const { scene, stateFor } = useP14Parents(), workspace = scene.workspace;
  const pending = () => { const route = workspace.route.value;return route.kind === "detail" && route.agentId !== null && stateFor(route.agentId).pending; };
  // Nothing of P14's is ever unsaved (each change is sent at once), so the guard never blocks or discards; it only reports busy.
  onScopeDispose(workspace.registerLeaveGuard({ label: "the parent agent change", blocks: () => false, isBusy: pending, discard: () => {} }));
}
</script>

<template>
  <slot v-if="region !== 'availability-dialog'" />
</template>
