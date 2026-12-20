<script setup lang="ts">
import { AcornLoadingIndicator, AcornStack, AcornViewResult } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "./AcornTypography";

defineProps<{ message: string; view?: boolean }>();
</script>

<template>
  <AcornViewResult v-if="view" :value="{ state: 'loading', heading: message }" />
  <AcornStack v-else class="loading-status" direction="inline" role="status">
    <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
    <AcornText size="sm"><span>{{ message }}</span></AcornText>
  </AcornStack>
</template>

<style scoped>
.loading-status { align-items: center; }
</style>
