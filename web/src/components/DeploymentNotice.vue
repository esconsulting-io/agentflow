<script setup lang="ts">
import { AcornBox, AcornInlineAlert } from "@esconsulting-io/acorn-ui-vue";

defineProps<{ text: string }>();
</script>

<template>
  <aside aria-label="Site notice">
    <AcornBox inset="sm">
      <AcornInlineAlert tone="info"><div data-acorn-inline-alert-message><p>{{ text }}</p></div></AcornInlineAlert>
    </AcornBox>
  </aside>
</template>
