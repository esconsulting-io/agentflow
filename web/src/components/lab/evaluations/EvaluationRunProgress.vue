<script setup lang="ts">
import { computed } from "vue";
import { AcornContentSection, AcornInlineAlert, AcornMetricGrid, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import MetricCard from "../../reports/MetricCard.vue";
import type { Run } from "../../../lib/evaluations/contracts";
import type { RunProgress } from "../../../lib/evaluations/analysis";
import type { RunAttemptOutcome } from "../../../lib/evaluations/state";
import { formatRemaining, outcomeLabels } from "./evaluation-format";
import "./evaluation-visuals.css";

const props = defineProps<{
  run: Run; progress: RunProgress; activity?: string;
}>();
defineEmits<{ outcome: [outcome: RunAttemptOutcome] }>();
const outcomeMetricLabels = { pass: "Passed attempts", fail: "Failed attempts", error: "Errors", pending: "Pending", running: "Running", unjudged: "Not judged" } as const;
const runOutcomeOrder = ["pass", "fail", "error", "pending", "running", "unjudged"] as const;
const agreement = computed(() => props.run.questions.every(q => q.turns[0]?.reviewed_turn_count)
  ? { pass: "Agreed", fail: "Disagreed" } : undefined);
const metrics = computed(() => runOutcomeOrder.filter(outcome => props.progress.counts[outcome] > 0).map(outcome => ({
  outcome,
  label: agreement.value && (outcome === "pass" || outcome === "fail") ? agreement.value[outcome] : outcome === "error" || outcome === "pending" ? outcomeMetricLabels[outcome] : outcomeLabels[outcome],
  accessibleLabel: agreement.value && (outcome === "pass" || outcome === "fail") ? agreement.value[outcome] : outcomeMetricLabels[outcome],
  count: props.progress.counts[outcome].toLocaleString(),
})));
const runBanners = {
  queued: { label: "Run queued", tone: "info" },
  running: { label: "Run in progress", tone: "info" },
  failed: { label: "Run failed", tone: "critical" },
  cancelled: { label: "Run cancelled", tone: "warning" },
} as const;
</script>
<template>
  <AcornContentSection role="region" aria-label="Run progress">
    <AcornStack>
      <AcornInlineAlert v-if="run.status !== 'completed'" :tone="runBanners[run.status].tone" announcement="polite">
        <div data-acorn-inline-alert-message><p><strong>{{ runBanners[run.status].label }}</strong></p></div>
      </AcornInlineAlert>
      <AcornInlineAlert v-else-if="progress.scored < progress.total && !progress.counts.running && !progress.counts.pending" tone="warning" announcement="polite">
        <p data-acorn-inline-alert-message>{{ progress.scored ? "Scoring incomplete" : "No scores available" }}</p>
      </AcornInlineAlert>
      <div v-if="activity || progress.etaSeconds !== null" class="evaluation-run-progress-line">
        <AcornText v-if="activity" size="sm" tone="secondary"><span>{{ activity }}</span></AcornText>
        <AcornText v-if="progress.etaSeconds !== null" size="sm" tone="secondary"><span>{{ formatRemaining(progress.etaSeconds) }} left at the current rate</span></AcornText>
      </div>
      <AcornMetricGrid surface="cards" role="group" aria-label="Attempt outcomes">
        <MetricCard v-for="metric in metrics" :key="metric.outcome" tile :info="null"
          :label="metric.label" :value="metric.count" :action-label="`${metric.accessibleLabel}, ${metric.count}`"
          :action-opens-dialog="false" @inspect="$emit('outcome', metric.outcome)">
          <template #leading>
            <span class="evaluation-metric-dot evaluation-outcome-mark" :data-outcome="metric.outcome" aria-hidden="true"></span>
          </template>
        </MetricCard>
      </AcornMetricGrid>
    </AcornStack>
  </AcornContentSection>
</template>
<style scoped>
.evaluation-run-progress-line { display: flex; flex-wrap: wrap; align-items: center; column-gap: var(--acorn-space-lg); row-gap: var(--acorn-space-xs); }
</style>
