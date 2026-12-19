<script setup lang="ts">
import { AcornLoadingIndicator, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "./AcornTypography";
import markLight from "../assets/acorn-ai-mark.svg";
import markDark from "../assets/acorn-ai-mark-dark.svg";
</script>

<template>
  <main class="startup-loading">
    <AcornStack class="startup-status" role="status">
      <img class="startup-mark startup-mark-light" :src="markLight" alt="" />
      <img class="startup-mark startup-mark-dark" :src="markDark" alt="" />
      <AcornLoadingIndicator variant="spinner" aria-hidden="true" />
      <AcornText class="startup-announcement"><span>Loading AgentFlow…</span></AcornText>
    </AcornStack>
  </main>
</template>

<style scoped>
.startup-loading {
  display: grid;
  block-size: 100%;
  place-items: center;
}

.startup-status { align-items: center; }
.startup-mark { inline-size: clamp(1.625rem, 6.5vmin, 3rem); }
.startup-mark-dark,
:global(.acorn-neutral-theme[data-theme="dark"] .startup-mark-light) { display: none; }
:global(.acorn-neutral-theme[data-theme="dark"] .startup-mark-dark) { display: block; }

.startup-announcement {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
</style>
