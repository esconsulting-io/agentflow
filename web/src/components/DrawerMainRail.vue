<script setup lang="ts">
withDefaults(defineProps<{ stacked: boolean; railLabel?: string }>(), { railLabel: 'Details' });
</script>

<template>
  <div class="drawer-main-rail" :class="{ 'drawer-main-rail-stacked': stacked }">
    <div class="drawer-main-rail-content"><slot name="main" /></div>
    <aside class="drawer-main-rail-aside" :aria-label="railLabel"><slot name="rail" /></aside>
  </div>
</template>

<style scoped>
.drawer-main-rail { display: grid; grid-template-columns: minmax(0, 1fr) 20rem; align-items: start; gap: var(--acorn-space-xl); min-inline-size: 0; padding: var(--acorn-space-md); }
.drawer-main-rail-content, .drawer-main-rail-aside { min-inline-size: 0; }
.drawer-main-rail-stacked { grid-template-columns: minmax(0, 1fr); }
</style>
