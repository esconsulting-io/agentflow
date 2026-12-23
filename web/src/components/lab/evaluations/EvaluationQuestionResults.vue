<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../../tables/responsive-columns';
import { computed, inject, ref, shallowRef, useId, watch } from "vue";
import { AcornBadge, AcornButton, AcornButtonGroup, AcornCollection, AcornContentSection, AcornModelChip, AcornStack, AcornTable } from "@es-agentflow/acorn-ui-vue";
import type { AcornCollectionRef, CollectionRowActivateRequestDetail, CollectionValue, FilterField, FilterSetChangeDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import { choicesValue, filterChoices } from "../../../lib/collection-filters";
import type { EvaluationsRepository, Run } from "../../../lib/evaluations/contracts";
import { attemptNeedsReview, runAttemptOutcome, attemptReason, latestJudge, updateEvaluationParams, reasoningChoice, reasoningDisplay } from "../../../lib/evaluations/state";
import type { RunAttemptOutcome, EvaluationParamChanges } from "../../../lib/evaluations/state";
import { answerStoreKey } from "../../../lib/evaluations/answer-store";
import { readable } from "./evaluation-format";

const props = defineProps<{
  repository: EvaluationsRepository; run: Run; position?: number;
  params?: URLSearchParams; label: (position: number) => string;
  attemptFilters: readonly FilterField[]; questionGroupFilters?: readonly FilterField[];
  admin: boolean; busy: boolean; error: string;
  answerLinkNotice: { id: string; message: string } | null;
}>();
const emit = defineEmits<{
  params: [changes: EvaluationParamChanges, replace?: boolean];
}>();
const headingId = useId();
const answerStore = inject(answerStoreKey, null);
const localParams = shallowRef(new URLSearchParams());
const params = computed(() => props.params ?? localParams.value);
const canGroup = computed(() => props.questionGroupFilters !== undefined);
const grouped = computed(() => canGroup.value && params.value.get("questionView") === "checks");
const views = [{ id: "checks", label: "By question" }, { id: "attempts", label: "By attempt" }] as const;
const search = computed(() => params.value.get("q") ?? "");
const answer = computed(() => params.value.get("answer"));
const heading = ref<HTMLElement | null>(null);
const collectionHost = ref<AcornCollectionRef | null>(null);
const answerOpener = shallowRef<HTMLElement | null>(null);
const answerSelection = ref(0);
let lastAnswer: string | null = null;
const expanded = ref(new Set<string>());
const rows = computed(() => props.run.questions.flatMap(question => question.candidate_attempts
  .filter(attempt => props.position === undefined || attempt.candidate_position === props.position)
  .map(attempt => {
    const judge = latestJudge(attempt);
    const candidateLabel = props.label(attempt.candidate_position);
    const effort = reasoningDisplay(reasoningChoice(attempt.reasoning)) || "Default";
    const suffix = ` · ${effort}`;
    const modelLabel = candidateLabel.endsWith(suffix) ? candidateLabel.slice(0, -suffix.length) : candidateLabel;
    return { question, attempt, judge, candidateLabel, effort, modelLabel,
      outcome: runAttemptOutcome(attempt, judge), reason: attemptReason(attempt, judge) };
  })));
type AnswerRow = (typeof rows.value)[number];
const questionText = (row: AnswerRow) => row.question.turns[0]?.question ?? "Saved question";
const outcomeLabel = (outcome: RunAttemptOutcome) => outcome === "unjudged" ? "Not judged" : readable(outcome);
const matchingAttempts = computed(() => {
  const query = search.value.trim().toLowerCase();
  const matches = (key: string, ...values: string[]) => {
    const chosen = params.value.getAll(key);
    return !chosen.length || chosen.some(value => values.includes(value));
  };
  return rows.value.filter(row => {
    return (props.position !== undefined || matches("candidate", String(row.attempt.candidate_position), row.attempt.model_id ?? "")) &&
      (grouped.value || (
        matches("status", row.attempt.status) &&
        matches("verdict", row.outcome, row.outcome === "unjudged" ? "unscored" : row.outcome)
      )) &&
      (!query || [row.attempt.candidate_answer ?? answerStore?.loadedText(row.attempt.id), row.attempt.error, row.judge?.verdict?.reason,
        ...row.question.turns.flatMap(turn => [turn.question, turn.expected_answer])]
        .some(value => value?.toLowerCase().includes(query)));
  });
});
const questionGroups = computed(() => {
  const byQuestion = new Map<string, { question: AnswerRow["question"]; attempts: AnswerRow[]; passed: number }>();
  for (const row of matchingAttempts.value) {
    const group = byQuestion.get(row.question.id) ?? { question: row.question, attempts: [], passed: 0 };
    group.attempts.push(row);
    if (row.outcome === "pass") group.passed++;
    byQuestion.set(row.question.id, group);
  }
  const filter = params.value.get("questionOutcome");
  return [...byQuestion.values()].map(group => ({
    ...group, needsReview: group.attempts.filter(row => attemptNeedsReview(row.outcome)).length,
  })).filter(group => filter === "attention" ? group.needsReview > 0 : filter !== "passed" || group.passed === group.attempts.length);
});
const matching = computed(() => grouped.value ? questionGroups.value.flatMap(group => group.attempts) : matchingAttempts.value);
const selected = computed(() => rows.value.find(row => row.attempt.id === answer.value));
watch(() => grouped.value ? selected.value?.question.id : undefined, id => {
  if (id) expanded.value.add(id);
}, { immediate: true });
watch(answer, id => { if (id) lastAnswer = id; }, { immediate: true });
const index = computed(() => selected.value ? matching.value.indexOf(selected.value) : -1);
const review = computed(() => selected.value ? {
  repository: props.repository, run: props.run, attempt: selected.value.attempt, question: selected.value.question,
  label: props.label(selected.value.attempt.candidate_position),
  admin: props.admin, busy: props.busy, outsideFilters: index.value < 0,
  copyLinkNotice: props.answerLinkNotice?.id === selected.value.attempt.id ? props.answerLinkNotice.message : "",
} : null);
function returnToCollection() {
  const selectedControl = lastAnswer && collectionHost.value?.element?.querySelector<HTMLElement>(
    `[data-evaluation-answer="${CSS.escape(lastAnswer)}"]`,
  );
  if (selectedControl) return selectedControl;
  return answerOpener.value?.isConnected ? answerOpener.value : heading.value;
}
const fields = computed(() => grouped.value ? props.questionGroupFilters ?? [] : props.attemptFilters);
const keys = computed(() => fields.value.map(field => field.id));
function selectedChoices(key: string) {
  const values = params.value.getAll(key);
  return key === "verdict" ? values : values.slice(0, 1);
}
const collection = computed<CollectionValue>(() => ({
  title: "Question results", placement: "embedded", header: "hidden", headingLevel: 3,
  search: { label: "Search questions, expected answers and judge reasons", query: search.value },
  showClearFilters: keys.value.some(key => params.value.has(key)),
  filterSet: {
    label: grouped.value ? "Filter questions" : "Filter answers",
    fields: fields.value,
    value: { join: "and", items: keys.value.flatMap(key => choicesValue(key, selectedChoices(key)).items) },
  },
  result: matching.value.length ? { state: "ready" } : rows.value.length
    ? { state: "no-results", heading: grouped.value ? "No matching questions" : "No matching answers" }
    : { state: "empty", heading: "No answers recorded" },
}));
function changeParams(changes: EvaluationParamChanges, replace = false) {
  if (props.params) { emit("params", changes, replace); return; }
  localParams.value = updateEvaluationParams(localParams.value, changes);
}
function updateFilters(event: CustomEvent<FilterSetChangeDetail>) {
  if (!event.detail.validation.valid) return;
  const changed = keys.value.flatMap(key => {
    const next = filterChoices(event.detail.value, key);
    const current = selectedChoices(key);
    return next.length === current.length && next.every((value, index) => value === current[index]) ? [] : [[key, next] as const];
  });
  if (changed.length) changeParams(Object.fromEntries(changed), true);
}
function clearFilters() {
  changeParams(Object.fromEntries(keys.value.map(key => [key, null])), true);
  collectionHost.value?.element?.querySelector<HTMLInputElement>('input[role="searchbox"]')?.focus({ preventScroll: true });
}
function changeView(view: typeof views[number]["id"]) {
  if ((view === "checks") !== grouped.value) changeParams({ questionView: view === "checks" ? view : null });
}
function toggleQuestion(id: string) {
  if (expanded.value.has(id)) expanded.value.delete(id);
  else expanded.value.add(id);
}
function focusHeading() {
  heading.value?.focus();
}
defineExpose({ review, answerSelection, returnToCollection, closeAnswer, select, focusHeading });
function select(id: string, opener?: HTMLElement) {
  if (opener) {
    answerOpener.value = opener;
    if (props.position !== undefined) opener.focus({ preventScroll: true });
  }
  answerSelection.value++;
  changeParams({ answer: id });
}
function activateRow(event: CustomEvent<CollectionRowActivateRequestDetail>) {
  const { id, row } = event.detail;
  if (grouped.value) {
    toggleQuestion(id);
    return;
  }
  const opener = row.querySelector<HTMLButtonElement>("button[data-acorn-table-identity]");
  select(id, opener ?? undefined);
}
function closeAnswer() {
  changeParams({ answer: null });
}
</script>

<template>
  <AcornStack>
    <AcornContentSection class="attempt-collection" role="region" :aria-labelledby="headingId" body-surface="plain">
      <AcornHeading slot="heading" :size="canGroup ? 'lg' : 'sm'"><h2 :id="headingId" ref="heading" tabindex="-1">Question results</h2></AcornHeading>
      <AcornStack>
        <AcornCollection ref="collectionHost" :value="collection" @collection-query-request="changeParams({ q: $event.detail.query || null }, true)"
          @collection-filter-change-request="updateFilters" @collection-clear-request="clearFilters"
          @collection-row-activate-request="activateRow">
          <!-- eslint-disable-next-line acorn/require-native-collection-filters -- This group switches row grouping. The Collection filterSet owns all record filters. -->
          <template v-if="canGroup" #filters>
            <AcornButtonGroup treatment="connected" size="sm" aria-label="Question results view">
              <AcornButton v-for="view in views" :key="view.id" :variant="(view.id === 'checks') === grouped ? 'secondary' : 'ghost'">
                <button type="button" :aria-pressed="(view.id === 'checks') === grouped" @click="changeView(view.id)">{{ view.label }}</button>
              </AcornButton>
            </AcornButtonGroup>
          </template>
          <AcornTable density="compact" row-dividers="header-only">
            <table v-responsive-columns="tableColumns.questionResults" aria-label="Question results">
              <thead v-if="grouped">
                <tr><th scope="col" class="question-column">Question</th><th scope="col" data-acorn-table-numeric>Attempts</th><th scope="col" data-acorn-table-numeric>Passed</th><th scope="col" data-acorn-table-numeric>Needs review</th></tr>
              </thead>
              <thead v-else>
                <tr><th scope="col" :class="{ 'question-column': canGroup }">Question</th><th v-if="position === undefined" scope="col">Candidate</th><th scope="col" data-acorn-table-numeric>Attempt</th><th scope="col">Status</th><th scope="col">Verdict</th></tr>
              </thead>
              <tbody v-if="grouped">
                <template v-for="group in questionGroups" :key="group.question.id">
                  <tr :data-acorn-collection-row="group.question.id" :aria-selected="selected?.question.id === group.question.id ? 'true' : undefined">
                    <th scope="row">
                      <TableRecordIdentity :name="questionText(group.attempts[0])" :action-label="questionText(group.attempts[0])"
                        :aria-expanded="expanded.has(group.question.id)" @activate="toggleQuestion(group.question.id)">
                        <template #icon>
                          <span data-acorn-table-icon aria-hidden="true"><AppIcon :name="expanded.has(group.question.id) ? 'action.dropdown' : 'navigation.expand'" /></span>
                        </template>
                      </TableRecordIdentity>
                    </th>
                    <td data-acorn-table-numeric>{{ group.attempts.length }}</td>
                    <td data-acorn-table-numeric>{{ group.passed }}</td>
                    <td data-acorn-table-numeric>{{ group.needsReview }}</td>
                  </tr>
                  <tr v-if="expanded.has(group.question.id)">
                    <td colspan="4">
                      <AcornStack gap="xs">
                        <AcornStack v-for="row in group.attempts" :key="row.attempt.id" gap="xs">
                          <div class="group-attempt">
                            <AcornButton :variant="answer === row.attempt.id ? 'primary' : 'secondary'" size="sm">
                              <button type="button" :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                                @click="select(row.attempt.id, $event.currentTarget as HTMLElement)">
                                {{ row.candidateLabel }} · Attempt {{ row.attempt.attempt_number }}
                              </button>
                            </AcornButton>
                            <AcornBadge size="sm" :tone="row.outcome === 'pass' ? 'success' : ['fail', 'error'].includes(row.outcome) ? 'danger' : 'neutral'">
                              {{ outcomeLabel(row.outcome) }}
                            </AcornBadge>
                          </div>
                          <AcornText v-if="row.reason" size="sm" tone="secondary">
                            <p>{{ row.reason }}</p>
                          </AcornText>
                        </AcornStack>
                      </AcornStack>
                    </td>
                  </tr>
                </template>
              </tbody>
              <tbody v-else>
                <tr v-for="row in matching" :key="row.attempt.id" :data-acorn-collection-row="row.attempt.id"
                  :aria-selected="answer === row.attempt.id ? 'true' : undefined">
                  <th scope="row">
                    <TableRecordIdentity :name="questionText(row)" :action-label="position === undefined ? `${questionText(row)} ${label(row.attempt.candidate_position)}, attempt ${row.attempt.attempt_number}` : questionText(row)"
                      :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                      @activate="select(row.attempt.id, $event.currentTarget as HTMLElement)" />
                  </th>
                  <td v-if="position === undefined">
                    <AcornModelChip v-if="row.attempt.model_id" :model="row.attempt.model_id" :label="row.modelLabel"
                      :reasoning-effort="row.effort" presentation="inline" />
                    <template v-else>{{ row.candidateLabel }}</template>
                  </td>
                  <td data-acorn-table-numeric>{{ row.attempt.attempt_number }}</td>
                  <td class="attempt-status">{{ readable(row.attempt.status) }}</td>
                  <td>{{ outcomeLabel(row.outcome) }}</td>
                </tr>
              </tbody>
            </table>
          </AcornTable>
        </AcornCollection>
        <AcornText v-if="error && (position !== undefined || !review)" size="sm" role="alert"><p>{{ error }}</p></AcornText>
        <AcornStack v-if="answer && !review">
          <AcornText size="sm" role="alert"><p>Answer unavailable</p></AcornText>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="closeAnswer">Close answer</button></AcornButton>
        </AcornStack>
      </AcornStack>
    </AcornContentSection>
  </AcornStack>
</template>

<style scoped>
.attempt-collection { min-inline-size: 0; }
.attempt-status { white-space: nowrap; }
.question-column { min-inline-size: 12rem; }
.group-attempt { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
</style>
