<script setup lang="ts">
import { AcornCodeViewer } from "@esconsulting-io/acorn-ui-vue";
import "./evaluation-visuals.css";

defineProps<{ content: string; label: string; tone?: "expected" | "pass" | "fail" | "error" | "neutral" }>();
</script>
<template>
  <div class="evaluation-answer-block" :data-tone="tone ?? 'expected'">
    <AcornCodeViewer :content="content" language="plaintext" :label="label" wrap :show-header="false" :show-copy="false" :line-numbers="false" />
  </div>
</template>
