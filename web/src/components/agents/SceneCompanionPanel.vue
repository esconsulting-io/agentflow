<script setup lang="ts">
// The details Panel a scene opens in the root split's companion pane (scene.companion.open).
// Foundation-owned. Its root is the Panel element itself, so SplitLayout can slot it.
import { nextTick, ref, watch } from "vue";
import { AcornPanel } from "@esconsulting-io/acorn-ui-vue";
import type { AcornPanelRef } from "@esconsulting-io/acorn-ui-vue";
import SceneProbe from "./SceneProbe.vue";
import { useAgentScene } from "./scene-context";
import type { SceneCompanion } from "./scene-context";
import P12ResourceAssignments from "./edit/P12ResourceAssignments.vue";

const props = defineProps<{ companion: SceneCompanion }>();
const scene = useAgentScene();
const panel = ref<AcornPanelRef | null>(null);
// Each time a companion opens, focus moves to the heading its owner rendered in the header slot.
watch(() => props.companion, async () => {
  await nextTick();
  const heading = panel.value?.element?.querySelector<HTMLElement>(':scope > [slot="header"] :is(h1, h2, h3, h4, h5, h6), :scope > :is(h1, h2, h3, h4, h5, h6)[slot="header"]');
  if (!heading) return;
  if (!heading.hasAttribute("tabindex")) heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
}, { immediate: true, flush: "post" });
</script>

<template>
  <AcornPanel ref="panel" id="agent-scene-companion-panel" :label="companion.label" dismiss-action="close" :dismiss-label="companion.dismissLabel" @panel-dismiss-request="scene.companion.close()">
    <P12ResourceAssignments region="companion-panel" /><SceneProbe region="companion-panel" />
  </AcornPanel>
</template>
