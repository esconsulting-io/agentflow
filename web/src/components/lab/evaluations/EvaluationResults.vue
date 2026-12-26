<script setup lang="ts">
import { vDrawerScrollFade } from "../../../composables/drawer-scroll-fade";
import { formatModelName, withModelLabels, type ModelChoice } from "../../../lib/model-display";
import LoadingStatus from "../../LoadingStatus.vue";
import { computed, inject, nextTick, onBeforeUnmount, provide, ref, shallowRef, useId, watch } from "vue";
import { AcornModelChip, AcornBadge, AcornBox, AcornButton, AcornContentSection, AcornDisclosure, AcornInformationList,
  AcornPageContent, AcornStack,
  AcornTabs, AcornTooltip, AcornViewResult } from "@es-agentflow/acorn-ui-vue";
import type { PageContentValue, SplitLayoutElement, ViewResultValue } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import EvaluationBlindReview from "./EvaluationBlindReview.vue";
import EvaluationCalibration from "./EvaluationCalibration.vue";
import EvaluationAnswer from "./EvaluationAnswer.vue";
import EvaluationWorkspaceCompanion from "./EvaluationWorkspaceCompanion.vue";
import { answerLayouts, evaluationWorkspaceCompanionKey, type EvaluationCompanionOptions } from "../../../lib/evaluations/workspace-companion";
import EvaluationQuestionResults from "./EvaluationQuestionResults.vue";
import EvaluationComparison from "./EvaluationComparison.vue";
import EvaluationCandidateMetrics from "./EvaluationCandidateMetrics.vue";
import EvaluationRunProgress from "./EvaluationRunProgress.vue";
import { canReviewAnswers, candidateStats, questionDifficulty, runProgress } from "../../../lib/evaluations/analysis";
import EvaluationRunActions from "./EvaluationRunActions.vue";
import { attempts, canRetry, evaluationCandidateLabel, evaluationHref, evaluationRunTab, latestJudge, reasoningChoice, reasoningDisplay, runActive, runAttemptOutcome } from "../../../lib/evaluations/state";
import type { RunAttemptOutcome, EvaluationParamChanges } from "../../../lib/evaluations/state";
import type { EvaluationsRepository, QuestionSet, Report, RetryKind, Run, Viewer } from "../../../lib/evaluations/contracts";
import { answerStoreKey, createAnswerStore, inlineAnswers } from "../../../lib/evaluations/answer-store";
import { choiceFilter } from "../../../lib/collection-filters";
import { questionLabel, partialCost, formatBudgetUsd, formatDuration, formatUsd, readable } from "./evaluation-format";
import { routedViews } from "../../../lib/routed-views";

const props = defineProps<{ repository: EvaluationsRepository; run: Run; report: Report | null; reportError: string;
  params: URLSearchParams; sets: QuestionSet[]; setNames: ReadonlyMap<string, string>; viewer: Viewer | null; link: (path: string) => string;
  pageContent: PageContentValue; resultFeedback: ViewResultValue; covered?: boolean }>();
const emit = defineEmits<{ params: [changes: EvaluationParamChanges, replace?: boolean]; navigate: [path: string];
  reload: []; refresh: []; repeat: [position: number | undefined, launcher: HTMLElement | null]; changed: [run: Run] }>();
const runTabs = Object.entries(routedViews.evaluationRun.tabs).map(([id, tab]) => ({ id, label: tab.label }));
const activeTab = computed(() => evaluationRunTab(props.params));
const actionsTarget = ref<HTMLElement | null>(null);
const matrixAttemptId = ref<string | null>(null);
const questions = ref<InstanceType<typeof EvaluationQuestionResults> | null>(null);
const answerLayout = computed(() => answerLayouts.find(layout => layout === props.params.get("answerLayout")) ?? "question-browser");
const workspace = inject(evaluationWorkspaceCompanionKey);
const candidatePosition = ref<number>();
const companionOpener = shallowRef<HTMLElement | null>(null);
const candidateTab = ref<"overview" | "questions">("overview");
const candidatePanelsId = useId();
const candidateQuestions = ref<InstanceType<typeof EvaluationQuestionResults> | null>(null);
const reviewAnswerTarget = ref<HTMLElement | null>(null);
const candidateAnswer = computed(() => candidateTab.value === "questions" ? candidateQuestions.value?.review : null);
const candidateConversation = computed(() => Boolean(workspace?.conversation.value && candidateAnswer.value));
const candidateAnswerTitle = computed(() => questionLabel(candidateAnswer.value?.question.turns[0]));
const candidateAnswerDetail = computed<EvaluationCompanionOptions | undefined>(() => candidateAnswer.value && !props.covered ? {
  title: candidateAnswerTitle.value,
  focusKey: String(candidateQuestions.value?.answerSelection ?? 0),
  closeLabel: "Close answer",
  returnLabel: "Back to question results",
  companionScroll: "content",
  returnFocus: () => candidateQuestions.value?.returnToCollection() ?? null,
} : undefined);
const reviewAnswerTitle = computed(() => candidateConversation.value ? candidateAnswerTitle.value : undefined);
const detailsCandidate = computed(() => stats.value.find(item => item.position === candidatePosition.value));
const candidateTitle = computed(() => detailsCandidate.value ? label(detailsCandidate.value.position) : undefined);
const candidateAttempt = computed(() => candidatePosition.value === undefined ? undefined : configurationsByPosition.value.get(candidatePosition.value));
const candidateAgentName = ref<string | null>();
watch([() => props.repository, () => candidateAttempt.value?.agent_id], ([repository, id], _previous, cleanup) => {
  candidateAgentName.value = undefined;
  if (!id) return;
  const request = new AbortController();
  cleanup(() => request.abort());
  void repository.agentName(id, request.signal).then(name => {
    if (!request.signal.aborted) candidateAgentName.value = name;
  }).catch(() => {
    if (!request.signal.aborted) candidateAgentName.value = null;
  });
});
function changeTab(tab: string | null) {
  if (tab !== activeTab.value && runTabs.some(({ id }) => id === tab)) emit("params", { runTab: tab });
}
const candidatePaneMin = 400;
const anchorSpace = ref(0);
let candidateRequest = 0;
async function openCandidate(position: number, opener: HTMLElement) {
  const request = ++candidateRequest;
  const split = opener.closest<SplitLayoutElement>(".evaluation-run-workspace");
  const row = split?.view === "primary" ? opener.closest("tr") : null;
  const results = row?.closest<HTMLElement>(".evaluation-results-page");
  const top = row?.getBoundingClientRect().top;
  matrixAttemptId.value = null;
  companionOpener.value = opener;
  candidateTab.value = "overview";
  candidateQuestions.value?.closeAnswer();
  candidatePosition.value = position;

  if (!row || !results || top === undefined) return;
  await nextTick();
  if (request !== candidateRequest || !row.isConnected || split?.view !== "split") return;
  const target = results.scrollTop + row.getBoundingClientRect().top - top;
  anchorSpace.value = Math.max(0, target - (results.scrollHeight - results.clientHeight));
  if (anchorSpace.value) await nextTick();
  if (request === candidateRequest) results.scrollTop = target;
}
function closeCandidate() {
  candidateRequest++;
  anchorSpace.value = 0;
  candidatePosition.value = undefined;
}
function changeCandidateTab(tab: string | null) {
  if (tab !== "overview" && tab !== "questions") return;
  if (tab === "overview") candidateQuestions.value?.closeAnswer();
  candidateTab.value = tab;
}
function returnToRun() {
  if (activeTab.value === "questions") return questions.value?.returnToCollection() ?? null;
  return companionOpener.value?.isConnected ? companionOpener.value : null;
}
function closeRunCompanion() {
  if (candidateConversation.value) candidateQuestions.value?.closeAnswer();
  else if (detailsCandidate.value) closeCandidate();
  else if (matrixAttempt.value) matrixAttemptId.value = null;
  else questions.value?.closeAnswer();
}
async function openFilteredQuestions(verdict: string | readonly string[], candidate?: number, answer?: string) {
  updateQuestions({
    questionView: null, questionOutcome: null, candidate: candidate === undefined ? null : String(candidate),
    status: null, q: null, answer: answer ?? null, verdict,
  });
  if (!answer) {
    await nextTick();
    questions.value?.focusHeading();
  }
}
function openMetric(outcome: RunAttemptOutcome) {
  void openFilteredQuestions(outcome === "unjudged" ? "unscored" : outcome);
}
watch(activeTab, () => {
  matrixAttemptId.value = null;
  closeCandidate();
});
const position = ref<number | null>(null), qualityWarning = ref("");
const selectedConfig = computed(() => props.report?.candidates.find(item => item.candidate_position === position.value));
const configurationReady = computed(() => Boolean(selectedConfig.value?.planned_attempts &&
  selectedConfig.value.scored_attempts === selectedConfig.value.planned_attempts && !runActive(props.run)));
const originalId = computed(() => props.run.source_evaluation?.run_id ?? props.run.agent_configuration?.baseline_run_id);
const originalAnswer = ref<string | null>(null);
const stage = computed(() => props.run.source_evaluation?.validation_question_set_ids?.length || props.run.agent_configuration?.purpose === "validation"
  ? "Separate question-set validation" : props.run.source_evaluation?.scope === "attempt" ? "Example comparison" :
    props.run.source_evaluation?.scope === "question_set" ? "Question-set check" : props.run.source_evaluation?.stage ? readable(props.run.source_evaluation.stage) : "");

const busy = ref(false), error = ref(""), notice = ref(""), originalError = ref(false);
const answerLinkNotice = ref<{ id: string; message: string } | null>(null);
const original = ref<Run | null>(null);
const lifetime = new AbortController();
const keys = new Map<string, string>();
const answerStore = createAnswerStore({ repository: props.repository, run: props.run, onStale: () => emit("reload") });
provide(answerStoreKey, answerStore);
watch(() => props.run, run => answerStore.update(run));
onBeforeUnmount(() => { lifetime.abort(); answerStore.dispose(); });
watch(originalId, (id, _last, cleanup) => {
  if (!id || id === props.run.id) return;
  const request = new AbortController();
  cleanup(() => request.abort());
  const signal = AbortSignal.any([request.signal, lifetime.signal]);
  original.value = null; originalError.value = false;
  void props.repository.run(id, signal).then(result => { if (!signal.aborted) original.value = result; })
    .catch(() => { if (!signal.aborted) originalError.value = true; });
}, { immediate: true });
watch([original, () => props.run.source_evaluation?.attempt_id], ([run, attemptId], _last, cleanup) => {
  originalAnswer.value = null;
  const question = run?.questions.find(item => item.candidate_attempts.some(attempt => attempt.id === attemptId));
  if (!run || !question || !attemptId) return;
  const request = new AbortController();
  cleanup(() => request.abort());
  const signal = AbortSignal.any([request.signal, lifetime.signal]);
  const read = run.answers_omitted ? props.repository.answers(run, question.id, signal) : Promise.resolve(inlineAnswers(run, question));
  void read.then(answers => {
    if (!signal.aborted) originalAnswer.value = answers.attempts.find(attempt => attempt.id === attemptId)?.candidate_answer ?? null;
  }).catch(() => undefined);
});

const rows = computed(() => props.run.questions.flatMap(question => question.candidate_attempts.map(attempt => ({
  question, attempt, judge: latestJudge(attempt),
}))));
const createdAtFormatter = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
function formatCreatedAt(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Invalid Date" : createdAtFormatter.format(date);
}
const configurationsByPosition = computed(() => new Map(rows.value.map(row => [row.attempt.candidate_position, row.attempt])));
const configurations = computed(() => [...configurationsByPosition.value.values()].sort((a, b) => a.candidate_position - b.candidate_position));
const candidateChoices = computed<ModelChoice[]>(() => configurations.value.map(item => {
  const value = String(item.candidate_position);
  const model = item.model_id ?? undefined;
  const reasoning = reasoningDisplay(reasoningChoice(item.reasoning));
  if (!model) return { value, label: evaluationCandidateLabel(item.label ?? (reasoning ? `${item.agent_id} · ${reasoning}` : item.agent_id), reasoning) };

  const modelName = formatModelName(model);
  const title = item.label && evaluationCandidateLabel(item.label, reasoning);
  const prefix = [model, modelName].find(name => title?.toLowerCase().startsWith(name.toLowerCase()) &&
    /^(?:\s|$)/.test(title.slice(name.length)));
  if (title && !prefix) return { value, model, label: title };
  const labelSuffix = title && prefix ? title.slice(prefix.length) : reasoning ? ` · ${reasoning}` : "";
  return { value, model, label: modelName, labelSuffix };
}));
const candidateLabels = computed(() => new Map(withModelLabels(candidateChoices.value).map(item => [item.value, item.label])));
const candidateFilter = computed(() => choiceFilter("candidate", "Candidate",
  [...(props.report?.candidates ?? [])].sort((a, b) => a.candidate_position - b.candidate_position)
    .map(({ candidate_position: position }) => ({ id: String(position), label: label(position) }))));
const candidateAttemptFilters = [
  choiceFilter("status", "Attempt status", ["pending", "running", "completed", "failed", "cancelled", "timed_out", "not_run", "unknown"]
    .map(id => ({ id, label: readable(id) }))),
  choiceFilter("verdict", "Verdict", [
    { id: "pass", label: "Pass" },
    { id: "fail", label: "Fail" },
    { id: "error", label: "Error" },
    { id: "pending", label: "Pending" },
    { id: "running", label: "Running" },
    { id: "unscored", label: "Not judged" },
  ], { multiple: true }),
];
const runAttemptFilters = computed(() => [candidateFilter.value, ...candidateAttemptFilters]);
const questionGroupFilters = computed(() => [candidateFilter.value, choiceFilter("questionOutcome", "Question outcome", [
  { id: "attention", label: "Needs review" },
  { id: "passed", label: "All attempts passed" },
  ...stats.value.flatMap(item => item.changes ? ["Regressed","Improved"].map(change => ({
    id: change + "-" + item.position, label: change + " · " + label(item.position),
  })) : []),
])]);
function reviewBlind() {
  emit("params", { review: "blind", answer: null });
}
const matchesReviews = computed(() => props.run.questions.every(q => q.turns[0]?.reviewed_turn_count));
const scoringJudges = computed(() => withModelLabels((props.report?.scoring_judges ?? []).map(judge => ({
  model: judge.model_id,
}))));
function label(id: number) {
  const title = configurationsByPosition.value.get(id)?.label;
  if (title && matchesReviews.value) return readable(title);
  return candidateLabels.value.get(String(id)) ?? `Candidate ${id + 1}`;
}
function candidateReasoning(position: number) {
  const attempt = configurationsByPosition.value.get(position);
  return attempt ? reasoningDisplay(reasoningChoice(attempt.reasoning)) || undefined : undefined;
}
function nameForSet(id: string) { return props.setNames.get(id) ?? id; }
const rowsByAttemptId = computed(() => new Map(rows.value.map(row => [row.attempt.id, row])));
const matrixAttempt = computed(() => activeTab.value === "overview" && matrixAttemptId.value
  ? rowsByAttemptId.value.get(matrixAttemptId.value) : undefined);
const answerReview = computed(() => {
  if (activeTab.value === "questions") return questions.value?.review;
  const row = matrixAttempt.value;
  if (!row) return;
  return {
    repository: props.repository, run: props.run, attempt: row.attempt, question: row.question,
    label: label(row.attempt.candidate_position), admin: !!props.viewer?.admin, busy: busy.value, outsideFilters: false,
    copyLinkNotice: answerLinkNotice.value?.id === row.attempt.id ? answerLinkNotice.value.message : "",
  };
});
const answerTitle = computed(() => answerReview.value ? questionLabel(answerReview.value.question.turns[0]) : undefined);
const matrixFailure = computed(() => {
  const row = matrixAttempt.value;
  if (!row) return;
  const outcome = runAttemptOutcome(row.attempt, row.judge);
  if (outcome === "fail" || outcome === "error") return outcome;
});
function openMatrixAttempt(attemptId: string, opener: HTMLElement) {
  closeCandidate();
  companionOpener.value = opener;
  matrixAttemptId.value = attemptId;
}
watch([() => matrixAttempt.value?.attempt.id, companionOpener], ([attemptId, opener], _, cleanup) => {
  if (!attemptId || !opener) return;
  const opening = new AbortController();
  cleanup(() => opening.abort());
  void nextTick(() => {
    if (opening.signal.aborted || !opener.isConnected) return;
    const split = opener.closest("acorn-split-layout");
    const resultsPane = opener.closest(".evaluation-results-page");
    if (split?.getAttribute("view") !== "split" || !resultsPane) return;

    let frame = 0;
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (opener.isConnected && split.getAttribute("view") === "split") {
          opener.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
      });
    });
    opening.signal.addEventListener("abort", () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    }, { once: true });
    const stopFollowingLayout = () => opening.abort();
    for (const event of ["keydown", "pointerdown", "wheel", "touchstart"]) {
      window.addEventListener(event, stopFollowingLayout, { capture: true, passive: true, signal: opening.signal });
    }
    observer.observe(resultsPane);
  });
}, { flush: "post" });
const configurationMenuTarget = ref<HTMLElement | null>(null);
const configurationFormTarget = ref<HTMLElement | null>(null);
function updateQuestions(changes: EvaluationParamChanges, replace = false) {
  emit("params", { ...changes, runTab: "questions" }, replace);
}
const stats = computed(() => props.report ? candidateStats(props.run, props.report) : []);
const difficulty = computed(() => questionDifficulty(props.run));
const progress = computed(() => runProgress(props.run));
const spending = computed(() => {
  const cost = props.run.status === "queued" ? null : props.report?.total_cost;
  const spent = cost?.value ?? null;
  const cap = props.run.max_cost_usd === null ? null : Number(props.run.max_cost_usd);
  const partial = cost && partialCost(cost);
  if (partial) return cap === null ? partial : `${partial} · ${formatBudgetUsd(cap)} budget`;
  if (spent === null) return cap === null ? null : `${formatBudgetUsd(cap)} budget`;
  return cap === null ? `${formatBudgetUsd(spent)} spent` : `${formatBudgetUsd(spent)} of ${formatBudgetUsd(cap)} budget`;
});
function showChanges(change: string, position: number) {
  closeCandidate();
  updateQuestions({questionView:"checks", questionOutcome:change+"-"+position, q:null, candidate:null, verdict:null, status:null, answer:null});
}
function openFailures(position: number) {
  void openFilteredQuestions(["fail", "error"], position);
}
function openMatrixFailure() {
  if (matrixAttempt.value && matrixFailure.value) {
    void openFilteredQuestions(matrixFailure.value, undefined, matrixAttempt.value.attempt.id);
  }
}
function selectConfiguration(value: number | null, warning: string) {
  position.value = value;
  qualityWarning.value = warning;
}
const experimentPath = computed(() => props.run.source_evaluation
  ? `/lab/experiments/${encodeURIComponent(props.run.source_evaluation.session_id)}` : null);
const originalPath = computed(() => {
  const source = props.run.source_evaluation;
  const id = originalId.value;
  return id && id !== props.run.id ? evaluationHref(id, source?.attempt_id ?? undefined) : null;
});
function navigate(event: MouseEvent, path: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  emit("navigate", path);
}
function openConfiguration(candidatePosition: number) {
  if (!experimentPath.value) return;
  const query = new URLSearchParams({ evaluation_run_id: props.run.id, candidate_position: String(candidatePosition) });
  emit("navigate", experimentPath.value + "?" + query);
}
async function copyLink(answerId?: string) {
  if (answerId) answerLinkNotice.value = null;
  else notice.value = "";
  let message = answerId ? "Answer link copied." : "Run link copied.";
  try {
    const url = new URL(props.link(evaluationHref(props.run.id, answerId)), window.location.origin);
    if (answerId && answerReview.value?.attempt.id === answerId) {
      if (activeTab.value === "questions") {
        if (props.params.get("questionView") === "checks") url.searchParams.set("questionView", "checks");
        else for (const verdict of props.params.getAll("verdict")) url.searchParams.append("verdict", verdict);
      }
      if (answerLayout.value !== "question-browser") url.searchParams.set("answerLayout", answerLayout.value);
    }
    await navigator.clipboard.writeText(url.href);
  } catch {
    message = answerId ? "Couldn’t copy the answer link." : "Couldn’t copy the run link.";
  }
  if (lifetime.signal.aborted) return;
  if (answerId) answerLinkNotice.value = { id: answerId, message };
  else notice.value = message;
}
async function retry(kind: RetryKind, id: string) {
  if (busy.value || !canRetry(props.run, kind, id)) return;
  const fingerprint = JSON.stringify([kind, id]);
  const key = keys.get(fingerprint) ?? crypto.randomUUID();
  keys.set(fingerprint, key);
  busy.value = true; error.value = "";
  try {
    const run = await props.repository.rerun(props.run, kind, id, key, lifetime.signal);
    if (!lifetime.signal.aborted) { keys.delete(fingerprint); emit("changed", run); }
  } catch { if (!lifetime.signal.aborted) error.value = "Couldn’t confirm the rerun. Retry this action to check the outcome."; }
  finally { busy.value = false; }
}
const reviewSources = computed(() => [...new Set(props.run.questions.map(q => {
  const turn = q.turns[0];
  if (!turn?.reviewer_type || !turn.review_split) return "Unspecified";
  return ({ ai: "AI", human: "Human", programmatic: "Exact check" })[turn.reviewer_type] + " · " + readable(turn.review_split);
}))].join(", "));
</script>
<template>
  <EvaluationBlindReview v-if="params.get('review') === 'blind' && repository.reviews"
    :run="run" :api="repository.reviews" :repository="repository" @close="emit('params', { review: null, runTab: 'settings', answer: null }, true)" />
  <template v-else>
  <AcornPageContent v-show="!covered" :value="pageContent" :tabs="runTabs" :active-tab="activeTab" tabs-label="Evaluation run sections"
    activation-mode="manual" class="evaluation-results-page" :data-composition-type="routedViews.evaluationRun.type"
    @tabs-change-request="changeTab($event.detail.value)">
    <template #title-accessories>
      <AcornTooltip>
        <AcornButton variant="ghost" size="icon-sm">
          <button type="button" aria-label="Copy run link" @click="copyLink()">
            <AppIcon name="action.copy-link" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <template #content><span>Copy run link</span></template>
      </AcornTooltip>
    </template>
    <template #title-actions><div ref="actionsTarget" class="run-title-actions"></div></template>
    <template #controls>
      <AcornViewResult v-if="resultFeedback.state !== 'ready'" :value="resultFeedback" @view-result-action-request="$emit('reload')" />
      <EvaluationRunActions :link="link" @blind="reviewBlind" :repository="repository" :run="run" :sets="sets" :admin="!!viewer?.admin" :position="position"
        :busy="busy" :configuration-ready="configurationReady" :quality-warning="qualityWarning" :actions-target="actionsTarget"
        :configuration-menu-target="configurationMenuTarget" :configuration-form-target="configurationFormTarget"
        @changed="$emit('changed', $event)" @repeat="(position, launcher) => $emit('repeat', position, launcher)" @working="busy = $event"
        @adopted="id => $emit('navigate', `/configuration/agents/${encodeURIComponent(id)}`)" @open-source="openConfiguration" />
      <AcornText v-if="notice" size="sm" role="status"><p>{{ notice }}</p></AcornText>
      <AcornText v-if="error && activeTab === 'overview' && !answerReview" size="sm" role="alert"><p>{{ error }}</p></AcornText>
    </template>
    <template #default="{ tab }">
      <section v-if="tab === 'overview'" data-composition-type="report" :style="{ paddingBlockEnd: anchorSpace ? anchorSpace + 'px' : undefined }">
        <AcornStack>
          <AcornContentSection v-if="run.status !== 'completed' || !stats.length || (!matchesReviews && stats.length > 1 && !run.repetition_summary) || progress.counts.error || progress.counts.unjudged || progress.counts.running" role="region" aria-label="Run summary">
            <EvaluationRunProgress :run="run" :progress="progress"
              :activity="run.activity ? `${readable(run.activity.kind)} · ${run.activity.done} of ${run.activity.enqueued}` : undefined" @outcome="openMetric" />
          </AcornContentSection>

          <EvaluationComparison v-if="report" :run="run" :report="report" :stats="stats" :difficulty="difficulty" :selected-attempt-id="matrixAttempt?.attempt.id" :label="label"
            :reasoning="candidateReasoning" :details-position="candidatePosition" @candidate="openCandidate" @configuration="selectConfiguration"
            @changes="showChanges" @failures="openFailures" @open-attempt="openMatrixAttempt">
            <template #configuration-menu><div ref="configurationMenuTarget"></div></template>
            <template #configuration-form><div ref="configurationFormTarget" class="configuration-form-target"></div></template>
          </EvaluationComparison>
          <LoadingStatus v-else-if="!reportError" message="Loading comparison report…" />
          <div v-else class="result-line">
            <AcornText size="sm" role="alert"><p>{{ reportError }}</p></AcornText>
            <AcornButton variant="secondary" size="sm"><button type="button" @click="$emit('refresh')">Retry report</button></AcornButton>
          </div>

        </AcornStack>
      </section>
      <section v-else-if="tab === 'questions'" data-composition-type="collection">
        <EvaluationQuestionResults v-if="activeTab === 'questions'" ref="questions" :repository="repository" :run="run" :params="params"
          :attempt-filters="runAttemptFilters" :question-group-filters="questionGroupFilters"
          :label="label" :admin="!!viewer?.admin" :busy="busy" :error="error" :answer-link-notice="answerLinkNotice"
          @params="updateQuestions" />
      </section>
      <section v-else-if="tab === 'settings'" data-composition-type="other">
        <AcornContentSection>
          <AcornStack>
            <AcornInformationList separators="none">
              <dl aria-label="Run details">
                <div><dt>Attempts scored</dt><dd>{{ progress.scored.toLocaleString() }} of {{ progress.total.toLocaleString() }}</dd></div>
                <div v-if="spending"><dt>Cost</dt><dd>{{ spending }}</dd></div>
                <div v-if="progress.elapsedSeconds !== null"><dt>Elapsed time</dt><dd>{{ formatDuration(progress.elapsedSeconds) }}</dd></div>
                <div><dt>Launched by</dt><dd>{{ run.owner_user_id === viewer?.userId ? 'You' : run.owner_user_id }}</dd></div>
                <div><dt>Launched at</dt><dd><time :datetime="run.created_at">{{ formatCreatedAt(run.created_at) }}</time></dd></div>
                <div><dt>Questions</dt><dd>{{ (run.repetition_summary?.question_count ?? new Set(run.questions.map(q => q.question_position ?? q.id)).size).toLocaleString() }}</dd></div>
                <div v-if="(run.trials_per_question ?? 1) > 1"><dt>Trials per question</dt><dd>{{ run.trials_per_question }}</dd></div>
                <div><dt>Candidates</dt><dd>{{ configurations.length.toLocaleString() }}</dd></div>
                <div><dt>Question sets</dt><dd>{{ run.question_set_ids.map(nameForSet).join(', ') }}</dd></div>
                <div v-if="matchesReviews"><dt>Reference</dt><dd>{{ reviewSources }}</dd></div>
                <div v-if="matchesReviews"><dt>Scoring</dt><dd>Agreement with the recorded verdict</dd></div>
                <div v-else>
                  <dt>Configured judge</dt>
                  <dd><span class="result-line">
                    <AcornModelChip :model="run.judge.model_id" :label="formatModelName(run.judge.model_id)" presentation="inline" />
                    <span v-if="reasoningDisplay(reasoningChoice(run.judge.reasoning))">{{ reasoningDisplay(reasoningChoice(run.judge.reasoning)) }}</span>
                  </span></dd>
                </div>
                <EvaluationCalibration :link="link" v-if="activeTab === 'settings' && !matchesReviews && repository.reviews && canReviewAnswers(run)"
                  :key="run.updated_at" :busy="busy" @blind="reviewBlind" @reserved="emit('changed', { ...run, is_holdout: true })"
                  :api="repository.reviews" :run="run" :owner="viewer?.userId === run.owner_user_id" />
                <div v-if="!matchesReviews && report?.scoring_judges?.some(j => j.model_id !== run.judge.model_id || reasoningChoice(j.reasoning) !== reasoningChoice(run.judge.reasoning))">
                  <dt>Also scored by</dt>
                  <dd><span class="result-line">
                    <AcornModelChip v-for="(judge, index) in scoringJudges" :key="index" :model="judge.model" :label="judge.label" presentation="inline" />
                  </span></dd>
                </div>
                <div v-for="item in configurations" :key="item.candidate_position">
                  <dt>{{ matchesReviews ? (item.label ? readable(item.label) : "Judge") : run.agent_configuration?.name || "Candidate" }}</dt>
                  <dd>
                    <AcornModelChip v-if="item.model_id" :model="item.model_id" :label="formatModelName(item.model_id)" :reasoning-effort="candidateReasoning(item.candidate_position)" presentation="inline" />
                    <template v-else>{{ label(item.candidate_position) }}</template>
                  </dd>
                </div>
                <template v-if="report?.run_budget?.limit">
                  <div><dt>Run budget remaining</dt><dd>{{ formatUsd(Number(report.run_budget.limit.remaining_usd)) }}</dd></div>
                  <div><dt>Unsettled holds</dt><dd>{{ formatUsd(Number(report.run_budget.limit.held_usd)) }}</dd></div>
                </template>
                <div v-else-if="report?.run_budget?.status === 'unavailable'">
                  <dt>Run budget</dt><dd>{{ report.run_budget.unavailable_reason || 'Unavailable' }}</dd>
                </div>
                <div v-if="original && stage"><dt>{{ stage }}</dt><dd>Original run {{ readable(original.status).toLowerCase() }}</dd></div>
              </dl>
            </AcornInformationList>
            <div v-if="experimentPath || originalPath" class="result-line">
              <AcornButton v-if="experimentPath" variant="secondary" size="sm"><a :href="link(experimentPath)" @click="navigate($event, experimentPath)">View source experiment</a></AcornButton>
              <AcornButton v-if="originalPath" variant="secondary" size="sm"><a :href="link(originalPath)" @click="navigate($event, originalPath)">View original evaluation</a></AcornButton>
            </div>
            <AcornText v-if="originalError" size="sm" tone="secondary"><p>The original evaluation is unavailable.</p></AcornText>
            <AcornDisclosure v-if="originalAnswer" label="Original answer" variant="section"><AcornText size="sm"><p>{{ originalAnswer }}</p></AcornText></AcornDisclosure>
          </AcornStack>
        </AcornContentSection>
      </section>
    </template>
  </AcornPageContent>
  <EvaluationWorkspaceCompanion :title="covered ? undefined : (reviewAnswerTitle ?? candidateTitle ?? answerTitle)"
    :focus-key="reviewAnswerTitle ? undefined : detailsCandidate ? `candidate-${candidatePosition}` : (matrixAttempt?.attempt.id ?? String(questions?.answerSelection ?? 0))"
    :close-label="detailsCandidate && !reviewAnswerTitle ? 'Close candidate details' : 'Close answer'"
    :return-label="detailsCandidate && !reviewAnswerTitle ? 'Back to run' : matrixAttempt ? 'Back to attempts' : 'Back to results'"
    :companion-label="detailsCandidate && !reviewAnswerTitle ? 'Candidate details' : 'Answer review'"
    :companion-min="detailsCandidate ? candidatePaneMin : undefined"
    :companion-scroll="detailsCandidate || answerReview ? 'content' : 'panel'"
    :primary-fraction="answerReview && answerLayout === 'question-browser' ? 0.6 : answerReview && answerLayout === 'compare-answers' ? 0.5 : undefined"
    :expanded="Boolean(answerReview) && answerLayout === 'review-conversations'"
    :header-content="Boolean(detailsCandidate) && !reviewAnswerTitle && !covered"
    :return-focus="returnToRun" :detail="candidateAnswerDetail" @close="closeRunCompanion" @close-detail="candidateQuestions?.closeAnswer()">
    <template #header>
      <!-- eslint-disable-next-line acorn/main-content-tabs-match-panels -- The panel stack is linked by panels-id across the surface header and body. -->
      <AcornTabs :value="candidateTab" :panels-id="candidatePanelsId" controlled label="Candidate sections"
        @tabs-change-request="changeCandidateTab($event.detail.value)">
        <div data-acorn-tabs-list="underline">
          <button type="button" data-acorn-tabs-tab="overview">Overview</button>
          <button type="button" data-acorn-tabs-tab="questions">Questions</button>
        </div>
      </AcornTabs>
    </template>
      <div v-if="reviewAnswerTitle" ref="reviewAnswerTarget" class="answer-review-body"></div>
      <AcornBox v-if="detailsCandidate" v-show="!reviewAnswerTitle" :key="detailsCandidate.position" v-drawer-scroll-fade inset="md" class="candidate-details-body">
        <div :id="candidatePanelsId" data-acorn-tabs-panels>
          <section data-acorn-tabs-panel="overview">
            <EvaluationCandidateMetrics :stats="detailsCandidate">
              <template v-if="candidateAttempt" #configuration>
                <div v-if="!matchesReviews">
                  <dt>Agent</dt>
                  <dd :aria-busy="candidateAgentName === undefined">
                    <LoadingStatus v-if="candidateAgentName === undefined" message="Loading agent name…" />
                    <AcornBadge v-else-if="candidateAgentName === null" size="sm" tone="neutral">Name unavailable</AcornBadge>
                    <template v-else>{{ candidateAgentName }}</template>
                  </dd>
                </div>
                <div v-if="candidateAttempt.model_id"><dt>Model</dt><dd><AcornModelChip :model="candidateAttempt.model_id" presentation="inline" /></dd></div>
                <div v-if="candidateReasoning(detailsCandidate.position)"><dt>Reasoning</dt><dd>{{ candidateReasoning(detailsCandidate.position) }}</dd></div>
                <div v-if="detailsCandidate.changes">
                  <dt>Compared with {{ label(detailsCandidate.changes.baseline) }}</dt>
                  <dd class="result-line">
                    <AcornButton v-if="detailsCandidate.changes.regressed" variant="link" size="sm">
                      <button type="button" @click="showChanges('Regressed', detailsCandidate.position)">{{ detailsCandidate.changes.regressed }} regressed</button>
                    </AcornButton>
                    <AcornButton v-if="detailsCandidate.changes.improved" variant="link" size="sm">
                      <button type="button" @click="showChanges('Improved', detailsCandidate.position)">{{ detailsCandidate.changes.improved }} improved</button>
                    </AcornButton>
                    <template v-if="!detailsCandidate.changes.regressed && !detailsCandidate.changes.improved">No changes</template>
                  </dd>
                </div>
              </template>
            </EvaluationCandidateMetrics>
          </section>
          <section data-acorn-tabs-panel="questions">
            <EvaluationQuestionResults ref="candidateQuestions" :repository="repository" :run="run" :position="detailsCandidate.position"
              :attempt-filters="candidateAttemptFilters"
              :label="label" :admin="!!viewer?.admin" :busy="busy" :error="error" :answer-link-notice="answerLinkNotice" />
          </section>
        </div>
      </AcornBox>
      <div v-else-if="answerReview" class="answer-review-body">
        <AcornBox v-if="error" inset="md"><AcornText size="sm" role="alert"><p>{{ error }}</p></AcornText></AcornBox>
        <EvaluationAnswer :link="link" v-bind="answerReview" :layout="answerLayout"
          @retry="retry" @copy-link="copyLink(answerReview.attempt.id)">
          <template v-if="matrixFailure" #context>
            <AcornButton variant="secondary" size="sm">
              <button type="button" @click="openMatrixFailure">Open attempt in Questions</button>
            </AcornButton>
          </template>
        </EvaluationAnswer>
      </div>
      <template #detail="{ headerTargets }">
        <Teleport :to="reviewAnswerTarget ?? 'body'" :disabled="!candidateConversation || !reviewAnswerTarget">
          <div v-if="candidateAnswer" class="answer-review-body">
            <AcornBox v-if="error" inset="md"><AcornText size="sm" role="alert"><p>{{ error }}</p></AcornText></AcornBox>
            <EvaluationAnswer :link="link" v-bind="candidateAnswer" :header-targets="candidateConversation ? undefined : headerTargets"
              @retry="retry" @copy-link="copyLink(candidateAnswer.attempt.id)" />
          </div>
        </Teleport>
      </template>
  </EvaluationWorkspaceCompanion>
  </template>
</template>
<style scoped>
.configuration-form-target:empty { display: none; }
.candidate-details-body { min-block-size: 0; min-inline-size: 0; block-size: 100%; inline-size: 100%; overflow: auto; }
.answer-review-body { display: flex; flex-direction: column; flex: 1; min-block-size: 0; min-inline-size: 0; }
.evaluation-results-page { min-block-size: 0; block-size: 100%; overflow: auto; }
.result-line { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); align-items: center; }
@media (max-width: 600px) {
  .run-title-actions { max-inline-size: 60vw; }
}
</style>
