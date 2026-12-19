<script setup lang="ts">
import { computed } from "vue";
import { TablerIcon } from "@esconsulting-io/acorn-ui-vue";
import type { TablerIconName } from "@esconsulting-io/acorn-ui-vue";
import { appIcons, type AppIconName } from "../lib/icons";
import { appIconPaths, type AppSuppliedIconName } from "../lib/app-icon-paths";

const props = defineProps<{ name: AppIconName; icon?: TablerIconName | AppSuppliedIconName; symbolId?: string }>();
const resolvedName = computed(() => props.icon ?? appIcons[props.name]);
// Acorn supplies most icons. The few it does not (starting-prompt icons) are drawn here from the same
// Tabler outline, with the attributes Acorn's TablerIcon gives its own SVG, so both kinds look alike.
const supplied = computed(() => { const icon = resolvedName.value;return icon in appIconPaths ? appIconPaths[icon as keyof typeof appIconPaths] : null; });
</script>

<template>
  <svg v-if="symbolId && supplied" width="0" height="0" aria-hidden="true">
    <symbol :id="symbolId" viewBox="0 0 24 24">
      <path :d="supplied" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
    </symbol>
  </svg>
  <svg v-else-if="supplied" class="app-icon" width="1em" height="1em" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false" :data-acorn-icon="resolvedName" :data-app-icon="name"><path :d="supplied" /></svg>
  <TablerIcon v-else class="app-icon" :name="resolvedName as TablerIconName" :data-app-icon="name" />
</template>

<style scoped>
.app-icon { display: inline-block; flex: 0 0 auto; inline-size: 1em; block-size: 1em; }
</style>
