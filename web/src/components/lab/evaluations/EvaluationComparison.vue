<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { AcornButton, AcornCard, AcornCheckbox, AcornPopover, AcornReportCard, AcornSplitLayout, AcornStack } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { Report, Run } from "../../../lib/evaluations/contracts";
import type { CandidateStats, ParetoAxis, QuestionDifficulty } from "../../../lib/evaluations/analysis";
import { baselinePosition, bestAtTarget, defaultTarget, dominatedBy, paretoFrontier } from "../../../lib/evaluations/analysis";
import { settleToolsFocus } from "../../../lib/tools-focus";
import { judgedAccuracyDefinition, taskSuccessDefinition } from "./evaluation-format";
import { highlightPaints, paretoAxes } from "./evaluation-scatter";
import EvaluationAttemptMatrix from "./EvaluationAttemptMatrix.vue";
import EvaluationCandidatePanel from "./EvaluationCandidatePanel.vue";
import EvaluationSettingsDrawer from "./EvaluationSettingsDrawer.vue";
import EvaluationLeaderboard from "./EvaluationLeaderboard.vue";
import EvaluationParetoChart from "./EvaluationParetoChart.vue";

const props = defineProps<{
  run: Run; report: Report; stats: readonly CandidateStats[]; difficulty: readonly QuestionDifficulty[]; selectedAttemptId?: string;
  detailsPosition?: number;
  label: (position: number) => string; reasoning: (position: number) => string | undefined;
}>();
const emit = defineEmits<{
  candidate: [position: number, opener: HTMLElement]; configuration: [position: number | null, warning: string];
  changes: [change: string, position: number]; failures: [position: number]; "open-attempt": [attemptId: string, opener: HTMLElement];
}>();
const axis = ref<ParetoAxis>("cost"), log = ref(true), target = ref<number | null>(null);
const showLabels = ref(false);
const baseline = ref<string | null>(null), chosen = ref<string | null>(null);
const settingsOpen = ref(false);
const quickOpen = ref(true);
const plot = ref<InstanceType<typeof EvaluationParetoChart> | null>(null);
const quickPanel = ref<InstanceType<typeof EvaluationCandidatePanel> | null>(null);
const frontier = computed(() => paretoFrontier(props.stats, axis.value));
const fallbackTarget = computed(() => defaultTarget(props.stats));
const effectiveTarget = computed(() => target.value ?? fallbackTarget.value);
const paints = computed(() => highlightPaints(props.stats, axis.value, log.value, frontier.value));
const best = computed(() => effectiveTarget.value === null ? undefined : bestAtTarget(props.stats, axis.value, effectiveTarget.value));
const highest = computed(() => [...props.stats].sort((a, b) => (b.accuracy ?? -1) - (a.accuracy ?? -1) || a.position - b.position)[0]);
const selected = computed(() => props.stats.find(item => item.id === chosen.value) ?? highest.value);
watch(() => props.stats.length > 1 ? props.stats.find(item => item.position === baselinePosition(props.run))?.id : undefined,
  id => { baseline.value = id ?? null; }, { immediate: true });
function openQuickView(id: string) {
  chosen.value = id;
  quickOpen.value = true;
  void nextTick(() => quickPanel.value?.focusHeading());
}
function closeQuickView() {
  quickOpen.value = false;
  void nextTick(() => settleToolsFocus(plot.value?.plotFocusTarget(), true, () => !quickOpen.value));
}
const rowSelection = computed(() => props.detailsPosition === undefined
  ? (props.run.status === "queued" ? null : selected.value?.id ?? null) : props.stats.find(item => item.position === props.detailsPosition)?.id ?? null);
function warning(position: number) {
  const item = props.stats.find(row => row.position === position);
  const quality = item?.taskSuccess ?? item?.accuracy ?? null;
  const goal = effectiveTarget.value;
  return goal !== null && quality !== null && quality * 100 < goal
    ? `${Math.round(quality * 100)}% ${item?.taskSuccess !== null ? "task success" : "accuracy"} is below the ${goal}% target.` : "";
}
const agreement = computed(() => props.run.questions.every(q => q.turns[0]?.reviewed_turn_count));
const showChart = computed(() => !agreement.value && props.stats.length > 1 && props.stats.some(item => item.accuracy !== null));
const quickVisible = computed(() => quickOpen.value && selected.value !== undefined && props.detailsPosition === undefined);
watch(() => props.detailsPosition, (position, previous) => {
  if (position !== undefined) {
    chosen.value = props.stats.find(item => item.position === position)?.id ?? null;
    quickOpen.value = true;
    return;
  }
  if (previous === undefined) return;
  const opener = quickPanel.value?.detailsButton;
  void settleToolsFocus(opener, true, () => quickVisible.value && selected.value?.position === previous,
    [opener?.closest("acorn-card")?.querySelector<HTMLElement>("acorn-chart")]);
}, { flush: "post" });
const configurationPosition = computed(() => quickVisible.value ? selected.value?.position ?? null : null);
const configurationWarning = computed(() => configurationPosition.value === null ? "" : warning(configurationPosition.value));
watch([configurationPosition, configurationWarning], ([position, qualityWarning]) => {
  emit("configuration", position, qualityWarning);
}, { immediate: true });
</script>
<template>
  <AcornStack v-if="stats.length" class="candidate-comparison">
    <AcornCard v-if="showChart" body-inset="flush">
      <AcornSplitLayout class="evaluation-overview-split" :view="quickVisible ? 'split' : 'primary'" :resizable="false"
        :bounds="{ primaryMin: 512, companionMin: 256, companionMax: 320 }"
        primary-label="Model performance chart" companion-label="Candidate quick view">
        <template #primary>
          <AcornReportCard variant="chart" borderless role="region" aria-labelledby="candidate-comparison-heading">
            <div slot="heading" class="evaluation-performance-heading">
              <AcornHeading size="lg"><h3 id="candidate-comparison-heading">Model performance</h3></AcornHeading>
              <AcornPopover placement="bottom-start">
                <AcornButton variant="ghost" size="icon-sm">
                  <button type="button" aria-label="Show chart explanation" data-acorn-popover-trigger>
                    <AppIcon name="status.info" data-acorn-button-icon="start" />
                  </button>
                </AcornButton>
                <div data-acorn-popover-content class="evaluation-performance-info" aria-label="About model performance" hidden>
                  <AcornText size="sm">
                    <p>Colored points are on the frontier or have the highest judged accuracy or {{ paretoAxes[axis].short.toLowerCase() }}. {{ judgedAccuracyDefinition }} {{ taskSuccessDefinition }} Cost and tokens are averages per attempt. Latency is the median for completed attempts.</p>
                  </AcornText>
                </div>
              </AcornPopover>
            </div>
            <AcornPopover slot="actions" placement="bottom-end">
              <AcornButton variant="secondary" size="icon-sm">
                <button type="button" aria-label="Chart options" data-acorn-popover-trigger>
                  <AppIcon name="action.more" data-acorn-button-icon="start" />
                </button>
              </AcornButton>
              <div data-acorn-popover-content aria-label="Chart options" hidden>
                <AcornStack gap="xs">
                  <AcornCheckbox variant="compact"><label><input v-model="log" type="checkbox">Log scale</label></AcornCheckbox>
                  <AcornCheckbox variant="compact"><label><input v-model="showLabels" type="checkbox">Show labels</label></AcornCheckbox>
                </AcornStack>
              </div>
            </AcornPopover>
            <EvaluationParetoChart ref="plot" v-model:axis="axis" v-model:target="target"
                :log="log" :show-labels="showLabels" :stats="stats" :frontier="frontier"
                :selected="selected?.id ?? null" :label="label" :reasoning="reasoning" :paints="paints" :default-target="fallbackTarget"
                :best-id="best?.id ?? null" @select="openQuickView" />
          </AcornReportCard>
        </template>
        <template #companion>
          <div v-if="selected">
            <EvaluationCandidatePanel ref="quickPanel" :stats="selected" :axis="axis" :on-frontier="frontier.includes(selected.id)"
                  :best-at-target="selected.id === best?.id" :dominated-by="dominatedBy(stats, selected.id, axis)"
                  :label="label" :reasoning="reasoning(selected.position)"
                  @failures="emit('failures', $event)"
                  @close="closeQuickView" @details="(position, opener) => emit('candidate', position, opener)">
              <template #configuration-menu><slot name="configuration-menu" /></template>
              <template #configuration-form><slot name="configuration-form" /></template>
            </EvaluationCandidatePanel>
          </div>
        </template>
      </AcornSplitLayout>
    </AcornCard>
    <EvaluationLeaderboard :running="run.status === 'running'" :queued="run.status === 'queued'" :agreement="agreement" :questions="run.questions.length / (run.trials_per_question ?? 1)" :summary="run.repetition_summary" @changes="(change, position) => emit('changes', change, position)" v-model:baseline="baseline" :axis="axis" :stats="stats" :frontier="frontier" :best-value="best?.id ?? null" :target="effectiveTarget"
      :selected="rowSelection" :label="label" :reasoning="reasoning"
      @candidate="(position, opener) => emit('candidate', position, opener)">
      <template #actions>
        <AcornButton v-if="stats.length > 1" variant="secondary" size="sm">
          <button type="button" @click="settingsOpen = true">Compare settings</button>
        </AcornButton>
        <slot v-else-if="!agreement && run.agent_configuration" name="configuration-menu" />
      </template>
    </EvaluationLeaderboard>
    <EvaluationSettingsDrawer v-if="settingsOpen" :run="run" :baseline="baseline" :label="label" @close="settingsOpen = false" />
    <slot v-if="stats.length === 1 && !agreement && run.agent_configuration" name="configuration-form" />
    <EvaluationAttemptMatrix v-if="!agreement && stats.length > 1" :run="run" :stats="stats" :difficulty="difficulty" :selected-attempt-id="selectedAttemptId"
      :label="label" :reasoning="reasoning" @open-attempt="(id, opener) => emit('open-attempt', id, opener)" />
  </AcornStack>
</template>
<style scoped>
.candidate-comparison { container-type: inline-size; }
.evaluation-performance-heading { display: flex; align-items: center; gap: var(--acorn-space-xs); }
.evaluation-performance-info { inline-size: min(22rem, calc(100vw - var(--acorn-space-lg))); }
.evaluation-overview-split { block-size: auto; }
</style>
