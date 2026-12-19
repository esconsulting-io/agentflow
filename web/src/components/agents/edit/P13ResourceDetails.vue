<script setup lang="ts">
import { computed, watch } from "vue";
import { useAgentScene } from "../scene-context";
import { openedResourceDetails } from "./P13Open";
import P13ResourceBody from "./P13ResourceBody.vue";

const scene = useAgentScene();
const opened = computed(() => openedResourceDetails(scene));

function close() {
  const opener = scene.companion.current.value?.returnFocus;
  scene.companion.close({
    returnFocus: false,
    fallback: opener?.isConnected && opener.getClientRects().length ? null : scene.workspace.pageHeading.value,
  });
}

watch([opened, scene.workspace.resources, scene.workspace.resourceState], ([subject, resources, state]) => {
  if (!subject || state !== "ready" || resources?.[subject.section].some(item => item.id === subject.id && item.assigned)) return;
  scene.companion.close({ returnFocus: false, fallback: scene.workspace.pageHeading.value });
});
</script>

<template>
  <P13ResourceBody
    v-if="opened"
    :key="`${opened.section}:${opened.id}`"
    :section="opened.section"
    :resource-id="opened.id"
    :name="opened.name"
    :return-focus="scene.companion.current.value?.returnFocus"
    @close="close"
  />
</template>
