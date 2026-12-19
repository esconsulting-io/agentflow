<script setup lang="ts">
import { AcornLoadingIndicator, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";

defineProps<{ message: string; decorative?: boolean }>();
</script>

<template>
  <AcornStack class="collection-loading-state" :role="decorative ? undefined : 'status'" :aria-hidden="decorative || undefined">
    <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
    <AcornText size="sm"><p>{{ message }}</p></AcornText>
  </AcornStack>
</template>

<style scoped>
.collection-loading-state {
  min-block-size: 280px;
  align-items: center;
  justify-content: center;
}
</style>
