<script setup lang="ts">
import { AcornBox } from '@es-agentflow/acorn-ui-vue';

defineProps<{ railLabel?: string; fill?: boolean; flush?: boolean }>();
</script>

<template>
  <div v-if="$slots.rail" class="drawer-region" :class="{ 'drawer-region-fill': fill }" data-drawer-region="split">
    <div class="drawer-region-grid">
      <AcornBox inset="md" class="drawer-region-main"><slot /></AcornBox>
      <aside :aria-label="railLabel">
        <AcornBox inset="md"><slot name="rail" /></AcornBox>
      </aside>
    </div>
  </div>
  <AcornBox v-else :inset="flush ? 'none' : 'md'" data-drawer-region="single" :class="{ 'drawer-region-fill': fill }"><slot /></AcornBox>
</template>

<style scoped>
.drawer-region {
  container-type: inline-size;
  min-inline-size: 0;
}

.drawer-region-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: var(--acorn-space-md);
}

.drawer-region-main, aside {
  min-inline-size: 0;
}

.drawer-region-fill,
.drawer-region-fill > .drawer-region-grid,
.drawer-region-fill .drawer-region-main {
  block-size: 100%;
  min-block-size: 0;
}

.drawer-region-fill > .drawer-region-grid {
  grid-template-rows: minmax(100%, auto) auto;
}

@container (min-width: 45rem) {
  [data-drawer-region="split"] > .drawer-region-grid {
    direction: ltr;
    grid-template-columns: minmax(0, 1fr) 20rem;
  }

  .drawer-region-fill > .drawer-region-grid {
    grid-template-rows: minmax(0, 1fr);
  }

  [data-drawer-region="split"]:dir(rtl) > .drawer-region-grid > * {
    direction: rtl;
  }
}
</style>
