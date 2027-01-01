<script setup lang="ts">
import { AcornLoadingIndicator, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "./AcornTypography.js";

defineProps<{ message: string }>();
</script>

<template>
  <AcornStack class="loading-status" direction="inline" role="status">
    <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
    <AcornText size="sm"><span>{{ message }}</span></AcornText>
  </AcornStack>
</template>

<style scoped>
.loading-status { align-items: center; }
</style>
