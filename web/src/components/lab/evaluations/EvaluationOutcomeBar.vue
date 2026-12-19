<script setup lang="ts">
import { computed } from "vue";
import type { OutcomeCounts } from "../../../lib/evaluations/analysis";
import { outcomeLabels, outcomeOrder } from "./evaluation-format";
import "./evaluation-visuals.css";

const props = defineProps<{ counts: OutcomeCounts; label: string; size?: "sm" | "md" }>();
const total = computed(() => outcomeOrder.reduce((sum, outcome) => sum + props.counts[outcome], 0));
const segments = computed(() => outcomeOrder.filter(outcome => props.counts[outcome] > 0)
  .map(outcome => ({ outcome, share: props.counts[outcome] / total.value })));
const description = computed(() => `${props.label}: ` + (total.value
  ? outcomeOrder.filter(outcome => props.counts[outcome] > 0).map(outcome => `${props.counts[outcome].toLocaleString()} ${outcomeLabels[outcome].toLowerCase()}`).join(", ")
  : "no attempts"));
</script>
<template>
  <div class="evaluation-outcome-bar evaluation-outcome-track" :data-size="size ?? 'md'" role="img" :aria-label="description">
    <span v-for="segment in segments" :key="segment.outcome" class="evaluation-outcome-segment evaluation-outcome-mark" :data-outcome="segment.outcome"
      :style="{ flexGrow: segment.share }"></span>
  </div>
</template>
<style scoped>
.evaluation-outcome-bar { display: flex; overflow: hidden; block-size: 0.625rem; }
.evaluation-outcome-bar[data-size="sm"] { block-size: 0.375rem; }
.evaluation-outcome-segment { flex-basis: 0; min-inline-size: 2px; }
</style>
