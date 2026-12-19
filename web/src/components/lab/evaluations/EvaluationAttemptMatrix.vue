<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { AcornCard, AcornModelChip, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import type { CandidateStats, QuestionDifficulty } from "../../../lib/evaluations/analysis";
import { worstOutcome } from "../../../lib/evaluations/analysis";
import type { Attempt, Run } from "../../../lib/evaluations/contracts";
import { attemptOutcome, runAttemptOutcome } from "../../../lib/evaluations/state";
import type { RunAttemptOutcome } from "../../../lib/evaluations/state";
import { candidateIdentity, formatRatio, outcomeLabels, outcomeOrder } from "./evaluation-format";
import "./evaluation-visuals.css";

const props = defineProps<{
  run: Run; stats: readonly CandidateStats[]; difficulty: readonly QuestionDifficulty[]; selectedAttemptId?: string;
  label: (position: number) => string; reasoning: (position: number) => string | undefined;
}>();
const emit = defineEmits<{ "open-attempt": [attemptId: string, opener: HTMLElement] }>();
const identities = computed(() => new Map(props.stats.map(item => [item.id,
  candidateIdentity(props.label(item.position), item.modelId ? props.reasoning(item.position) : undefined),
])));
const keyItems = [...outcomeOrder.map(outcome => ({ outcome, label: outcomeLabels[outcome] })), { outcome: "pending", label: outcomeLabels.pending }, { outcome: "none", label: "No attempt" }];
const rows = computed(() => [...props.stats].sort((a, b) => (b.accuracy ?? -1) - (a.accuracy ?? -1) || a.position - b.position));
const questionsById = computed(() => new Map(props.run.questions.map(question => [question.id, question])));
const columns = computed(() => props.difficulty.flatMap(item => {
  const question = questionsById.value.get(item.questionId);
  if (!question) return [];
  const number = question.position + 1;
  const rateLabel = item.rate === null ? "Pass rate unavailable" : `${formatRatio(item.rate)} pass rate`;
  return [{ ...item, number, rateLabel: `Question ${number}: ${rateLabel}` }];
}));
function judgedAccuracyLabel(rate: number | null) {
  return rate === null ? "Judged accuracy unavailable" : `${formatRatio(rate)} judged accuracy`;
}
interface Cell { outcome: RunAttemptOutcome; attempts: Attempt[]; latest: Attempt }
const cells = computed(() => {
  const map = new Map<string, Cell>();
  for (const question of props.run.questions) {
    const grouped = new Map<number, Attempt[]>();
    for (const attempt of question.candidate_attempts) {
      const list = grouped.get(attempt.candidate_position);
      if (list) list.push(attempt); else grouped.set(attempt.candidate_position, [attempt]);
    }
    for (const [position, attempts] of grouped) {
      const latest = attempts.reduce((best, item) => item.attempt_number > best.attempt_number ? item : best);
      const outcome = worstOutcome(attempts.map(item => attemptOutcome(item)))!;
      const marker = outcome === "running" && attempts.every(item => runAttemptOutcome(item) === "pending") ? "pending" : outcome;
      map.set(`${position}:${question.id}`, { outcome: marker, attempts, latest });
    }
  }
  return map;
});
const cellFor = (row: number, column: number) => {
  const candidate = rows.value[row], question = columns.value[column];
  return candidate && question ? cells.value.get(`${candidate.position}:${question.questionId}`) : undefined;
};
function cellLabel(row: number, column: number) {
  const candidate = rows.value[row]!, question = columns.value[column]!, cell = cellFor(row, column);
  if (!cell) return `${props.label(candidate.position)}, question ${question.number}: no attempt`;
  const count = cell.attempts.length > 1 ? ` (${cell.attempts.length} attempts, worst shown)` : "";
  return `${props.label(candidate.position)}, question ${question.number}: ${outcomeLabels[cell.outcome].toLowerCase()}${count}`;
}

const scroller = ref<HTMLElement | null>(null);
const overflowing = ref(false), scrolled = ref(false);
function measure() {
  const element = scroller.value;
  overflowing.value = !!element && element.scrollWidth > element.clientWidth + 1;
}
function scrolledAway() { if ((scroller.value?.scrollLeft ?? 0) > 0) scrolled.value = true; }
let resize: ResizeObserver | null = null;
onMounted(() => {
  measure();
  resize = new ResizeObserver(measure);
  if (scroller.value) resize.observe(scroller.value);
  if (grid.value) resize.observe(grid.value);
});
onBeforeUnmount(() => resize?.disconnect());
watch(() => columns.value.length, () => void nextTick(measure));
const focus = ref({ row: 0, column: 0 });
const grid = ref<HTMLElement | null>(null);
function cellButton(row: number, column: number) {
  return grid.value?.querySelector<HTMLButtonElement>(`[data-cell="${row}:${column}"]`) ?? null;
}
function move(row: number, column: number) {
  const nextRow = Math.max(0, Math.min(rows.value.length - 1, row)), nextColumn = Math.max(0, Math.min(columns.value.length - 1, column));
  focus.value = { row: nextRow, column: nextColumn };
  void nextTick(() => cellButton(nextRow, nextColumn)?.focus());
}
function keydown(event: KeyboardEvent, row: number, column: number) {
  const page = 10;
  const moves: Record<string, [number, number]> = {
    ArrowRight: [row, column + 1], ArrowLeft: [row, column - 1], ArrowDown: [row + 1, column], ArrowUp: [row - 1, column],
    Home: event.ctrlKey ? [0, 0] : [row, 0], End: event.ctrlKey ? [rows.value.length - 1, columns.value.length - 1] : [row, columns.value.length - 1],
    PageDown: [row, column + page], PageUp: [row, column - page],
  };
  const target = moves[event.key];
  if (!target) return;
  event.preventDefault();
  move(...target);
}
function open(row: number, column: number, opener: HTMLElement) {
  focus.value = { row, column };
  const cell = cellFor(row, column);
  if (cell) emit("open-attempt", cell.latest.id, opener);
}
function isSelected(row: number, column: number) {
  return cellFor(row, column)?.attempts.some(attempt => attempt.id === props.selectedAttemptId) ?? false;
}
</script>
<template>
  <AcornCard class="evaluation-matrix" role="region" aria-labelledby="evaluation-matrix-heading">
    <AcornHeading slot="header" size="lg"><h3 id="evaluation-matrix-heading">Every attempt</h3></AcornHeading>
    <AcornStack gap="sm">
      <div class="evaluation-matrix-key" role="group" aria-label="Attempt colors">
        <AcornText v-for="item in keyItems" :key="item.outcome" size="sm">
          <span class="evaluation-matrix-key-item">
            <span class="evaluation-matrix-key-swatch evaluation-outcome-mark" :data-outcome="item.outcome" aria-hidden="true"></span>
            <span>{{ item.label }}</span>
          </span>
        </AcornText>
      </div>
      <div class="evaluation-matrix-frame">
      <div ref="scroller" class="evaluation-matrix-scroll" @scroll.passive="scrolledAway">
        <div ref="grid" role="grid" aria-labelledby="evaluation-matrix-heading" :aria-rowcount="rows.length + 1" :aria-colcount="columns.length + 2"
          class="evaluation-matrix-grid" :style="{ '--matrix-columns': columns.length }">
          <div v-for="(candidate, row) in rows" :key="candidate.id" role="row" class="evaluation-matrix-row" :aria-rowindex="row + 1">
            <div role="rowheader" class="evaluation-matrix-rowheader" :title="identities.get(candidate.id)?.name">
              <AcornModelChip v-if="candidate.modelId" class="evaluation-matrix-model" :model="candidate.modelId" size="sm"
                :label="identities.get(candidate.id)?.modelLabel" :reasoning-effort="identities.get(candidate.id)?.effort" presentation="inline" />
              <AcornText v-else size="sm"><span>{{ label(candidate.position) }}</span></AcornText>
            </div>
            <div v-for="(column, columnIndex) in columns" :key="column.questionId" role="gridcell" class="evaluation-matrix-attempt" :aria-colindex="columnIndex + 2"
              :aria-selected="isSelected(row, columnIndex)">
              <!-- eslint-disable-next-line acorn/no-raw-controls -- Acorn gap: AcornChart's heatmap cannot activate one cell, and AcornButton cannot be a 14px swatch; the cell is a named native button in a roving-tabindex grid (evaluation-visuals.css). -->
              <button type="button" class="evaluation-matrix-cell" :data-cell="`${row}:${columnIndex}`"
                :aria-disabled="!cellFor(row, columnIndex) || undefined"
                :tabindex="focus.row === row && focus.column === columnIndex ? 0 : -1" :aria-label="cellLabel(row, columnIndex)"
                @keydown="keydown($event, row, columnIndex)" @focus="focus = { row, column: columnIndex }"
                @click="open(row, columnIndex, $event.currentTarget as HTMLElement)">
                <span class="evaluation-matrix-mark evaluation-outcome-mark" :data-outcome="cellFor(row, columnIndex)?.outcome ?? 'none'"
                  :data-multiple="(cellFor(row, columnIndex)?.attempts.length ?? 0) > 1 ? '' : undefined" aria-hidden="true"></span>
              </button>
            </div>
            <div role="gridcell" class="evaluation-matrix-candidate-rate" :aria-colindex="columns.length + 2" :aria-label="judgedAccuracyLabel(candidate.accuracy)">
              <AcornText size="sm" tone="secondary"><span>{{ formatRatio(candidate.accuracy) }}</span></AcornText>
            </div>
          </div>
          <div role="row" class="evaluation-matrix-row evaluation-matrix-rate-row" :aria-rowindex="rows.length + 1">
            <div role="rowheader" class="evaluation-matrix-rowheader">
              <AcornText size="sm" tone="secondary"><span>Pass rate per question</span></AcornText>
            </div>
            <div v-for="(column, columnIndex) in columns" :key="column.questionId" role="gridcell" class="evaluation-matrix-question-rate"
              :aria-colindex="columnIndex + 2" :aria-label="column.rateLabel" :title="column.rateLabel">
              <span v-if="column.rate !== null" class="evaluation-matrix-rate-bar" :style="{ blockSize: `${column.rate * 100}%` }" aria-hidden="true"></span>
              <AcornText v-else size="sm" tone="secondary" aria-hidden="true"><span>—</span></AcornText>
            </div>
            <div role="gridcell" :aria-colindex="columns.length + 2"></div>
          </div>
        </div>
      </div>
      <div v-if="overflowing && !scrolled" class="evaluation-matrix-scroll-cue" aria-hidden="true">
        <AcornText size="sm" tone="secondary"><span>More questions</span></AcornText><AppIcon name="navigation.expand" />
      </div>
      </div>
    </AcornStack>
  </AcornCard>
</template>
<style scoped>
.evaluation-matrix-frame { position: relative; }
.evaluation-matrix-scroll { overflow-x: auto; max-inline-size: 100%; padding-block: var(--acorn-space-xs); }
.evaluation-matrix-grid {
  display: grid;
  grid-template-columns: minmax(9rem, 14rem) repeat(var(--matrix-columns), minmax(0.875rem, 1.25rem)) max-content;
  gap: var(--acorn-space-xs);
  inline-size: max-content;
}
.evaluation-matrix-row, .evaluation-matrix-attempt { display: contents; }
.evaluation-matrix-rowheader { display: flex; align-items: center; gap: var(--acorn-space-xs); overflow: hidden; padding-inline-end: var(--acorn-space-sm); text-overflow: ellipsis; white-space: nowrap; }
.evaluation-matrix-model { min-inline-size: 0; max-inline-size: 100%; }
.evaluation-matrix-cell { display: grid; place-items: center; inline-size: 100%; aspect-ratio: 1; min-block-size: 0.875rem; scroll-margin-block: var(--acorn-space-md); }
.evaluation-matrix-mark { inline-size: 0.875rem; aspect-ratio: 1; }
.evaluation-matrix-candidate-rate { align-self: center; text-align: end; padding-inline-start: var(--acorn-space-sm); }
.evaluation-matrix-rate-row > * { margin-block-start: var(--acorn-space-sm); }
.evaluation-matrix-rate-row .evaluation-matrix-rowheader { align-items: start; }
.evaluation-matrix-question-rate { display: flex; align-items: end; justify-content: center; block-size: var(--acorn-space-xl); }
.evaluation-matrix-rate-bar { inline-size: 100%; min-block-size: 1px; }
</style>
