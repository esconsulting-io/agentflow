<script setup lang="ts">
import { AcornLoadingIndicator } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "./AcornTypography";
import { holdStartupWhile } from "../composables/startup-readiness";

defineOptions({ inheritAttrs: false });
holdStartupWhile(() => true);
</script>

<template>
  <div class="page-loading-state" role="status">
    <span class="page-loading-label">
      <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
      <AcornText size="md" tone="secondary"><span>Loading...</span></AcornText>
    </span>
  </div>
</template>

<style>
.page-loading-area { position: relative; }

.page-loading-state {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  pointer-events: none;
}

.page-loading-label {
  display: inline-flex;
  align-items: center;
  gap: var(--acorn-space-sm);
}
</style>
