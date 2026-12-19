<script setup lang="ts">
defineProps<{ compact?: boolean }>();
</script>

<template>
  <div class="create-form-sections" :class="{ 'create-form-sections-compact': compact }">
    <slot />
  </div>
</template>

<style scoped>
.create-form-sections {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--acorn-space-xl);
}

.create-form-sections-compact {
  gap: var(--acorn-space-lg);
}
</style>
