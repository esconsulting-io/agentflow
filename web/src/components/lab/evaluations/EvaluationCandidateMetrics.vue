<script setup lang="ts">
import { computed } from "vue";
import { AcornInformationList, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import type { CandidateStats } from "../../../lib/evaluations/analysis";
import { formatCount, formatRatio, formatSeconds, formatUsd, readable } from "./evaluation-format";

const props = defineProps<{ stats: CandidateStats; summary?: boolean }>();
const tokenUsage = computed(() => {
  const tokens = props.stats.tokenSplit;
  if (!tokens) return null;
  const parts = [
    { label: "Input", value: tokens.input }, { label: "Output", value: tokens.output },
    { label: "Reasoning", value: tokens.reasoning }, { label: "Cached", value: tokens.cached },
  ];
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  if (total <= 0) return null;
  return {
    total,
    attempts: tokens.attempts,
    breakdown: parts.filter(part => part.value > 0).map(part => `${part.label} ${formatCount(part.value)}`).join(" · "),
  };
});
</script>

<template>
  <AcornStack gap="sm">
  <AcornInformationList layout="stacked" separators="none">
    <dl v-if="summary" aria-label="Candidate performance">
      <div>
        <dt>Judged accuracy</dt>
        <dd>{{ formatRatio(stats.accuracy) }}<span v-if="stats.scored !== null && stats.planned !== null"> · {{ stats.scored }} of {{ stats.planned }} scored</span></dd>
      </div>
      <div><dt>Cost per attempt</dt><dd>{{ formatUsd(stats.costPerAttempt) }}</dd></div>
      <div><dt>Average latency</dt><dd>{{ formatSeconds(stats.latencyMean) }}</dd></div>
      <div><dt>Tokens per attempt</dt><dd>{{ formatCount(stats.tokensPerAttempt) }}</dd></div>
    </dl>
    <dl v-else aria-label="Candidate overview">
      <slot name="configuration" />
      <div><dt>Judged accuracy</dt><dd>{{ formatRatio(stats.accuracy) }}<template v-if="stats.interval"> ({{ formatRatio(stats.interval.low, 0) }}–{{ formatRatio(stats.interval.high, 0) }}, n = {{ stats.judged }})</template></dd></div>
      <div v-if="stats.taskSuccess !== null"><dt>Task success</dt><dd>{{ formatRatio(stats.taskSuccess) }}</dd></div>
      <div><dt>Cost per attempt</dt><dd>{{ formatUsd(stats.costPerAttempt) }} · {{ formatUsd(stats.totalCost) }} so far</dd></div>
      <div><dt>Latency</dt><dd>p50 {{ formatSeconds(stats.latencyP50) }} · p90 {{ formatSeconds(stats.latencyP90) }}</dd></div>
      <div><dt>Calls per attempt</dt><dd>{{ formatCount(stats.llmCallsPerAttempt, 1) }} model · {{ formatCount(stats.toolCallsPerAttempt, 1) }} tool</dd></div>
      <div v-if="stats.scored !== null"><dt>Scored</dt><dd>{{ stats.scored }} of {{ stats.planned ?? "—" }}</dd></div>
      <div v-if="tokenUsage || stats.tokensPerAttempt !== null">
        <dt>Tokens per attempt</dt>
        <dd>
          {{ formatCount(tokenUsage?.total ?? stats.tokensPerAttempt) }}
          <template v-if="tokenUsage"> over {{ formatCount(tokenUsage.attempts) }} {{ tokenUsage.attempts === 1 ? "attempt" : "attempts" }}</template>
        </dd>
      </div>
      <div v-if="tokenUsage"><dt>Token breakdown</dt><dd>{{ tokenUsage.breakdown }}</dd></div>
    </dl>
  </AcornInformationList>
  <template v-if="!summary && stats.errorsByCategory.length">
    <AcornHeading size="sm"><h5>Errors by category</h5></AcornHeading>
    <ul class="evaluation-candidate-errors">
      <li v-for="item in stats.errorsByCategory" :key="item.category"><AcornText size="sm"><span>{{ readable(item.category) }} · {{ item.count }}</span></AcornText></li>
    </ul>
  </template>
  </AcornStack>
</template>

<style scoped>
.evaluation-candidate-errors { margin: 0; padding-inline-start: var(--acorn-space-md); }
</style>
