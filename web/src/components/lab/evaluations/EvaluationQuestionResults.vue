<script setup lang="ts">
import { AcornMarkdown } from "@es-agentflow/acorn-ui-vue";
import { tableColumns, vResponsiveColumns } from '../../tables/responsive-columns';
import { computed, inject, ref, shallowRef, useId, watch } from "vue";
import { AcornBadge, AcornButton, AcornButtonGroup, AcornCollection, AcornContentSection, AcornModelChip, AcornStack, AcornTable } from "@es-agentflow/acorn-ui-vue";
import { useNarrowCollection } from "./useNarrowCollection";
import type { CollectionRowActivateRequestDetail, CollectionValue, FilterField, FilterSetChangeDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import { choicesValue, filterChoices } from "../../../lib/collection-filters";
import type { EvaluationsRepository, Run } from "../../../lib/evaluations/contracts";
import { attemptNeedsReview, runAttemptOutcome, attemptReason, latestJudge, updateEvaluationParams, reasoningChoice, reasoningDisplay } from "../../../lib/evaluations/state";
import type { RunAttemptOutcome, EvaluationParamChanges } from "../../../lib/evaluations/state";
import { latestAttempts } from "../../../lib/evaluations/analysis";
import { answerStoreKey } from "../../../lib/evaluations/answer-store";
import { readable, questionLabel, answerLabel, reviewedTurns } from "./evaluation-format";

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
const repeated = computed(() => (props.run.trials_per_question ?? 1) > 1);
const matchingVerdicts = computed(() => props.run.questions.every(q => q.turns[0]?.reviewed_turn_count));
const grouped = computed(() => canGroup.value && (params.value.get("questionView") === "checks" ||
  ((repeated.value || matchingVerdicts.value) && !["questionView", "status", "verdict"].some(key => params.value.has(key)))));
const comparison = computed(() => {
  if (!grouped.value) return;
  const summary = props.run.trial_summary;
  const baseline = props.run.source_evaluation?.baseline_candidate_position ?? 0;
  if (summary?.status !== "available" || baseline == null) return;
  const candidates = summary.candidates.filter(c => c.candidate_position !== baseline);
  const selected = params.value.get("questionOutcome")?.split("-")[1];
  const candidate = selected ? candidates.find(c => String(c.candidate_position) === selected) : candidates.length === 1 ? candidates[0] : undefined;
  if (candidate) return { baseline, candidate: candidate.candidate_position, trials:summary.trials_per_question };
});
const groupId = (q: Run["questions"][number]) => String(q.question_position ?? q.id);
const pairedScores = computed(() => {
  const scores = new Map<string, { before:number; after:number }>();
  const pair = comparison.value;
  if (!pair) return scores;
  for (const q of props.run.questions) {
    const key = groupId(q);
    const tally = scores.get(key) ?? {before:0,after:0};
    for (const attempt of latestAttempts(q.candidate_attempts)) {
      if (runAttemptOutcome(attempt) !== "pass") continue;
      if (attempt.candidate_position === pair.baseline) tally.before++;
      if (attempt.candidate_position === pair.candidate) tally.after++;
    }
    scores.set(key,tally);
  }
  return scores;
});
const views = [{ id: "checks", label: "By question" }, { id: "attempts", label: "By attempt" }] as const;
const search = computed(() => params.value.get("q") ?? "");
const answer = computed(() => params.value.get("answer"));
const heading = ref<HTMLElement | null>(null);
const { collectionHost, narrow } = useNarrowCollection();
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
function attemptLabel(row: AnswerRow) {
  if (!repeated.value) return "Attempt " + row.attempt.attempt_number;
  return "Trial " + row.question.trial_number + (row.attempt.attempt_number > 1 ? " · Retry " + (row.attempt.attempt_number - 1) : "");
}
const questionText = (row: AnswerRow) => questionLabel(row.question.turns[0]);
const outcomeLabel = (outcome: RunAttemptOutcome) => matchingVerdicts.value && outcome === "pass" ? "Agree" :
  matchingVerdicts.value && outcome === "fail" ? "Disagree" : outcome === "unjudged" ? "Not judged" : readable(outcome);
const matchingAttempts = computed(() => {
  const query = search.value.trim().toLowerCase();
  const matches = (key: string, ...values: string[]) => {
    const chosen = params.value.getAll(key);
    return !chosen.length || chosen.some(value => values.includes(value));
  };
  return rows.value.filter(row => {
    const pair = comparison.value;
    const inScope = pair ? [pair.baseline, pair.candidate].includes(row.attempt.candidate_position) :
      props.position !== undefined || matches("candidate", String(row.attempt.candidate_position), row.attempt.model_id ?? "");
    return inScope &&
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
  const pair = comparison.value;
  const matches = new Set(matchingAttempts.value.map(row => groupId(row.question)));
  const included = pair ? rows.value.filter(row => matches.has(groupId(row.question)) &&
    [pair.baseline, pair.candidate].includes(row.attempt.candidate_position)) : matchingAttempts.value;
  for (const row of included) {
    const group = byQuestion.get(groupId(row.question)) ?? { question: row.question, attempts: [], passed: 0 };
    group.attempts.push(row);
    if (row.outcome === "pass") group.passed++;
    byQuestion.set(groupId(row.question), group);
  }
  const filter = params.value.get("questionOutcome");
  return [...byQuestion.values()].map(group => {
    const id = groupId(group.question);
    const scores = pairedScores.value.get(id);
    const change = !scores ? null : scores.after > scores.before ? "Improved" : scores.after < scores.before ? "Regressed" : "Unchanged";
    return { ...group, id, scores, change, needsReview: group.attempts.filter(row => attemptNeedsReview(row.outcome)).length };
  }).filter(group => {
    if (filter === "attention") return group.needsReview > 0;
    if (filter === "passed") return group.passed === group.attempts.length;
    return !filter || filter === group.change + "-" + comparison.value?.candidate;
  });
});
const matching = computed(() => grouped.value ? questionGroups.value.flatMap(group => group.attempts) : matchingAttempts.value);
const selected = computed(() => rows.value.find(row => row.attempt.id === answer.value));
watch(() => grouped.value && selected.value ? groupId(selected.value.question) : undefined, id => {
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
const fields = computed(() => {
  if (!grouped.value) return props.attemptFilters;
  const fields = props.questionGroupFilters ?? [];
  return comparison.value ? fields.filter(field => field.id !== "candidate") : fields;
});
const keys = computed(() => fields.value.map(field => field.id));
function selectedChoices(key: string) {
  const values = params.value.getAll(key);
  return key === "verdict" ? values : values.slice(0, 1);
}
const collection = computed<CollectionValue>(() => ({
  title: "Question results", placement: "embedded", header: "hidden", headingLevel: 3,
  search: { label: "Search questions and answers", query: search.value },
  showClearFilters: false,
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
  if ((view === "checks") !== grouped.value) changeParams({ questionView: view === "checks" || repeated.value ? view : null });
}
function byJudge(rows: AnswerRow[]) {
  return [...new Set(rows.map(row => row.attempt.candidate_position))].map(position => ({
    position, attempts: rows.filter(row => row.attempt.candidate_position === position),
  }));
}
function trialRows(rows: AnswerRow[]) {
  return [...new Set(rows.map(row => row.question.trial_number))].map(number => ({
    number, attempts: rows.filter(row => row.question.trial_number === number),
  }));
}
function answerText(row: AnswerRow) {
  const entry = answerStore?.get(row.question.id);
  return answerLabel(row.question.turns[0], answerStore?.attempt(row.question.id, row.attempt.id)?.candidate_answer ?? row.attempt.candidate_answer) ??
    (entry?.state === "loading" ? "Loading…" : entry?.state === "error" ? "Couldn’t load answer" : "No answer");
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
                <tr v-if="narrow"><th scope="col">Question</th></tr>
                <tr v-else-if="comparison">
                  <th scope="col" class="question-column">Question</th>
                  <th v-if="!narrow" scope="col" data-acorn-table-numeric>{{ label(comparison.baseline) }}</th>
                  <th v-if="!narrow" scope="col" data-acorn-table-numeric>{{ label(comparison.candidate) }}</th>
                  <th scope="col">Change</th>
                </tr>
                <tr v-else-if="matchingVerdicts">
                  <th scope="col" class="review-question">Question</th>
                  <th v-if="!narrow" scope="col">Answer</th>
                  <th v-if="!narrow" scope="col">Reference verdict</th><th scope="col" data-acorn-table-numeric>Agreement</th></tr>
                <tr v-else><th scope="col" class="question-column">Question</th><th scope="col" data-acorn-table-numeric>Attempts</th><th scope="col" data-acorn-table-numeric>Passed</th><th scope="col" data-acorn-table-numeric>Needs review</th></tr>
              </thead>
              <thead v-else>
                <tr><th scope="col" :class="{ 'question-column': canGroup && !narrow }">Question</th><template v-if="!narrow"><th v-if="position === undefined" scope="col">Candidate</th><th scope="col" data-acorn-table-numeric>{{ repeated ? "Trial" : "Attempt" }}</th><th scope="col">Status</th></template><th scope="col">{{ matchingVerdicts ? 'Agreement' : 'Verdict' }}</th></tr>
              </thead>
              <tbody v-if="grouped">
                <template v-for="group in questionGroups" :key="group.id">
                  <tr :data-acorn-collection-row="group.id" :aria-selected="selected && groupId(selected.question) === group.id ? 'true' : undefined">
                    <th scope="row">
                      <TableRecordIdentity :name="questionText(group.attempts[0])" :action-label="questionText(group.attempts[0])"
                        :aria-expanded="expanded.has(group.id)" @activate="toggleQuestion(group.id)">
                        <template #label><AcornText><span class="question-text">{{ questionText(group.attempts[0]) }}</span></AcornText></template>
                        <template #icon>
                          <span data-acorn-table-icon aria-hidden="true"><AppIcon :name="expanded.has(group.id) ? 'action.dropdown' : 'navigation.expand'" /></span>
                        </template>
                      </TableRecordIdentity>
                      <AcornText v-if="narrow" size="sm" tone="secondary">
                        <span v-if="comparison && group.scores">{{ group.change }} · {{ group.scores.before }}/{{ comparison.trials }} → {{ group.scores.after }}/{{ comparison.trials }}</span>
                        <span v-else data-acorn-table-numeric>{{ group.passed }}/{{ group.attempts.filter(row => row.outcome === 'pass' || row.outcome === 'fail').length }} {{ matchingVerdicts ? 'matched' : 'passed' }}</span>
                      </AcornText>
                    </th>
                    <template v-if="!narrow && comparison && group.scores">
                      <td data-acorn-table-numeric>{{ group.scores.before }}/{{ comparison.trials }} {{ matchingVerdicts ? 'matched' : 'passed' }}</td>
                      <td data-acorn-table-numeric>{{ group.scores.after }}/{{ comparison.trials }} {{ matchingVerdicts ? 'matched' : 'passed' }}</td>
                      <td v-if="!narrow" class="attempt-status">{{ group.change }}</td>
                    </template>
                    <template v-else-if="!narrow && matchingVerdicts">
                      <td><AcornMarkdown :content="reviewedTurns(group.attempts[0]!.question.turns[0]!)[0]?.candidate_answer ?? ''" /></td>
                      <td>{{ readable(group.attempts[0]!.question.turns[0]!.expected_answer) }}</td>
                      <td data-acorn-table-numeric>{{ group.passed }}/{{ group.attempts.filter(row => row.outcome === 'pass' || row.outcome === 'fail').length }}</td>
                    </template>
                    <template v-else-if="!narrow">
                    <td data-acorn-table-numeric>{{ group.attempts.length }}</td>
                    <td data-acorn-table-numeric>{{ group.passed }}</td>
                    <td data-acorn-table-numeric>{{ group.needsReview }}</td>
                    </template>
                  </tr>
                  <template v-if="expanded.has(group.id) && comparison">
                    <tr v-for="trial in trialRows(group.attempts)" :key="trial.number">
                      <th v-if="!narrow" scope="row"><AcornText size="sm"><span>Trial {{ trial.number }}</span></AcornText></th>
                      <td v-for="pos in narrow ? [null] : [comparison.baseline, comparison.candidate]" :key="pos ?? 'both'">
                        <AcornText v-if="narrow" size="sm"><span>Trial {{ trial.number }}</span></AcornText>
                        <TableRecordIdentity v-for="row in trial.attempts.filter(r => pos === null || r.attempt.candidate_position === pos)" :key="row.attempt.id"
                          :name="answerText(row)" :action-label="row.candidateLabel + ', ' + attemptLabel(row) + ', ' + outcomeLabel(row.outcome)"
                          :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                          @activate="select(row.attempt.id, $event.currentTarget as HTMLElement)">
                          <template #label>
                            <AcornStack gap="xs">
                              <span><AcornText v-if="narrow" size="sm" tone="secondary"><span>{{ row.candidateLabel }} </span></AcornText><AcornBadge size="sm" :tone="row.outcome === 'pass' ? 'success' : ['fail', 'error'].includes(row.outcome) ? 'danger' : 'neutral'">{{ outcomeLabel(row.outcome) }}</AcornBadge></span>
                              <AcornText><span class="question-text">{{ answerText(row) }}</span></AcornText>
                            </AcornStack>
                          </template>
                        </TableRecordIdentity>
                      </td>
                      <td v-if="!narrow"></td>
                    </tr>
                  </template>
                  <tr v-else-if="expanded.has(group.id)">
                    <td :colspan="narrow ? 1 : 4">
                      <AcornTable v-if="matchingVerdicts" density="compact" row-dividers="header-only">
                        <table aria-label="Judge verdicts">
                          <thead><tr>
                            <th scope="col">Judge</th>
                            <th v-for="trial in run.trials_per_question ?? 1" :key="trial" scope="col">{{ repeated ? 'Trial ' + trial : 'Agreement' }}</th>
                          </tr></thead>
                          <tbody>
                            <tr v-for="judge in byJudge(group.attempts)" :key="judge.position">
                              <th scope="row">{{ label(judge.position) }}</th>
                              <td v-for="trial in run.trials_per_question ?? 1" :key="trial">
                                <TableRecordIdentity v-for="row in judge.attempts.filter(r => (r.question.trial_number ?? 1) === trial)" :key="row.attempt.id"
                                  :name="outcomeLabel(row.outcome)" :action-label="label(judge.position) + ', ' + attemptLabel(row) + ', ' + outcomeLabel(row.outcome)"
                                  :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                                  @activate="select(row.attempt.id, $event.currentTarget as HTMLElement)">
                                  <template #label>
                                    <AcornBadge size="sm" :tone="row.outcome === 'pass' ? 'success' : ['fail', 'error'].includes(row.outcome) ? 'danger' : 'neutral'">{{ outcomeLabel(row.outcome) }}</AcornBadge>
                                  </template>
                                </TableRecordIdentity>
                              </td>
                            </tr>
                          </tbody>
                        </table>
                      </AcornTable>
                      <AcornStack v-else gap="xs">
                        <AcornStack v-for="row in group.attempts" :key="row.attempt.id" gap="xs">
                          <div class="group-attempt">
                            <AcornButton :variant="answer === row.attempt.id ? 'primary' : 'secondary'" size="sm">
                              <button type="button" :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                                @click="select(row.attempt.id, $event.currentTarget as HTMLElement)">
                                {{ row.candidateLabel }} · {{ attemptLabel(row) }}
                              </button>
                            </AcornButton>
                            <AcornBadge size="sm" :tone="row.outcome === 'pass' ? 'success' : ['fail', 'error'].includes(row.outcome) ? 'danger' : 'neutral'">
                              {{ outcomeLabel(row.outcome) }}
                            </AcornBadge>
                          </div>
                          <AcornText v-if="!repeated && row.reason" size="sm" tone="secondary">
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
                    <TableRecordIdentity :name="questionText(row)" :action-label="position === undefined ? `${questionText(row)} ${label(row.attempt.candidate_position)}, ${attemptLabel(row).toLowerCase()}` : questionText(row)"
                      :data-evaluation-answer="row.attempt.id" :aria-current="answer === row.attempt.id ? 'true' : undefined"
                      @activate="select(row.attempt.id, $event.currentTarget as HTMLElement)">
                      <template #label><AcornText><span class="question-text">{{ questionText(row) }}</span></AcornText></template>
                    </TableRecordIdentity>
                    <AcornText v-if="narrow" size="sm" tone="secondary">
                      <span class="question-text"><template v-if="position === undefined">{{ row.candidateLabel }} · </template>{{ attemptLabel(row) }}<template v-if="row.attempt.status !== 'completed' && readable(row.attempt.status) !== outcomeLabel(row.outcome)"> · {{ readable(row.attempt.status) }}</template></span>
                    </AcornText>
                  </th>
                  <td v-if="!narrow && position === undefined">
                    <AcornModelChip v-if="row.attempt.model_id" :model="row.attempt.model_id" :label="row.modelLabel"
                      :reasoning-effort="row.effort" presentation="inline" />
                    <template v-else>{{ row.candidateLabel }}</template>
                  </td>
                  <td v-if="!narrow" data-acorn-table-numeric>{{ repeated ? attemptLabel(row) : row.attempt.attempt_number }}</td>
                  <td v-if="!narrow" class="attempt-status">{{ readable(row.attempt.status) }}</td>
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
.question-text { white-space: normal; overflow-wrap: anywhere; }
.review-question { inline-size: 44%; }
.question-column { min-inline-size: 12rem; }
.group-attempt { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
</style>
