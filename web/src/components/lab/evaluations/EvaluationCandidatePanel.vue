<script setup lang="ts">
import { computed, ref, useId } from "vue";
import { AcornBadge, AcornBox, AcornButton, AcornModelChip, AcornStack, AcornTooltip } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { CandidateStats, ParetoAxis } from "../../../lib/evaluations/analysis";
import { axisValue } from "../../../lib/evaluations/analysis";
import EvaluationCandidateMetrics from "./EvaluationCandidateMetrics.vue";
import { paretoAxes } from "./evaluation-scatter";
import { candidateIdentity } from "./evaluation-format";

const props = defineProps<{
  stats: CandidateStats; axis: ParetoAxis; onFrontier: boolean; bestAtTarget: boolean; dominatedBy: CandidateStats | undefined;
  label: (position: number) => string; reasoning: string | undefined;
}>();
const emit = defineEmits<{ failures: [position: number]; details: [position: number, opener: HTMLElement]; close: [] }>();
const headingId = useId();
const heading = ref<HTMLElement | null>(null);
const detailsButton = ref<HTMLButtonElement | null>(null);
defineExpose({ focusHeading: () => heading.value?.focus(), detailsButton });
const failures = computed(() => props.stats.counts.fail + props.stats.counts.error);
const better = computed(() => props.axis === "cost" ? "cheaper" : props.axis === "latency" ? "faster" : "lighter on tokens");
const frontierExplanation = computed(() => {
  if (props.stats.accuracy === null || axisValue(props.stats, props.axis) === null || props.dominatedBy) return undefined;
  if (props.onFrontier) return `No candidate is both ${better.value} and at least as accurate.`;
  return `Ties another frontier candidate on accuracy and ${paretoAxes[props.axis].short.toLowerCase()}.`;
});
function dismissOnEscape(event: KeyboardEvent) {
  if (event.defaultPrevented || event.composedPath().some(target =>
    target instanceof Element && target.hasAttribute("data-acorn-menu-content"))) return;
  event.stopPropagation();
  event.preventDefault();
  emit("close");
}
</script>
<template>
  <AcornBox inset="md" class="evaluation-candidate-panel" role="region" :aria-labelledby="headingId" @keydown.esc="dismissOnEscape">
    <AcornStack gap="sm">
      <div class="candidate-quick-heading">
        <div class="candidate-quick-identity">
          <AcornHeading size="md">
            <h4 :id="headingId" ref="heading" tabindex="-1">
              <AcornModelChip v-if="stats.modelId" :key="stats.position" :model="stats.modelId" :label="candidateIdentity(label(stats.position), reasoning).modelLabel"
                :reasoning-effort="reasoning" presentation="inline" overflow="wrap" />
              <template v-else>{{ label(stats.position) }}</template>
            </h4>
          </AcornHeading>
          <slot name="configuration-menu" />
        </div>
        <AcornButton variant="ghost" size="icon-sm">
          <button type="button" aria-label="Close quick view" @click="$emit('close')"><AppIcon name="action.close" data-acorn-button-icon="start" /></button>
        </AcornButton>
      </div>
      <AcornText v-if="!stats.modelId && reasoning" size="sm" tone="secondary"><span>Reasoning {{ reasoning }}</span></AcornText>
      <div v-if="bestAtTarget || frontierExplanation" class="evaluation-candidate-panel-line">
        <AcornBadge v-if="bestAtTarget" size="sm" tone="success">
          <AppIcon name="chart.best-at-target" data-acorn-badge-media />
          <span data-acorn-badge-label>Best at target</span>
        </AcornBadge>
        <AcornTooltip v-if="frontierExplanation">
          <AcornButton variant="ghost" size="xs">
            <button type="button" data-acorn-tooltip-toggle>
              <AcornBadge size="sm" tone="success">On frontier</AcornBadge>
            </button>
          </AcornButton>
          <template #content><span>{{ frontierExplanation }}</span></template>
        </AcornTooltip>
      </div>
      <EvaluationCandidateMetrics :stats="stats" summary />
      <div class="evaluation-candidate-panel-line">
        <AcornButton v-if="failures" variant="secondary" size="sm"><button type="button" @click="$emit('failures', stats.position)">Review {{ failures }} {{ failures === 1 ? "failure" : "failures" }}</button></AcornButton>
        <AcornButton variant="primary" size="sm"><button ref="detailsButton" type="button" @click="$emit('details', stats.position, $event.currentTarget as HTMLElement)">View full details</button></AcornButton>
      </div>
      <slot name="configuration-form" />
    </AcornStack>
  </AcornBox>
</template>
<style scoped>
.evaluation-candidate-panel { min-inline-size: 0; }
.evaluation-candidate-panel-line { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
.candidate-quick-heading { display: flex; align-items: start; justify-content: space-between; gap: var(--acorn-space-sm); overflow-wrap: anywhere; }
.candidate-quick-identity { display: flex; align-items: center; gap: var(--acorn-space-xs); min-inline-size: 0; }
</style>
