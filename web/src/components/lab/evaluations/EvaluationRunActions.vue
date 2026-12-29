<script setup lang="ts">
import { effortLabel } from "../../../lib/agents/reasoning";
import { formatModelName } from "../../../lib/model-display";
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from "vue";
import { AcornModelChip, AcornButton, AcornCheckbox, AcornForm, AcornFormField, AcornInput, AcornMenu, AcornMenuItem, AcornRadio, AcornRadioGroup, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import EvaluationConfirmation from "./EvaluationConfirmation.vue";
import ModelReasoningPicker from "../../ModelReasoningPicker.vue";
import CreateDialog from "../../CreateDialog.vue";
import type { BulkInput, BulkKind, BulkPreflight, EvaluationsRepository, QuestionSet, Run } from "../../../lib/evaluations/contracts";
import { canReviewAnswers, latestAttempts } from "../../../lib/evaluations/analysis";
import { formatUsd, setTitle } from "./evaluation-format";
import { latestJudge, makeReasoning, runActive, validCap } from "../../../lib/evaluations/state";

const props = defineProps<{ link: (path: string) => string; repository: EvaluationsRepository; run: Run; sets: QuestionSet[]; admin: boolean; position: number | null; configurationLabel: string; busy: boolean; configurationReady: boolean; qualityWarning: string;
  actionsTarget?: HTMLElement | null; configurationMenuTarget?: HTMLElement | null; configurationFormTarget?: HTMLElement | null }>();
const emit = defineEmits<{ blind: []; changed: [run: Run]; repeat: [position: number | undefined, launcher: HTMLElement | null]; adopted: [agentId: string]; working: [value: boolean]; "open-source": [position: number] }>();
const confirmCancel = ref(false), cancelSource = ref<HTMLElement | null>(null);
const bulk = ref<BulkKind | null>(null), failedOnly = ref(false), includeUnknown = ref(false);
const preflight = ref<BulkPreflight | null>(null), error = ref(""), loading = ref(false), check = ref(0);
const judge = ref(""), judgeReasoning = ref("default"), judgeModels = ref<{ id: string; name: string; provider?: string; reasoning: string[] }[]>([]);
const judgeChoices = computed(() => [
  { value: "", label: "Saved judge" },
  ...judgeModels.value.map(model => ({ value: model.id, label: model.name, model: model.id, provider: model.provider })),
]);
const judgeEfforts = computed(() => {
  const efforts = judgeModels.value.find(item => item.id === judge.value)?.reasoning ?? [];
  return efforts.length ? [{ value: "default", label: "Model Default" }, ...efforts.map(value => ({ value, label: effortLabel(value) }))] : [];
});
const acceptQuality = ref(false);
const adoptFormId = useId(), configurationMenu = ref<HTMLButtonElement | null>(null), adoptName = ref<HTMLInputElement | null>(null);
const configMode = ref<"adopt" | "validate" | null>(null), name = ref(""), maxCost = ref(""), selectedSets = ref<string[]>([]);
const validationHeading = ref<HTMLElement | null>(null), configurationError = ref("");
const lifetime = new AbortController();
const keys = new Map<string, string>();
const active = computed(() => runActive(props.run));
const bulkAvailable = computed(() => !active.value && props.run.status !== "cancelled");
const busyReason = computed(() => props.busy ? "A run action is in progress." : "");
const repeatReason = computed(() => busyReason.value || (!props.run.questions.length ? "This run has no recorded questions." : ""));
const current = computed(() => props.run.questions.flatMap(q => latestAttempts(q.candidate_attempts)));
const missingAnswers = computed(() => current.value.some(a => a.status === "failed"));
const missingScores = computed(() => current.value.some(a => a.status === "completed" && latestJudge(a)?.status === "failed"));
const canRerun = computed(() => missingAnswers.value || current.value.some(a =>
  a.status === "unknown" || latestJudge(a)?.verdict?.verdict === "fail"));
const bulkLabels = computed(() => ({
  "rerun-failed": missingAnswers.value ? "Retry missing answers" : "Rerun failed attempts",
  rejudge: missingScores.value ? "Retry failed judgments" : "Score saved answers again",
}));
const reviewChat = ref("");
const reviewFormId = useId(), chooseValidation = ref(false), holdoutId = ref("");
const validationStart = ref<HTMLInputElement | null>(null);
const judgeSource = ref<string>();
const holdouts = ref<QuestionSet[]>([]);
function eligible(set: QuestionSet) {
  const turn = set.questions[0]?.turns[0];
  return turn?.review_split === "holdout" && !props.run.question_set_ids.includes(set.id) &&
    Boolean(turn.reviewed_turn_count) === Boolean(judgeSource.value || props.run.questions[0]?.turns[0]?.reviewed_turn_count);
}
async function chooseReview(setId?: string) {
  if (props.busy || loading.value) return;
  judgeSource.value = setId;
  holdoutId.value = "";
  loading.value = true;
  error.value = "";
  try {
    const page = await props.repository.sets(null, lifetime.signal);
    if (lifetime.signal.aborted) return;
    holdouts.value = page.rows.filter(eligible);
    if (holdouts.value.length) chooseValidation.value = true;
    else startReview();
  } catch {
    error.value = "Couldn’t load independent tests. Try again.";
  } finally { loading.value = false; }
}
defineExpose({ chooseReview });
function startReview() {
  const start = props.repository.startImprovement, run = props.run;
  if (!start || props.busy) return;
  chooseValidation.value = false;
  void change(async () => {
    const chat = await start(run, lifetime.signal, holdoutId.value || undefined, judgeSource.value);
    if (run.id === props.run.id) reviewChat.value = chat;
  }, "Couldn’t confirm the review started. Check Chat before trying again.");
}
watch(() => props.run.id, id => {
  chooseValidation.value = false;
  reviewChat.value = props.repository.reviewConversation?.(id) ?? "";
}, { immediate: true });
const menuItems = computed(() => [
  ...(props.repository.reviews && canReviewAnswers(props.run) ? [
    { value: "blind", label: "Review answers blind", icon: "page.evaluations", reason: busyReason.value },
  ] as const : []),
  ...(props.admin && props.run.status === "completed" && !props.run.is_skill_preview ? [
    ...(props.repository.startImprovement && !props.run.is_holdout ? [
      { value: "start-improvement", label: reviewChat.value ? "Start another improvement review" : "Start improvement review", icon: "action.run", reason: busyReason.value },
    ] as const : []),
    { value: "improve", label: props.run.is_holdout ? "Review in chat" : props.run.questions[0]?.turns[0]?.reviewed_turn_count ? "Improve judge in chat" : "Improve agent in chat", icon: "action.chat", reason: busyReason.value },
  ] as const : []),
  { value: "repeat", label: "Set up a repeat run", icon: "action.run", reason: repeatReason.value },
  ...(bulkAvailable.value ? [
    ...(canRerun.value ? [{ value: "rerun-failed", label: bulkLabels.value["rerun-failed"], icon: "action.rerun", reason: busyReason.value }] as const : []),
    ...(!props.run.questions[0]?.turns[0]?.reviewed_turn_count ? [
      { value: "rejudge", label: bulkLabels.value.rejudge, icon: "action.rejudge", reason: busyReason.value },
    ] as const : []),
  ] as const : []),
] as const);
const eligibleCount = computed(() => {
  const count = preflight.value?.count ?? 0;
  const item = bulk.value === "rejudge" ? "saved answer" : "attempt";
  return `${count.toLocaleString()} ${item}${count === 1 ? "" : "s"}`;
});
const details = ref<HTMLElement | null>(null), menuButton = ref<HTMLButtonElement | null>(null);
const reasonId = useId();
const focusDetails = () => details.value?.focus();
const adminConfiguration = computed(() => props.admin && !!props.run.agent_configuration && !props.run.source_evaluation);
const canAdopt = computed(() => props.position !== null && props.configurationReady && adminConfiguration.value && props.run.status === "completed");
const configurationReason = computed(() => busyReason.value || (!props.configurationReady ? "Requires a fully scored comparison." : ""));
const adminReason = computed(() => configurationReason.value || (props.run.status === "completed" ? "" : "Requires a completed run."));
const configurationItems = computed(() => [
  { value: "repeat", label: "Run this configuration again", icon: "action.run", reason: repeatReason.value },
  ...(props.run.source_evaluation ? [
    { value: "source", label: "Open configuration in Experiments", icon: "page.experiments", reason: configurationReason.value },
  ] as const : []),
  ...(adminConfiguration.value ? [
    { value: "validate", label: "Validate configuration", icon: "action.rejudge", reason: adminReason.value },
    { value: "adopt", label: "Create agent from configuration", icon: "action.add", reason: adminReason.value },
  ] as const : []),
] as const);
const configurationReasonId = useId();
const bulkInput = computed<BulkInput>(() => bulk.value === "rejudge"
  ? { ...(missingScores.value ? { errors_only: true } : failedOnly.value ? { only_verdict: "fail" as const } : {}),
    ...(judge.value ? { judge: { model_id: judge.value, reasoning: makeReasoning(judgeReasoning.value) } } : {}) }
  : { include_unknown: includeUnknown.value, ...(missingAnswers.value ? { errors_only: true } : {}) });
const bulkFingerprint = computed(() => bulk.value ? JSON.stringify([bulk.value, bulkInput.value]) : null);
const accepted = ref<string | null>(null);
onBeforeUnmount(() => { lifetime.abort(); emit("working", false); });
watch([bulkFingerprint, check, bulk], ([fingerprint, currentCheck, currentKind], [previousFingerprint, previousCheck, previousKind], cleanup) => {
  preflight.value = null;
  accepted.value = null;
  error.value = "";
  loading.value = Boolean(fingerprint);
  const body = bulkInput.value, kind = currentKind;
  if (!fingerprint || !kind) return;
  const controller = new AbortController();
  const signal = AbortSignal.any([lifetime.signal, controller.signal]);
  let timer: ReturnType<typeof setTimeout> | undefined;
  cleanup(() => { clearTimeout(timer); controller.abort(); });
  const execute = () => {
    if (signal.aborted) return;
    void props.repository.bulkPreflight(props.run, kind, body, signal).then(value => {
      if (!signal.aborted && bulkFingerprint.value === fingerprint) { preflight.value = value; accepted.value = fingerprint; }
    }).catch(() => {
      if (!signal.aborted) error.value = "Couldn’t verify budget and retry eligibility.";
    }).finally(() => { if (!signal.aborted) loading.value = false; });
  };
  const immediate = !previousFingerprint || currentCheck !== previousCheck || currentKind !== previousKind;
  if (immediate) execute();
  else timer = setTimeout(execute, 200);
});
watch(() => props.position, () => { configMode.value = null; acceptQuality.value = false; configurationError.value = ""; });
function requestCancel(event: MouseEvent) { cancelSource.value = event.currentTarget as HTMLElement; confirmCancel.value = true; }
function selectConfigurationAction({ detail }: CustomEvent<MenuSelectDetail>) {
  const { position } = props;
  const action = configurationItems.value.find(item => item.value === detail.value);
  if (position === null || !action || action.reason) return;
  if (action.value === "repeat") emit("repeat", position, configurationMenu.value);
  else if (action.value === "source") emit("open-source", position);
  else {
    name.value = "";
    acceptQuality.value = false;
    configurationError.value = "";
    configMode.value = action.value;
    if (action.value === "validate") void nextTick(() => validationHeading.value?.focus());
  }
}
function closeValidation() {
  configMode.value = null;
  configurationError.value = "";
  configurationMenu.value?.focus();
}
function keyFor(fingerprint: string) {
  const key = keys.get(fingerprint) ?? crypto.randomUUID();
  keys.set(fingerprint, key);
  return key;
}
async function change(operation: () => Promise<void>, message: string, feedback = error) {
  if (props.busy) return;
  emit("working", true); feedback.value = "";
  try { await operation(); }
  catch { if (!lifetime.signal.aborted) feedback.value = message; }
  finally { if (!lifetime.signal.aborted) emit("working", false); }
}
function cancel() {
  confirmCancel.value = false;
  void change(async () => {
    const result = await props.repository.cancel(props.run.id, lifetime.signal);
    if (!lifetime.signal.aborted) emit("changed", result);
  }, "Couldn’t confirm that the run was cancelled. Check its status and try again.");
}
function openBulk(kind: BulkKind) {
  failedOnly.value = false; includeUnknown.value = false; judge.value = ""; judgeReasoning.value = "default";
  bulk.value = kind;
  void nextTick(focusDetails);
  if (kind === "rejudge") void props.repository.setup(lifetime.signal).then(options => {
    if (!lifetime.signal.aborted) judgeModels.value = options.models.filter(model => model.judge);
  }).catch(() => {});
}
function selectAction(event: CustomEvent<MenuSelectDetail>) {
  if (props.busy) return;
  const { value } = event.detail;
  if (value === "blind") emit("blind");
  else if (value === "start-improvement" && props.repository.startImprovement) {
    chooseReview();
  }
  else if (value === "improve") window.location.assign(props.link(`/chat/conversations?layout=focused&${props.run.is_holdout ? "reviewRun" : "evalRun"}=${props.run.id}`));
  else if (value === "repeat" && !repeatReason.value) emit("repeat", undefined, menuButton.value);
  else if (bulkAvailable.value && (value === "rerun-failed" || value === "rejudge")) openBulk(value);
}
function closeBulk() {
  bulk.value = null;
  void nextTick(() => menuButton.value?.focus());
}
function queueBulk() {
  const kind = bulk.value, fingerprint = bulkFingerprint.value;
  if (!kind || !fingerprint || fingerprint !== accepted.value || !preflight.value?.count || preflight.value.budget_status !== "available") return;
  void change(async () => {
    const result = await props.repository.bulk(props.run, kind, bulkInput.value, keyFor(fingerprint), lifetime.signal);
    if (!lifetime.signal.aborted) { keys.delete(fingerprint); bulk.value = null; emit("changed", result); }
  }, "Couldn’t confirm that the work was queued. Retry with the same setup to check the outcome.");
}
function saveConfiguration() {
  const position = props.position, mode = configMode.value;
  if (!canAdopt.value || position === null || !mode) return;
  if (mode === "adopt") {
    if (!name.value.trim() || props.qualityWarning && !acceptQuality.value) return;
    void change(async () => {
      const id = await props.repository.adopt(props.run, position, name.value, lifetime.signal);
      if (!lifetime.signal.aborted) { configMode.value = null; emit("adopted", id); }
    }, "The backend could not confirm adoption of this configuration.", configurationError);
  } else if (validCap(maxCost.value) && selectedSets.value.length) {
    const body = { question_set_ids: [...selectedSets.value], max_cost_usd: maxCost.value };
    const fingerprint = JSON.stringify([position, body]);
    void change(async () => {
      const result = await props.repository.validate(props.run, position, body, keyFor(fingerprint), lifetime.signal);
      if (!lifetime.signal.aborted) { keys.delete(fingerprint); closeValidation(); emit("changed", result); }
    }, "The backend could not queue validation for this configuration.", configurationError);
  }
}
</script>
<template>
  <Teleport :to="actionsTarget ?? 'body'" :disabled="!actionsTarget">
    <div class="run-actions">
      <slot name="record-actions" />
      <AcornButton v-if="reviewChat" variant="secondary" size="sm">
        <a :href="link(`/chat/conversations?layout=focused&evalRun=${run.id}&conversation=${encodeURIComponent(reviewChat)}`)">Open review in chat</a>
      </AcornButton>
      <AcornButton v-if="run.status === 'queued' || run.status === 'running'" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="requestCancel">Cancel run</button></AcornButton>
      <AcornMenu label="Run actions" placement="bottom-end" @menu-select="selectAction">
        <AcornButton variant="secondary" size="sm">
          <button ref="menuButton" type="button" data-acorn-menu-trigger>Run actions<AppIcon name="action.dropdown" data-acorn-button-icon="end" /></button>
        </AcornButton>
        <div data-acorn-menu-content hidden>
          <AcornMenuItem v-for="item in menuItems" :key="item.value" :value="item.value" :aria-label="item.label"
            :disabled="!!item.reason" :aria-describedby="item.reason ? reasonId + '-' + item.value : undefined">
            <AppIcon :name="item.icon" />
            <span data-acorn-row-copy>
              <span data-acorn-row-label>{{ item.label }}</span>
              <span v-if="item.reason" :id="reasonId + '-' + item.value" data-acorn-row-reason>{{ item.reason }}</span>
            </span>
          </AcornMenuItem>
        </div>
      </AcornMenu>
    </div>
  </Teleport>
  <EvaluationConfirmation :open="confirmCancel" :source="cancelSource" title="Cancel this evaluation run?"
    message="Pending questions will stop. Results already recorded will be kept." confirm="Cancel run" cancel="Keep running"
    @accept="cancel" @dismiss="confirmCancel = false" />
  <section v-if="bulk || error" ref="details" aria-label="Run action details" tabindex="-1">
  <AcornStack>
    <AcornStack v-if="bulk">
      <AcornHeading size="sm"><h3>{{ bulkLabels[bulk] }}</h3></AcornHeading>
      <template v-if="bulk === 'rejudge'">
        <AcornCheckbox v-if="!missingScores"><label><input v-model="failedOnly" type="checkbox" :disabled="busy">Only answers judged as failed</label></AcornCheckbox>
        <ModelReasoningPicker v-if="judgeModels.length" v-model="judge" v-model:reasoning="judgeReasoning" label="Judge model and reasoning"
          :disabled="busy" :choices="judgeChoices" :reasoning-choices="judgeEfforts" default-reasoning="default" />
      </template>
      <AcornCheckbox v-else><label><input v-model="includeUnknown" type="checkbox" :disabled="busy">Include attempts with unknown outcomes</label></AcornCheckbox>
      <AcornText v-if="loading" size="sm" role="status"><p>Checking retry eligibility…</p></AcornText>
      <AcornText v-if="preflight" size="sm"><p>{{ eligibleCount }} eligible<br>Judge <AcornModelChip :model="preflight.judge.model_id" :label="formatModelName(preflight.judge.model_id)" presentation="inline" /><span v-if="preflight.projected_cost_usd"><br>Projected cost {{ formatUsd(Number(preflight.projected_cost_usd)) }}</span></p></AcornText>
      <AcornText v-if="preflight?.budget_status === 'unavailable'" size="sm" role="alert"><p>{{ preflight.budget_unavailable_reason || "Budget is unavailable." }}</p></AcornText>
      <div class="run-actions">
        <AcornButton v-if="error && !preflight" variant="secondary" size="sm"><button type="button" :disabled="busy" @click="check++">Retry preflight</button></AcornButton>
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="closeBulk">Close retry setup</button></AcornButton>
        <AcornButton v-if="preflight?.count && preflight.budget_status === 'available'" variant="primary" size="sm"><button type="button" :disabled="busy" @click="queueBulk">{{ bulk === 'rejudge' ? `Score ${eligibleCount} again` : `Rerun ${eligibleCount}` }}</button></AcornButton>
      </div>
    </AcornStack>
    <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
  </AcornStack>
  </section>
  <Teleport v-if="configurationMenuTarget && position !== null" :to="configurationMenuTarget">
    <AcornMenu label="Configuration actions" placement="bottom-end" @menu-select="selectConfigurationAction">
      <AcornButton variant="ghost" size="icon-sm">
        <button ref="configurationMenu" type="button" data-acorn-menu-trigger aria-label="Configuration actions">
          <AppIcon name="action.more" data-acorn-button-icon="start" />
        </button>
      </AcornButton>
      <div data-acorn-menu-content hidden>
        <AcornMenuItem v-for="item in configurationItems" :key="item.value" :value="item.value" :aria-label="item.label"
          :disabled="!!item.reason" :aria-describedby="item.reason ? configurationReasonId + '-' + item.value : undefined">
          <AppIcon :name="item.icon" />
          <span data-acorn-row-copy>
            <span data-acorn-row-label>{{ item.label }}</span>
            <span v-if="item.reason" :id="configurationReasonId + '-' + item.value" data-acorn-row-reason>{{ item.reason }}</span>
          </span>
        </AcornMenuItem>
      </div>
    </AcornMenu>
  </Teleport>
  <CreateDialog :open="chooseValidation" title="Start improvement review" :form-id="reviewFormId"
    :initial-focus="validationStart" submit-label="Start review" :busy="busy" :return-focus="menuButton" @close="chooseValidation = false">
    <AcornForm v-if="chooseValidation" layout="vertical"><form :id="reviewFormId" @submit.prevent="startReview">
      <AcornRadioGroup>
        <fieldset data-acorn-fieldset>
          <legend>Check changes on new questions</legend>
          <div data-acorn-radio-options>
            <AcornRadio><label><input ref="validationStart" v-model="holdoutId" type="radio" name="validation" value="">Skip independent testing</label></AcornRadio>
            <AcornRadio v-for="set in holdouts" :key="set.id">
              <label><input v-model="holdoutId" type="radio" name="validation" :value="set.id">{{ setTitle(set) }}</label>
            </AcornRadio>
          </div>
        </fieldset>
      </AcornRadioGroup>
    </form></AcornForm>
  </CreateDialog>
  <CreateDialog :open="configMode === 'adopt'" title="Create agent from configuration" :form-id="adoptFormId"
    submit-label="Create agent" :busy="busy" :submit-disabled="!name.trim() || Boolean(qualityWarning && !acceptQuality)"
    :initial-focus="adoptName" :return-focus="configurationMenu" @close="configMode = null">
    <AcornForm v-if="configMode === 'adopt'" layout="vertical"><form :id="adoptFormId" @submit.prevent="saveConfiguration">
      <AcornStack gap="--acorn-space-md">
        <AcornText size="sm"><p>{{ configurationLabel }}</p></AcornText>
        <AcornInput><AcornFormField label="New agent name"><input ref="adoptName" v-model="name" required :disabled="busy"></AcornFormField></AcornInput>
        <AcornStack v-if="qualityWarning">
          <AcornText size="sm" role="status"><p>{{ qualityWarning }}</p></AcornText>
          <AcornCheckbox><label><input v-model="acceptQuality" type="checkbox" :disabled="busy">I reviewed the failed answers and accept this result.</label></AcornCheckbox>
        </AcornStack>
        <AcornText v-if="configurationError" size="sm" role="alert"><p>{{ configurationError }}</p></AcornText>
      </AcornStack>
    </form></AcornForm>
  </CreateDialog>
  <Teleport v-if="configurationFormTarget && configMode === 'validate'" :to="configurationFormTarget">
    <AcornForm>
      <form aria-label="Validate configuration" @submit.prevent="saveConfiguration">
        <AcornStack>
          <AcornHeading size="sm"><h3 ref="validationHeading" tabindex="-1">Validation question sets</h3></AcornHeading>
          <AcornCheckbox v-for="set in sets" :key="set.id"><label><input v-model="selectedSets" type="checkbox" :value="set.id" :disabled="busy">{{ setTitle(set) }}</label></AcornCheckbox>
          <AcornInput><AcornFormField label="Validation cost cap (USD)"><input v-model="maxCost" inputmode="decimal" required :disabled="busy"></AcornFormField></AcornInput>
          <AcornText v-if="configurationError" size="sm" role="alert"><p>{{ configurationError }}</p></AcornText>
          <div class="run-actions">
            <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="closeValidation">Close configuration action</button></AcornButton>
            <AcornButton variant="primary" size="sm"><button type="submit" :disabled="busy">Start validation</button></AcornButton>
          </div>
        </AcornStack>
      </form>
    </AcornForm>
  </Teleport>
</template>
<style scoped>
.run-actions { display: flex; flex-wrap: wrap; gap: var(--acorn-space-sm); }
</style>
