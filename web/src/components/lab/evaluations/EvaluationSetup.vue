<script setup lang="ts">
import { judgeAgentId } from "../../../lib/evaluations/contracts";
import { estimateRunCost } from "../../../lib/evaluations/analysis";
import { formatUsd, formatBudgetUsd, questionLabel } from "./evaluation-format";
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, useId, watch } from "vue";
import { AcornBadge, AcornButton, AcornCheckbox, AcornFormField, AcornInformationList, AcornInlineAlert, AcornInput,
  AcornStack, AcornSwitch, AcornTooltip } from "@es-agentflow/acorn-ui-vue";
import { AcornItemManagement } from "@es-agentflow/acorn-ui-vue/item-management";
import { AcornHeading, AcornText } from "../../AcornTypography";
import CreateWizardPage from "../../CreateWizardPage.vue";
import AppIcon from "../../AppIcon.vue";
import LoadingStatus from "../../LoadingStatus.vue";
import SettingsSection from "../../settings/SettingsSection.vue";
import EvaluationConfirmation from "./EvaluationConfirmation.vue";
import ModelReasoningPicker from "../../ModelReasoningPicker.vue";
import EvaluationQuestionSetPicker from "./EvaluationQuestionSetPicker.vue";
import { effortLabel } from "../../../lib/agents/reasoning";
import { formatModelName, withSavedModel } from "../../../lib/model-display";
import EvaluationSelect from "./EvaluationSelect.vue";
import { attempts, evaluationRunNameLimit, hasDistinctCandidates, makeReasoning, reasoningChoice, validCap, validInput } from "../../../lib/evaluations/state";
import type { Attempt, EvaluationsRepository, MonthlyBudget, Preflight, QuestionSet, Reasoning, Report, Run, RunInput, SetupOptions } from "../../../lib/evaluations/contracts";

const props = defineProps<{ headingId: string; repository: EvaluationsRepository; selected: string[]; source: Run | null; sourceReport?: Report | null; holdout?: boolean; position?: number }>();
const emit = defineEmits<{ "create-set": []; close: []; launched: [run: Run]; "sets-loaded": [sets: QuestionSet[]] }>();
const available = ref<SetupOptions | null>(null);
const name = ref(props.holdout
  ? [...(props.source?.name ? `Independent test of ${props.source.name}` : "Independent test")].slice(0, evaluationRunNameLimit).join("")
  : props.source?.name ?? "");
const runName = computed(() => name.value.trim());
const nameOverLimit = computed(() => [...runName.value].length > evaluationRunNameLimit);
const selected = ref(props.holdout ? [...props.source!.holdout_set_ids!] : [...(props.source?.question_set_ids ?? props.selected)]);
const sets = ref<QuestionSet[]>([]);
function loaded(items: QuestionSet[]) {
  sets.value = items;
  emit("sets-loaded", items);
}
const selectedQuestions = computed(() => sets.value.filter(set => selected.value.includes(set.id)).flatMap(set => set.questions));
const reviewRun = computed(() => Boolean((props.source?.questions ?? selectedQuestions.value)[0]?.turns[0]?.reviewed_turn_count));

const originals = props.source ? [...new Map(attempts(props.source).map(item => [item.candidate_position, item])).values()]
  .filter(item => props.position === undefined || item.candidate_position === props.position) : [];
const agent = ref(originals[0]?.agent_id ?? "");
const candidate = computed(() => available.value?.models.filter(item => !reviewRun.value || item.judge).map(item => ({
  value: item.id, label: item.name, model: item.id, provider: item.provider, judge: item.judge,
})) ?? []);
function savedReasoning(config?: Reasoning) {
  const value = config ? reasoningChoice(config) : "";
  if (value === "default" || value === "omitted") return props.holdout ? value : "";
  return value === "none" ? "disabled" : value;
}
const configs = ref<{ id: string; model: string; reasoning: string; original?: Attempt }[]>(originals.length ? originals.map(item => ({ id: crypto.randomUUID(), model: item.model_id ?? "",
  reasoning: savedReasoning(item.reasoning), original: item })) : [{ id: crypto.randomUUID(), model: "", reasoning: "", original: undefined }]);
const candidateEdit = ref<{ id: string; model: string; reasoning: string; added: boolean } | null>(null);
const addCandidateButton = ref<HTMLButtonElement | null>(null);
const configuredJudge = "__configured_judge__";
const judgeSelection = ref(props.source?.judge.model_id ?? configuredJudge);
const judgeModel = computed(() => judgeSelection.value === configuredJudge ? "" : judgeSelection.value);
const judgeReasoning = ref(savedReasoning(props.source?.judge.reasoning));
const needsReasoning = computed(() => configs.value.some(item => item.model && !item.reasoning) ||
  Boolean(!reviewRun.value && judgeModel.value && !judgeReasoning.value));
const runCandidates = computed<RunInput["candidates"]>(() => configs.value.map(item => ({
  model_id: item.model,
  reasoning: item.original && item.model === item.original.model_id && item.reasoning === reasoningChoice(item.original.reasoning)
    ? item.original.reasoning : makeReasoning(item.reasoning),
  ...(item.original && reuse.value === "replay" ? { source_candidate_position: item.original.candidate_position } : {}),
})));
const maxCost = ref(props.source?.max_cost_usd?.replace(/(\.\d{2})0+$/, "$1") ?? "");
const trials = ref(String(props.source?.trials_per_question ?? 1));
const repeated = computed(() => Number(trials.value) > 1);
const optionalCap = ref(Boolean(maxCost.value));
const capEnabled = computed(() => repeated.value || optionalCap.value);
const savedRows = computed(() => props.source?.questions.filter(q => (q.trial_number ?? 1) === 1) ?? []);
const selectedRows = ref(savedRows.value.map(q => q.id));
const reuse = ref("replay");
const acknowledged = ref(false);
const capNeedsAmount = computed(() => capEnabled.value && !validCap(maxCost.value));
const capSwitchId = useId(), capAmountId = useId();
const currentSets = ref(!!props.holdout);
watch(currentSets, active => {
  if (active && reviewRun.value) selected.value = [];
});
const savedQuestions = computed(() => props.source && !currentSets.value);
const agentHelp = computed(() => {
  if (reviewRun.value || !agent.value || savedQuestions.value || !available.value?.agents.length ||
    available.value.agents.some(item => item.id === agent.value)) return undefined;
  return props.source ? "Turn off Use current question sets to use this saved agent." : "Select an eligible agent.";
});
const candidateWarning = computed(() => {
  if (!savedQuestions.value && sets.value.length) {
    const questions = selectedQuestions.value;
    if (questions.some(q => Boolean(q.turns[0]?.reviewed_turn_count) !== reviewRun.value)) {
      return "Run reviewed answers separately from agent questions.";
    }
    if (new Set(questions.map(q => q.turns[0]?.review_split)).size > 1) return "Run improvement sets separately from reviews reserved for testing.";
  }
  if (!runCandidates.value.length) return "Add at least one candidate to run the evaluation.";
  if (!savedQuestions.value && configs.value.some(item => item.model && !candidate.value.some(option => option.value === item.model))) {
    return "Choose an available model for each candidate.";
  }
  if (configs.value.every(item => item.model && item.reasoning) && !hasDistinctCandidates(runCandidates.value)) {
    return "Choose a different model or reasoning setting for each candidate.";
  }
  return undefined;
});
const judgeNotice = computed(() => {
  if (!judgeModel.value) {
    if (!reviewRun.value && accepted.value && !candidate.value.some(option => option.value === accepted.value?.judge.model_id && option.judge)) {
      return "Configured judge unavailable. Choose an available judge model.";
    }
    return undefined;
  }
  if (!savedQuestions.value && !candidate.value.some(option => option.value === judgeModel.value && option.judge)) {
    return "Choose an available judge model.";
  }
  return undefined;
});
const response = ref<{ fingerprint: string; value: Preflight } | null>(null);
const monthlyBudget = ref<MonthlyBudget | null>(null);
const error = ref(""), preflightError = ref("");
const loading = ref(false), checking = ref(false), busy = ref(false);
const wizard = ref<InstanceType<typeof CreateWizardPage> | null>(null);
const candidateWarningId = useId();
const launchWarningId = useId();
const headroomHeadingId = useId();
const discardOpen = ref(false);
const discardSource = shallowRef<HTMLElement | null>(null);
const draft = computed(() => JSON.stringify([runName.value, agent.value, [...selected.value].sort(),
  configs.value.map(item => {
    const values = candidateEdit.value?.id === item.id ? candidateEdit.value : item;
    return [values.model, values.reasoning, item.original?.candidate_position];
  }), judgeSelection.value,
  judgeReasoning.value, trials.value, reuse.value, selectedRows.value, capEnabled.value, capEnabled.value ? maxCost.value : null, currentSets.value]));
const initialDraft = shallowRef(draft.value);
let leave: (() => void) | undefined;
const requiresLeaveGuard = computed(() => busy.value || draft.value !== initialDraft.value);
function requestLeave(proceed: () => void) {
  if (busy.value || discardOpen.value) return;
  if (!requiresLeaveGuard.value) { proceed(); return; }
  discardSource.value = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  leave = proceed;
  discardOpen.value = true;
}
function dismissDiscard() { leave = undefined; discardOpen.value = false; }
function discard() {
  const proceed = leave;
  dismissDiscard();
  proceed?.();
}
const addedSet = ref("");
function addSet(id: string) {
  selected.value.push(id);
  addedSet.value = id;
}
defineExpose({ addSet, focusHeading: () => wizard.value?.focusHeading(), requiresLeaveGuard, requestLeave });
const lifetime = new AbortController();
const unconfirmedLaunches = ref(new Map<string, string>());
const choose = (value: string, choices: { value: string; label: string }[], savedLabel = value) =>
  value && !choices.some(choice => choice.value === value) ? [{ value, label: `${savedLabel} (saved)` }, ...choices] : choices;
const agentChoices = computed(() => choose(agent.value, [
  { value: "", label: "Choose an agent" },
  ...(available.value?.agents ?? []).map(item => ({ value: item.id, label: item.name })),
]));
function reasoningOptions(id: string, value: string) {
  const model = available.value?.models.find(item => item.id === id);
  const efforts = model?.reasoning.filter(effort => effort !== "default" && effort !== "omitted") ?? [];
  const settings = efforts.length ? efforts.map(effort => effort === "none" ? "disabled" : effort) : ["disabled"];
  return choose(value, [...new Set(settings)].map(value => ({ value, label: value === "disabled" ? "Off" : effortLabel(value) })), effortLabel(value));
}
function modelEffort(id: string) {
  const model = available.value?.models.find(item => item.id === id);
  const effort = model?.defaultEffort;
  const options = reasoningOptions(id, "");
  return options.find(option => option.value === (effort === "none" ? "disabled" : effort))?.value
    ?? (options.length === 1 ? options[0]!.value : "");
}
let customized = false;
watch([agent, reviewRun], ([, review], [, previous]) => {
  if (props.source || (review === previous && (customized || candidateEdit.value))) return;
  customized = false;
  candidateEdit.value = null;
  const current = available.value?.agents.find(item => item.id === agent.value);
  const model = !reviewRun.value && candidate.value.find(option => option.value === current?.model);
  const configured = savedReasoning(current?.reasoning ?? undefined);
  const reasoning = model && reasoningOptions(model.value, "").some(option => option.value === configured)
    ? configured : model ? modelEffort(model.value) : "";
  configs.value = [{ id: crypto.randomUUID(), model: model ? model.value : "", reasoning }];
});
watch(() => candidateEdit.value?.model, (model, previous) => {
  if (candidateEdit.value && previous !== undefined && model) candidateEdit.value.reasoning = modelEffort(model);
});
const candidateReasoningChoices = computed(() => {
  const edit = candidateEdit.value;
  if (!edit?.model) return [];
  return reasoningOptions(edit.model, edit.reasoning);
});
const candidateItems = computed(() => configs.value.map(item => {
  if (!item.model) return { id: item.id, label: "Model not selected" };
  const model = candidate.value.find(option => option.value === item.model)?.label ?? formatModelName(item.model);
  const reasoning = reasoningOptions(item.model, item.reasoning).find(option => option.value === item.reasoning)?.label;
  const prefix = item.original?.label && reuse.value === "replay" ? item.original.label + " — " : "";
  return { id: item.id, label: `${prefix}${model} · ${reasoning ?? "Choose reasoning"}` };
}));
async function load() {
  loading.value = true; error.value = "";
  try {
    const setup = await props.repository.setup(lifetime.signal);
    if (lifetime.signal.aborted) return;
    available.value = setup;
    if (props.source && !agent.value) {
      const pristine = draft.value === initialDraft.value;
      agent.value = setup.agents[0]?.id ?? "";
      if (pristine) initialDraft.value = draft.value;
    }
    if (!setup.agents.length || !setup.models.length) error.value = "No eligible agents or models are available for evaluation.";
  } catch { if (!lifetime.signal.aborted) error.value = "Eligible evaluation agents or models could not be loaded."; }
  finally { loading.value = false; }
}
async function loadMonthlyBudget() {
  const budget = await props.repository.monthlyBudget(lifetime.signal).catch(() => null);
  if (!lifetime.signal.aborted) monthlyBudget.value ??= budget;
}
onMounted(() => {
  void load();
  void loadMonthlyBudget();
});
onBeforeUnmount(() => lifetime.abort());

const input = computed<RunInput | null>(() => {
  if (candidateWarning.value || !available.value || error.value || needsReasoning.value) return null;
  if (!savedQuestions.value && ((!reviewRun.value && !available.value.agents.some(item => item.id === agent.value)) ||
    configs.value.some(item => !available.value?.models.some(model => model.id === item.model)) ||
    !reviewRun.value && judgeModel.value && !available.value.models.some(item => item.id === judgeModel.value && item.judge))) return null;
  const body: RunInput = {
    ...(!capNeedsAmount.value && repeated.value ? { trials_per_question: Number(trials.value) } : {}),
    ...(props.source && reuse.value === "questions_and_judge" ? { source_reuse: reuse.value } : {}),
    ...(savedQuestions.value && selectedRows.value.length !== savedRows.value.length ? { source_question_ids: selectedRows.value } : {}),
    ...(runName.value ? { name: runName.value } : {}),
    agent_id: reviewRun.value && !props.source ? judgeAgentId : agent.value,
    question_set_ids: savedQuestions.value ? [...props.source!.question_set_ids] : [...selected.value],
    candidates: runCandidates.value,
    ...!reviewRun.value && judgeModel.value ? { judge: {
      model_id: judgeModel.value,
      reasoning: props.source?.judge.model_id === judgeModel.value && reasoningChoice(props.source.judge.reasoning) === judgeReasoning.value
        ? props.source.judge.reasoning : makeReasoning(judgeReasoning.value),
    } } : {},
    max_cost_usd: capEnabled.value && !capNeedsAmount.value ? maxCost.value : null,
    ...(props.source ? { source_run_id: props.source.id, use_current_question_sets: currentSets.value } : {}),
  };
  return validInput(body) ? body : null;
});
const repetitions = computed(() => capNeedsAmount.value ? Number(trials.value) : 1);
const fingerprint = computed(() => input.value ? JSON.stringify(input.value) : null);
const retryLaunch = computed(() => !!fingerprint.value && unconfirmedLaunches.value.has(fingerprint.value));
const accepted = computed(() => response.value?.fingerprint === fingerprint.value ? response.value.value : null);
const volume = computed(() => {
  if (!accepted.value) return "";
  const attempts = accepted.value.candidate_slots * repetitions.value;
  const judgments = accepted.value.judge_slots * repetitions.value;
  return `${attempts} ${attempts === 1 ? "attempt" : "attempts"}` +
    (reviewRun.value ? "" : ` and ${judgments} ${judgments === 1 ? "judgment" : "judgments"}`);
});
const replayCost = computed(() => {
  const { source, sourceReport } = props;
  if (!source || sourceReport?.run_id !== source.id || sourceReport.status !== "completed" ||
      sourceReport.total_cost.status !== "available" || sourceReport.total_cost.value === null ||
      !savedQuestions.value || reuse.value !== "replay" || selectedRows.value.length !== savedRows.value.length ||
      configs.value.length !== sourceReport.candidates.length ||
      configs.value.some(row => row.model !== row.original?.model_id || row.reasoning !== savedReasoning(row.original?.reasoning)) ||
      (!reviewRun.value && (judgeModel.value !== source.judge.model_id || judgeReasoning.value !== savedReasoning(source.judge.reasoning)))) return null;
  return sourceReport.total_cost.value * Number(trials.value) / (source.trials_per_question ?? 1);
});
const estimate = computed(() => {
  if (!available.value || !accepted.value) return null;
  const questions = savedQuestions.value ? savedRows.value.filter(row => selectedRows.value.includes(row.id)) : selectedQuestions.value;
  const count = questions.length * configs.value.length * Number(trials.value);
  if (count !== accepted.value.candidate_slots * repetitions.value) return null;
  return replayCost.value ?? estimateRunCost(available.value.models, configs.value.map(item => item.model),
    reviewRun.value ? null : accepted.value.judge.model_id, questions.map(q => q.turns.length), Number(trials.value));
});
const headroom = computed(() => [
  { label: "Shared remaining", amount: monthlyBudget.value?.shared_budget?.remaining_usd },
  { label: "Personal remaining", amount: monthlyBudget.value?.user_budget?.remaining_usd },
]);
const judgeChoices = computed(() => {
  const resolved = judgeModel.value ? undefined : accepted.value?.judge.model_id;
  const name = resolved && (candidate.value.find(choice => choice.value === resolved)?.label ?? formatModelName(resolved));
  return withSavedModel(judgeSelection.value, [
    { value: configuredJudge, label: name ? `Use configured judge (${name})` : "Use configured judge" },
    ...candidate.value.filter(option => option.judge),
  ]);
});
const judgeReasoningChoices = computed(() => judgeModel.value ? reasoningOptions(judgeModel.value, judgeReasoning.value) : []);
const retry = ref(0);
watch([fingerprint, retry], ([key], _previous, cleanup) => {
  const body = input.value;
  response.value = null;
  preflightError.value = "";
  checking.value = Boolean(key);
  if (!key || !body) return;
  const controller = new AbortController();
  const signal = AbortSignal.any([lifetime.signal, controller.signal]);
  const timer = setTimeout(async () => {
    try {
      const result = await props.repository.preflight(body, signal);
      if (!signal.aborted && fingerprint.value === key) {
        response.value = { fingerprint: key, value: result };
        monthlyBudget.value = result;
      }
    } catch {
      if (!signal.aborted) preflightError.value = props.source
        ? "The saved setup could not be preflighted. Repeating it requires a workspace that supports saved-run inputs."
        : "Preflight could not verify the limits for this setup.";
    } finally { if (!signal.aborted) checking.value = false; }
  }, 250);
  cleanup(() => { clearTimeout(timer); controller.abort(); });
});
const effects = computed(() => accepted.value?.tool_effects_to_acknowledge ?? []);
watch(accepted, () => { acknowledged.value = false; });
const ready = computed(() => !judgeNotice.value && !capNeedsAmount.value && (!effects.value.length || acknowledged.value) && accepted.value?.budget_status === "available" && !checking.value && !busy.value && !candidateEdit.value);
const launchLabel = computed(() => {
  if (checking.value) return "Checking limits…";
  return retryLaunch.value ? "Retry launch" : "Run evaluation";
});
const invalidCap = computed(() => Boolean(maxCost.value) && capNeedsAmount.value);
function addCandidate() {
  const item = { id: crypto.randomUUID(), model: "", reasoning: "" };
  configs.value.push(item);
  candidateEdit.value = { ...item, added: true };
}
function editCandidate(id: string) {
  const item = configs.value.find(item => item.id === id);
  if (item) candidateEdit.value = { id, model: item.model, reasoning: item.reasoning, added: false };
}
function applyCandidate(id: string) {
  const edit = candidateEdit.value;
  const item = configs.value.find(item => item.id === id);
  if (!edit || edit.id !== id || !item || !edit.model || !edit.reasoning) return;
  customized = true;
  item.model = edit.model;
  item.reasoning = edit.reasoning;
  candidateEdit.value = null;
}
function removeCandidate(id: string) {
  configs.value = configs.value.filter(item => item.id !== id);
}
function cancelCandidate(id: string) {
  if (candidateEdit.value?.id !== id) return;
  if (candidateEdit.value.added) removeCandidate(id);
  candidateEdit.value = null;
}
async function launch() {
  const body = input.value, key = fingerprint.value;
  if (!body || !key || !ready.value) return;
  const request = unconfirmedLaunches.value.get(key) ?? crypto.randomUUID();
  busy.value = true;
  try {
    const run = await props.repository.launch(effects.value.length ? { ...body, acknowledged_tool_effects: effects.value } : body, request, lifetime.signal);
    if (!lifetime.signal.aborted) {
      unconfirmedLaunches.value.delete(key);
      emit("launched", run);
    }
  } catch {
    if (!lifetime.signal.aborted) unconfirmedLaunches.value.set(key, request);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <CreateWizardPage ref="wizard" :heading-id="headingId" :title="holdout ? 'Run held-out questions' : source ? 'Set up a repeat run' : 'New evaluation'" @submit="launch">
    <LoadingStatus v-if="loading" message="Loading evaluation setup…" />
    <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
      <p data-acorn-inline-alert-message>{{ error }}</p>
      <div data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="loading" @click="load">Retry setup</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornStack v-if="available" class="settings-card-stack">
      <AcornInput>
        <AcornFormField label="Evaluation name" layout="vertical"
          :error-message="nameOverLimit ? `Use ${evaluationRunNameLimit} characters or fewer.` : undefined">
          <input v-model="name" name="name" type="text" placeholder="Optional" :disabled="busy">
        </AcornFormField>
      </AcornInput>
      <SettingsSection v-if="holdout" variant="card" title="Saved configurations">
        <AcornText v-for="item in candidateItems" :key="item.id"><p>{{ item.label }}</p></AcornText>
        <AcornText v-if="!reviewRun" tone="secondary"><p>Judge: {{ formatModelName(judgeModel) }}</p></AcornText>
        <AcornInlineAlert v-if="candidateWarning || judgeNotice || agentHelp" tone="warning" announcement="polite">
          <p :id="candidateWarningId" data-acorn-inline-alert-message>{{ candidateWarning || judgeNotice || agentHelp }}</p>
        </AcornInlineAlert>
      </SettingsSection>
      <SettingsSection v-else variant="card" :title="reviewRun ? 'Judge configurations' : 'Agent and candidates'">
        <EvaluationSelect v-if="source && !reviewRun" v-model="reuse" label="Agent configuration" :disabled="busy"
          :choices="[{value:'replay',label:'Saved configuration'},{value:'questions_and_judge',label:'Current configuration'}]" />
        <div data-acorn-settings-rows>
          <EvaluationSelect v-if="!reviewRun" v-model="agent" label="Agent under test" :choices="agentChoices"
            :disabled="busy || !!source" :help-text="agentHelp" />
          <div>
            <fieldset data-acorn-fieldset>
              <legend v-if="!reviewRun">Candidates</legend>
              <AcornStack gap="--acorn-space-md">
                <AcornItemManagement v-show="candidateItems.length" class="evaluation-candidates" label="Candidates" :items="candidateItems" editable icon-row-actions
                  :disabled="busy" :editing-id="candidateEdit?.id" :apply-disabled="!candidateEdit?.model || !candidateEdit?.reasoning"
                  apply-label="Apply candidate" :fallback-focus-element="addCandidateButton"
                  @edit="editCandidate" @apply="applyCandidate" @cancel="cancelCandidate" @remove="removeCandidate">
                  <template #editor>
                    <ModelReasoningPicker v-if="candidateEdit" v-model="candidateEdit.model" v-model:reasoning="candidateEdit.reasoning"
                      :choices="withSavedModel(candidateEdit.model, candidate)" :reasoning-choices="candidateReasoningChoices" :disabled="busy" />
                  </template>
                </AcornItemManagement>
                <AcornInlineAlert v-if="candidateWarning" tone="warning" announcement="polite">
                  <p :id="candidateWarningId" data-acorn-inline-alert-message>{{ candidateWarning }}</p>
                </AcornInlineAlert>
                <AcornButton variant="secondary" size="sm"><button ref="addCandidateButton" type="button"
                  :disabled="busy || !!candidateEdit" @click="addCandidate">
                  <AppIcon name="action.add" data-acorn-button-icon="start" />Add candidate
                </button></AcornButton>
              </AcornStack>
            </fieldset>
          </div>
        </div>
      </SettingsSection>
      <SettingsSection variant="card" title="Questions">
        <AcornStack gap="--acorn-space-md">
          <AcornCheckbox v-if="source && !holdout"><label><input v-model="currentSets" type="checkbox" :disabled="busy">{{ reviewRun ? 'Choose another question set' : 'Use current question sets' }}</label></AcornCheckbox>
          <template v-if="savedQuestions">
            <AcornText size="sm"><p>Saved questions from this run ({{ savedRows.length }})</p></AcornText>
            <AcornCheckbox v-for="(question,index) in savedRows" :key="question.id"><label>
              <input v-model="selectedRows" type="checkbox" :value="question.id" :disabled="busy"><template v-if="reviewRun">Answer {{ index + 1 }} — </template>{{ questionLabel(question.turns[0]) }}
            </label></AcornCheckbox>
            <AcornText v-if="!selectedRows.length" role="alert"><p>Select at least one question.</p></AcornText>
          </template>
          <EvaluationQuestionSetPicker v-else :key="addedSet" v-model="selected" :reviews="source ? reviewRun : undefined" :repository="repository" :disabled="busy || !!holdout"
            @loaded="loaded" />
          <AcornButton v-if="!source && !reviewRun" variant="secondary" size="sm">
            <button type="button" :disabled="busy" @click="emit('create-set')">New question set</button>
          </AcornButton>
          <EvaluationSelect v-model="trials" label="Trials per question" :disabled="busy || !!holdout"
            :choices="['1','2','3','4','5'].map(value => ({value,label:value}))" />
          <AcornTooltip v-if="estimate !== null">
            <span tabindex="0"><AcornText size="sm" tone="secondary"><span>{{ volume }} (estimated {{ formatUsd(estimate) }})</span></AcornText></span>
            <template #content><span v-if="replayCost !== null">Based on the original run’s cost per trial. Actual usage varies.</span><span v-else>Assumes {{ reviewRun ? '5k input tokens per review' : '20k input tokens per agent turn and 5k per judgment' }} and 500 output tokens per call at uncached rates. Actual usage varies.</span></template>
          </AcornTooltip>
          <AcornText v-else-if="accepted" size="sm" tone="secondary"><p>{{ volume }}</p></AcornText>
        </AcornStack>
      </SettingsSection>
      <SettingsSection v-if="!reviewRun && !holdout" variant="card" title="Judge settings">
        <ModelReasoningPicker v-model="judgeSelection" v-model:reasoning="judgeReasoning" label="Model and reasoning"
          :choices="judgeChoices" :reasoning-choices="judgeReasoningChoices" :disabled="busy" />
        <AcornInlineAlert v-if="judgeNotice" tone="warning" announcement="polite">
          <p data-acorn-inline-alert-message>{{ judgeNotice }}</p>
        </AcornInlineAlert>
      </SettingsSection>
      <SettingsSection variant="card" title="Run limits">
        <div data-acorn-settings-rows>
          <div v-if="!repeated" data-acorn-settings-action-row>
            <label :for="capSwitchId"><AcornText><span>Limit run cost</span></AcornText></label>
            <AcornSwitch>
              <input :id="capSwitchId" v-model="optionalCap" type="checkbox" role="switch" :aria-controls="capAmountId" :disabled="busy">
            </AcornSwitch>
          </div>
          <div :id="capAmountId" :hidden="!capEnabled">
            <AcornInput>
              <AcornFormField label="Maximum cost (USD)" width="small"
                :help-text="repeated ? 'Required for multiple trials.' : capEnabled && !maxCost ? 'Enter an amount to run with a cost limit.' : undefined"
                :error-message="invalidCap ? 'Enter an amount above $0 and below $10 million, with up to eight decimal places.' : undefined">
                <input v-model="maxCost" inputmode="decimal" placeholder="e.g. 2.00" required :disabled="busy || !capEnabled">
              </AcornFormField>
            </AcornInput>
          </div>
        </div>
      </SettingsSection>
    </AcornStack>
    <AcornCheckbox v-if="effects.length"><label><input v-model="acknowledged" type="checkbox" :disabled="busy">
      Allow these tools to make live changes during this run: {{ effects.join(', ') }}
    </label></AcornCheckbox>
    <AcornStack v-if="preflightError || accepted?.budget_status === 'unavailable' || (retryLaunch && !busy)" gap="--acorn-space-sm">
      <AcornInlineAlert v-if="preflightError" tone="critical" announcement="assertive">
        <p data-acorn-inline-alert-message>{{ preflightError }}</p>
        <div data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="retry++">Retry preflight</button></AcornButton>
        </div>
      </AcornInlineAlert>
      <AcornInlineAlert v-if="accepted?.budget_status === 'unavailable'" tone="critical" announcement="assertive">
        <p data-acorn-inline-alert-message>{{ accepted.budget_unavailable_reason || "Evaluation budget is unavailable." }}</p>
      </AcornInlineAlert>
      <AcornInlineAlert v-if="retryLaunch && !busy" tone="critical" announcement="assertive">
        <p :id="launchWarningId" data-acorn-inline-alert-message>Couldn’t confirm the launch of this evaluation.</p>
      </AcornInlineAlert>
    </AcornStack>
    <template #rail>
      <aside :aria-labelledby="headroomHeadingId">
        <AcornHeading size="lg"><h2 :id="headroomHeadingId">Monthly budget remaining</h2></AcornHeading>
        <AcornInformationList layout="stacked" separators="none">
          <dl aria-live="polite">
            <div v-for="row in headroom" :key="row.label">
              <dt>{{ row.label }}</dt>
              <dd>
                <template v-if="row.amount">{{ formatBudgetUsd(Number(row.amount)) }}</template>
                <AcornBadge v-else tone="neutral" size="sm">N/A</AcornBadge>
              </dd>
            </div>
          </dl>
        </AcornInformationList>
      </aside>
    </template>
    <template #actions>
      <AcornStack direction="inline" gap="--acorn-space-sm">
        <AcornButton variant="secondary"><button type="button" :disabled="busy" @click="requestLeave(() => emit('close'))">Cancel</button></AcornButton>
        <AcornButton v-if="available" variant="primary" :loading="checking || busy">
          <button type="submit" :disabled="!ready && !checking && !busy"
            :aria-describedby="retryLaunch && !busy ? launchWarningId : candidateWarning ? candidateWarningId : undefined">
            {{ launchLabel }}
          </button>
        </AcornButton>
      </AcornStack>
    </template>
  </CreateWizardPage>
  <EvaluationConfirmation :open="discardOpen" :source="discardSource" title="Discard this evaluation setup?"
    message="Changes to this evaluation setup will be lost." confirm="Discard changes" cancel="Keep editing"
    @accept="discard" @dismiss="dismissDiscard" />
</template>

<style scoped>
.evaluation-candidates :deep([data-acorn-managed-item-label] strong) {
  /* stylelint-disable-next-line property-disallowed-list, acorn/app-css-layout-only -- Item Management has no regular-weight summary variant. */
  font-weight: var(--acorn-text-font-weight);
}
</style>
