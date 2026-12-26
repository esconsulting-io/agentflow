<script setup lang="ts">
import { computed, ref, useId, watch } from "vue";
import { AcornButton, AcornChart, AcornPopover, AcornStack, AcornTabs } from "@es-agentflow/acorn-ui-vue";
import type { AcornChartRef, PopoverOpenChangeDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { CandidateStats, ParetoAxis } from "../../../lib/evaluations/analysis";
import EvaluationChartAward from "./EvaluationChartAward.vue";
import { candidateNameWithoutReasoning } from "./evaluation-format";
import { accuracyFormat, paretoAxes, paretoChart } from "./evaluation-scatter";
import { scatterMarkerAtClick, updateScatterMarkerCursor } from "./scatter-marker-selection";
import "./evaluation-visuals.css";

const props = defineProps<{
  stats: readonly CandidateStats[];
  awaitingScores?: boolean;
  frontier: readonly string[];
  selected: string | null;
  label: (position: number) => string;
  reasoning: (position: number) => string | undefined;
  bestId: string | null;
  log: boolean;
  showLabels: boolean;
  paints: ReadonlyMap<string, string>;
  defaultTarget: number | null;
}>();
const emit = defineEmits<{ select: [id: string] }>();
const plot = ref<AcornChartRef[]>([]);
const keyboardIndex = ref(-1);
const axis = defineModel<ParetoAxis>("axis", { required: true });
const target = defineModel<number | null>("target", { required: true });
const targetOpen = ref(false);
const draftTarget = ref(0);
const sliderId = useId();
const effectiveTarget = computed(() => target.value ?? props.defaultTarget);
const chart = computed(() => paretoChart({
  stats: props.stats, axis: axis.value, log: props.log, target: effectiveTarget.value, frontier: props.frontier,
  selected: props.selected, label: props.label, paints: props.paints, labels: props.showLabels,
}));
const plottedWinner = computed(() => chart.value.value.data.find(point => point.id === props.bestId));
const candidatesById = computed(() => new Map(props.stats.map(item => [item.id, item])));
const bestCandidate = computed(() => props.bestId === null ? undefined : candidatesById.value.get(props.bestId));
function awardModel(id: string) {
  const item = candidatesById.value.get(id)!;
  const label = props.label(item.position), effort = props.reasoning(item.position);
  return {
    model: item.modelId,
    label: item.modelId ? candidateNameWithoutReasoning(label, effort) : label,
    effort: item.modelId ? effort : undefined,
  };
}
const axisChoices = Object.entries(paretoAxes) as [ParetoAxis, typeof paretoAxes[ParetoAxis]][];

watch([axis, () => props.log], () => { keyboardIndex.value = -1; });
function changeTargetEditor(event: CustomEvent<PopoverOpenChangeDetail>) {
  if (event.detail.open) {
    if (effectiveTarget.value === null) return;
    draftTarget.value = effectiveTarget.value;
  }
  targetOpen.value = event.detail.open;
}
function saveTarget() {
  target.value = draftTarget.value;
  targetOpen.value = false;
}
function plotFocusTarget() {
  return plot.value[0]?.element?.shadowRoot?.querySelector<HTMLElement>('[role="figure"]') ?? null;
}
defineExpose({ plotFocusTarget });

function selectPoint(index: number) {
  const id = chart.value.value.data[index]?.id;
  const candidate = id && props.stats.find(item => item.id === id || `frontier-${item.id}` === id);
  if (candidate) emit("select", candidate.id);
}
function selectMark(event: MouseEvent) {
  const selectedRow = chart.value.value.data.findIndex(point => point.id === props.selected);
  const row = scatterMarkerAtClick(event, event.composedPath(), selectedRow);
  if (row !== undefined) selectPoint(row);
}
function selectWithKeyboard(event: KeyboardEvent) {
  const target = event.composedPath()[0];
  if (!(target instanceof HTMLElement) || target.getAttribute("role") !== "figure") return;
  const last = chart.value.value.data.length - 1;
  if (event.key === "Escape") keyboardIndex.value = -1;
  else if (event.key === "Home") keyboardIndex.value = 0;
  else if (event.key === "End") keyboardIndex.value = last;
  else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    const step = event.key === "ArrowLeft" ? -1 : 1;
    keyboardIndex.value = keyboardIndex.value < 0 ? 0 : Math.max(0, Math.min(last, keyboardIndex.value + step));
  } else if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    selectPoint(Math.max(0, keyboardIndex.value));
  }
}
</script>
<template>
  <AcornTabs :value="axis" controlled label="Judged accuracy against" class="evaluation-pareto-tabs"
    @tabs-change-request="axis = ($event.detail.value ?? axis) as ParetoAxis">
    <AcornText size="sm"><span>Judged accuracy against</span></AcornText>
    <div data-acorn-tabs-list="plain" class="evaluation-pareto-measures">
      <button v-for="[id, item] in axisChoices" :key="id" type="button" :data-acorn-tabs-tab="id">{{ item.segment }}</button>
    </div>
    <AcornPopover :open="targetOpen" controlled placement="bottom-end" @popover-open-change="changeTargetEditor">
      <AcornButton size="sm" variant="ghost" class="evaluation-target-button">
        <button type="button" data-acorn-popover-trigger :disabled="effectiveTarget === null">
          <AcornText size="sm"><span>{{ effectiveTarget === null ? "Accuracy target unavailable" : `Edit accuracy target ${effectiveTarget}%` }}</span></AcornText>
          <AppIcon v-if="effectiveTarget !== null" name="action.edit" class="evaluation-target-icon" data-acorn-button-icon="end" />
        </button>
      </AcornButton>
      <div data-acorn-popover-content aria-label="Accuracy target" hidden>
        <AcornStack gap="sm">
          <label :for="sliderId"><AcornText size="sm"><span>Accuracy target {{ draftTarget }}%</span></AcornText></label>
          <!-- eslint-disable-next-line acorn/no-raw-controls -- Acorn does not yet provide a range control. -->
          <input :id="sliderId" v-model.number="draftTarget" class="evaluation-slider" type="range" min="0" max="100" step="1">
          <AcornButton size="sm" variant="primary"><button type="button" @click="saveTarget">Save</button></AcornButton>
        </AcornStack>
      </div>
    </AcornPopover>
    <div data-acorn-tabs-panels class="evaluation-pareto-panels">
      <section v-for="[id] in axisChoices" :key="id" :data-acorn-tabs-panel="id">
        <AcornStack v-if="axis === id" gap="md">
          <AcornText v-if="effectiveTarget !== null && !plottedWinner && bestCandidate" size="sm" tone="secondary" role="status">
            <p>Best at target: {{ label(bestCandidate.position) }}.</p>
          </AcornText>
          <AcornText v-if="!chart.value.data.length" size="sm" role="status">
            <p v-if="awaitingScores">Waiting for scored attempts.</p>
            <p v-else>No candidate has both judged accuracy and {{ paretoAxes[axis].short.toLowerCase() }} data.</p>
          </AcornText>
          <div v-else class="evaluation-pareto-graphic">
            <AcornChart ref="plot" class="evaluation-pareto-plot" :label="`Judged accuracy against ${paretoAxes[axis].label.toLowerCase()} by candidate`" kind="scatter"
              @pointermove="updateScatterMarkerCursor" @pointerleave="updateScatterMarkerCursor"
              :value="chart.value" :config="chart.config" :number-format="accuracyFormat" @click="selectMark" @keydown="selectWithKeyboard" />
            <EvaluationChartAward v-if="plottedWinner" :data="chart.value.data" :winner="plottedWinner" :model="awardModel" />
          </div>
          <div class="evaluation-pareto-legend" role="group" aria-label="Chart legend">
            <div class="evaluation-pareto-provider-columns">
              <div v-for="provider in chart.modelLegend" :key="provider.key" class="evaluation-pareto-provider">
                <AcornText size="sm"><span><strong>{{ provider.label }}</strong></span></AcornText>
                <ul :aria-label="provider.label" role="list">
                  <li v-for="item in provider.models" :key="item.id" class="evaluation-pareto-model">
                    <AppIcon v-if="item.marker" :name="`chart.marker.${item.marker.shape}`" :style="{ fill: item.marker.paint, color: item.marker.paint }" />
                    <AcornText size="sm">
                      <span>{{ item.label }}<span v-if="!item.marker" class="sr-only">, not plotted</span></span>
                    </AcornText>
                  </li>
                </ul>
              </div>
            </div>
            <template v-if="chart.hasFrontierLine || chart.reasoningLegend.length">
              <hr data-acorn-renderer-divider aria-hidden="true">
              <div class="evaluation-pareto-key-row">
                <AcornText v-if="chart.hasFrontierLine" size="xs" tone="secondary">
                  <span class="evaluation-pareto-key-item"><AppIcon name="chart.marker.line" />Frontier</span>
                </AcornText>
                <div v-if="chart.reasoningLegend.length" class="evaluation-pareto-key-row" role="group" aria-label="Reasoning">
                  <AcornText v-for="item in chart.reasoningLegend" :key="item.shape" size="xs" tone="secondary">
                    <span class="evaluation-pareto-key-item"><AppIcon :name="`chart.marker.${item.shape}`" />{{ item.label }}</span>
                  </AcornText>
                </div>
              </div>
            </template>
          </div>
          <AcornText v-if="chart.partial" size="sm" tone="secondary"><p>Some candidates have partial scoring coverage.</p></AcornText>
          <AcornText v-if="chart.omitted && !awaitingScores" size="sm" tone="secondary">
            <p>{{ chart.omitted === 1 ? "1 candidate is" : `${chart.omitted} candidates are` }} not plotted because a value is missing{{ log ? " or zero on a log scale" : "" }}.</p>
          </AcornText>
        </AcornStack>
      </section>
    </div>
  </AcornTabs>
</template>
<style scoped>
.evaluation-pareto-graphic { position: relative; padding-block-start: var(--acorn-space-md); }
.evaluation-pareto-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
}
.evaluation-pareto-panels { inline-size: 100%; }
.evaluation-pareto-measures {
  margin: var(--acorn-space-xs) var(--acorn-space-sm);
  padding-block-end: 0;
}
.evaluation-slider { inline-size: 10rem; }
.evaluation-target-button { --acorn-button-ghost-foreground: var(--acorn-app-foreground); }
.evaluation-target-button .evaluation-target-icon {
  translate: none;
  visibility: hidden;
}
@media (hover: hover) {
  /* stylelint-disable-next-line selector-pseudo-class-disallowed-list -- Reveal only the supplied decorative icon on hover. */
  .evaluation-target-button:hover .evaluation-target-icon { visibility: visible; }
}
.evaluation-pareto-legend { display: grid; gap: var(--acorn-space-sm); }
.evaluation-pareto-provider-columns {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
  gap: var(--acorn-space-md);
}
.evaluation-pareto-provider,
.evaluation-pareto-provider ul {
  display: grid;
  align-content: start;
  gap: var(--acorn-space-xs);
  min-inline-size: 0;
  overflow-wrap: anywhere;
}
.evaluation-pareto-provider ul { list-style: none; margin: 0; padding: 0; }
.evaluation-pareto-model {
  display: grid;
  grid-template-columns: 1em minmax(0, 1fr);
  align-items: baseline;
  gap: var(--acorn-space-xs);
}
.evaluation-pareto-model acorn-text { grid-column: 2; }
.evaluation-pareto-key-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--acorn-space-xs) var(--acorn-space-md);
}
.evaluation-pareto-key-item { display: flex; align-items: center; gap: var(--acorn-space-xs); }
</style>
