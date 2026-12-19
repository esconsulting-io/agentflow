<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import {
  AcornBadge, AcornBox, AcornBreadcrumb, AcornButton, AcornCard, AcornComposer, AcornDisclosure, AcornEmptyState, AcornForm, AcornFormField, AcornInlineAlert, AcornMainContent,
  AcornPanel, AcornStack, AcornTextArea, AcornTooltip,
} from '@esconsulting-io/acorn-ui-vue';
import type { AcornComposerRef } from "@esconsulting-io/acorn-ui-vue";
import type { ComposerAvailability, ComposerChangeDetail, ComposerDraftInput, ComposerSendDetail } from "@esconsulting-io/acorn-ui-elements";
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import NativeChatItem from '../chat/NativeChatItem.vue';
import ExperimentRunComparisonGrid from './ExperimentRunComparisonGrid.vue';
import ExperimentRunResponse from './ExperimentRunResponse.vue';
import ExperimentRunDrawer from './ExperimentRunDrawer.vue';
import ExperimentRunScope from './ExperimentRunScope.vue';
import ExperimentArtifactDrawer from './ExperimentArtifactDrawer.vue';
import { toolsActiveElement } from '../../lib/tools-focus';
import { useTruncatedTitle } from './useTruncatedTitle';
import ExperimentResponseActions from './ExperimentResponseActions.vue';
import ExperimentEvaluationControls from './ExperimentEvaluationControls.vue';
import ExperimentRunSettingsDialog from './ExperimentRunSettingsDialog.vue';
import ExperimentRunItems from './ExperimentRunItems.vue';
import ExperimentAgentField from './ExperimentAgentField.vue';
import { runModelDescription } from '../../lib/experiment-settings';
import ExperimentSettingsDrawer from './ExperimentSettingsDrawer.vue';
import './lab.css';
import type { Experiment, Lane, Turn } from '../../lib/agent-lab';
import type { ChatArtifactRef } from '../../lib/live-chat';
import type { ExperimentResponseTarget } from '../../lib/experiment-responses';

import { WriteUnconfirmedError } from "../../lib/agents/write-outcome";
import { createVisibilityAwarePoller } from "../../lib/query-cache";
import { canEditExperiment, evaluatedCandidate, experimentEvaluationPath, experimentImprovementQuestion, experimentRecommendationFeedback, maxExperimentCandidates, maxExperimentPrompt, maxExperimentRecommendationFeedback } from "../../lib/experiments";
import type { ExperimentFollowUp, ExperimentEvaluation, ExperimentCandidate, ExperimentSession, ExperimentSlotChange, ExperimentsRepository } from "../../lib/experiments";
import type { AgentRuntimeOverrides } from "../../lib/responses/agents.ts";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import type { SkillsRepository } from '../../lib/skills-repository';

const props = withDefaults(defineProps<{
  experiment: Experiment | null;
  experimentsPath: string;
  session?: ExperimentSession | null;
  repository?: ExperimentsRepository;
  skillsRepository?: SkillsRepository;
  search?: string;
  suspended?: boolean;
  followUp?: ExperimentFollowUp;
  followUpRequested?: boolean;
  loadState?: "loading" | "idle" | "ready" | "error";
}>(), { loadState: "ready" });
const emit = defineEmits<{
  close: []; retry: [preserve?: boolean]; updated: [session: ExperimentSession]; promoted: []; navigate: [path: string];
  followUpRequested: [draft: ExperimentFollowUp]; followUpFinished: []; startFromAnswer: [seed: AgentLabSeedRequest, launcher: HTMLElement];
}>();
const heading = ref<HTMLHeadingElement | null>(null);
const compareButton = ref<HTMLButtonElement | null>(null);
const comparing = ref(false);
const openedRun = shallowRef<{ key: string; slotId?: string; conversationId?: string; title: string; opener: HTMLElement } | null>(null);
const openedArtifact = shallowRef<{ ref: ChatArtifactRef; run: string; target: ExperimentResponseTarget; opener: HTMLElement | null } | null>(null);
const workspace = ref<HTMLElement | null>(null);
const shortWorkspace = ref(false);
const scrollWholePanel = ref(false);
const titleBar = ref<HTMLElement | null>(null);
const actionsBar = ref<HTMLElement | null>(null);
const composer = ref<HTMLElement | null>(null);
const composerControl = ref<AcornComposerRef | null>(null);
const { titleText, titleTruncated } = useTruncatedTitle(() => props.experiment?.title);
const unavailable = computed(() => !props.experiment && props.loadState === "ready");
const prompt = ref("");
const pendingTurn = ref<Turn | null>(null);
const responseBusy = ref(false);
const busy = ref(false), unconfirmed = ref(false), error = ref("");
const catalog = ref<ExperimentCandidate[] | null>(null);
const showSuggestions = ref(false), goal = ref(""), context = ref("");
let followUpApplied = false;
const suggestionFeedback = computed(() => experimentRecommendationFeedback(goal.value, context.value));
const suggestionPending = computed(() => ["queued", "processing"].includes(props.session?.auto?.attempt?.status ?? ""));
const canRequestSuggestions = computed(() => Boolean(props.session?.sourceSeed && !props.session.evaluation && props.repository?.updateRecommendations));
const hasSavedSuggestions = computed(() => Boolean(!props.session?.evaluation &&
  (props.session?.auto?.attempt || props.session?.auto?.proposals.length)));
const picker = shallowRef<{ action: "add" | "replace"; id: string } | null>(null);
const picked = ref("");
const dialogReturn = ref<HTMLElement | null>(null);
const evaluationCandidate = computed(() => evaluatedCandidate(props.search ?? "", props.session?.evaluationRuns ?? []));
const configure = ref<ExperimentCandidate | null>(null);
const lifetime = new AbortController();
const statusPoller = createVisibilityAwarePoller({
  baseMs: 2000,
  maxMs: 2000,
  onPoll: () => {
    if (!lifetime.signal.aborted) emit("retry", true);
  },
});
const readOnly = computed(() => Boolean(props.session && (!canEditExperiment(props.session) || props.session.evaluation)));
const editable = computed(() => Boolean(props.session && props.repository && !readOnly.value && !props.repository.executionUnavailable));
const working = computed(() => busy.value || responseBusy.value);
const writeAvailable = computed(() => editable.value && !working.value && !unconfirmed.value);
const composerAvailability = computed<ComposerAvailability>(() => {
  if (!editable.value) return { status: "blocked", reason: props.repository?.executionUnavailable || "This experiment is read-only." };
  if (working.value) return { status: "pending", message: "" };
  if (unconfirmed.value) return { status: "blocked", reason: "Check saved state before sending again.", showMessage: false };
  if ([...prompt.value.trim()].length > maxExperimentPrompt) {
    return { status: "blocked", reason: `Use ${maxExperimentPrompt.toLocaleString()} characters or fewer.` };
  }
  return { status: "available" };
});
const slots = computed(() => props.session?.slots ?? props.experiment?.candidates.map(name => ({ id: name, name, available: true })) ?? []);
const canManageRuns = computed(() => Boolean(props.session && props.repository &&
  (editable.value || props.repository.getCandidateDetails)));
const knownCatalog = computed(() => catalog.value?.filter(candidate => candidate.available) ?? []);
const canChangeRuns = computed(() => editable.value && !!props.session?.canChangeSlots);
const managedRuns = computed(() => (props.session?.slots ?? []).map((slot, index) => {
  const label = index === 0 ? (props.session?.sourceSeed ? "Baseline" : "Pinned") : `Run ${index + 1}`;
  return {
    id: slot.id,
    label: `${label} · ${slot.name}`,
    description: runModelDescription(slot),
    settingsLabel: !editable.value ? `Inspect ${slot.name}`
      : index === 0 ? (props.session?.sourceSeed ? undefined : `Configure ${slot.name}`) : `Configure Run ${index + 1}`,
  };
}));
const comparisons = computed(() => [...managedRuns.value.slice(1),
  ...(picker.value?.action === "add" ? [{ id: picker.value.id, label: "New comparison run" }] : []),
]);
const turns = computed(() => {
  const saved = props.experiment?.turns ?? [];
  const visible = pendingTurn.value && !saved.some(turn => turn.id === pendingTurn.value?.id) ? [...saved, pendingTurn.value] : saved;
  return visible.map((turn, index) => {
    const lanes = slots.value.map((slot, candidateIndex) => {
      const response = turn.lanes.find(lane => props.session ? lane.slotId === slot.id : lane.name === slot.name);
      return { candidate: response?.name ?? slot.name, id: slot.id, run: candidateIndex + 1, response };
    });
    if (props.session) {
      for (const response of turn.lanes.filter(lane => !slots.value.some(slot => slot.id === lane.slotId))) {
        lanes.push({ candidate: response.name, id: response.messageId ?? response.slotId ?? response.name, run: 0, response });
      }
    }
    const id = turn.id ?? index;
    const scopes = new Set(lanes.flatMap(lane => lane.response?.scope ? [lane.response.scope] : []));
    return { message: { id: `experiment-prompt-${id}`, label: "Shared prompt", author: "You", plainText: turn.prompt, blocks: [], attachments: [] },
      number: index + 1, id, lanes, compareScopes: scopes.size > 1 };
  });
});
const title = computed(() => props.experiment?.title ?? (props.loadState === "loading" || props.loadState === "idle"
  ? "Loading experiment…" : props.loadState === "error" ? "Couldn’t load experiment" : "Experiment unavailable"));
const runTranscript = computed(() => {
  const selected = openedRun.value;
  if (!selected) return [];
  return turns.value.flatMap(turn => {
    const response = turn.lanes.find(lane => selected.conversationId
      ? lane.response?.conversationId === selected.conversationId && lane.response?.slotId === selected.slotId
      : lane.id === selected.key)?.response;
    return response ? [{ id: turn.id, message: turn.message, response }] : [];
  });
});

function openRun(event: MouseEvent, lane: { id: string; candidate: string; run: number; response?: Lane }) {
  openedRun.value = {
    key: lane.id, slotId: lane.response?.slotId, conversationId: lane.response?.conversationId,
    title: props.session && lane.run > 1 ? `${lane.candidate} · Run ${lane.run}` : lane.candidate,
    opener: event.currentTarget as HTMLElement,
  };
}

function openRunArtifact(turnId: string | number, response: Lane | undefined, artifact: ChatArtifactRef) {
  if (typeof turnId !== "string" || !response?.slotId || !response.conversationId || !response.messageId || !props.repository?.getRunArtifact) return;
  if (!response.chat?.some(entry => entry.artifacts?.includes(artifact))) return;
  openedArtifact.value = {
    ref: artifact, run: response.name, opener: toolsActiveElement(),
    target: { turnId, slotId: response.slotId, conversationId: response.conversationId, messageId: response.messageId },
  };
}

async function closeRunArtifact() {
  const opener = openedArtifact.value?.opener;
  openedArtifact.value = null;
  await nextTick();
  requestAnimationFrame(() => {
    if (!openedArtifact.value && opener?.isConnected && !opener.closest("[inert]")) opener.focus({ preventScroll: true });
  });
}

async function change(work: (repository: ExperimentsRepository, id: string, signal: AbortSignal) => Promise<ExperimentSession>) {
  if (!writeAvailable.value || !props.repository || !props.session) return false;
  busy.value = true;
  error.value = "";
  try {
    const result = await work(props.repository, props.session.id, lifetime.signal);
    if (lifetime.signal.aborted) return false;
    emit("updated", result);
    return true;
  } catch (failure) {
    if (lifetime.signal.aborted) return false;
    unconfirmed.value = failure instanceof WriteUnconfirmedError;
    error.value = failure instanceof Error && failure.message ? failure.message : "Couldn’t save the change.";
    if (failure instanceof WriteUnconfirmedError && failure.observed && typeof failure.observed === "object" &&
      "id" in failure.observed && failure.observed.id === props.session.id) emit("updated", failure.observed as ExperimentSession);
    return false;
  } finally {
    if (!lifetime.signal.aborted) busy.value = false;
  }
}
async function checkSavedState() {
  if (!props.repository || !props.session || busy.value) return;
  busy.value = true;
  try {
    const result = await props.repository.getExperiment(props.session.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    emit("updated", result);
    error.value = "Saved state checked. Review the comparison before sending another prompt.";
    if (result.turns.some(turn => turn.prompt === prompt.value.trim())) composerControl.value?.element?.replaceDraft({ parts: [] });
    unconfirmed.value = false;
  } catch {
    if (!lifetime.signal.aborted) error.value = "Couldn’t check saved state. Try checking again.";
  } finally {
    if (!lifetime.signal.aborted) busy.value = false;
  }
}
async function openPicker(action: "add" | "replace", id: string = crypto.randomUUID()) {
  if (!writeAvailable.value || !props.repository || !canChangeRuns.value) return;
  const request = { action, id };
  picker.value = request;
  catalog.value = null;
  picked.value = "";
  error.value = "";
  try {
    const candidates = await props.repository.listCandidates(lifetime.signal);
    if (picker.value !== request) return;
    catalog.value = candidates;
    const slot = props.session?.slots.find(item => item.id === id);
    const current = slot && knownCatalog.value.find(item => item.agentId === slot.agentId && item.parentId === slot.parentId);
    picked.value = current?.id ?? knownCatalog.value[0]?.id ?? "";
  } catch {
    if (!lifetime.signal.aborted && picker.value === request) {
      picker.value = null;
      error.value = "Couldn’t load candidates. Open the run picker to retry.";
    }
  }
}
function closeRunEditor() {
  if (busy.value) return;
  picker.value = null;
  configure.value = null;
}
async function updateSlot(operation: ExperimentSlotChange) {
  const hadEditor = Boolean(picker.value || configure.value);
  const changed = await change((repository, id, signal) => repository.updateSlot(id, operation, signal));
  if (changed || unconfirmed.value) closeRunEditor();
  if (!hadEditor && changed && !comparing.value) {
    await nextTick();
    (compareButton.value ?? heading.value)?.focus({ preventScroll: true });
  }
}
function applyCandidate() {
  if (!picker.value || !picked.value) return;
  const { action, id } = picker.value;
  void updateSlot(action === "add"
    ? { action, candidateId: picked.value }
    : { action, slotId: id, candidateId: picked.value });
}
function openConfiguration(slotId: string, opener?: HTMLElement) {
  const slot = props.session?.slots.find(item => item.id === slotId);
  if (!slot || busy.value) return;
  dialogReturn.value = opener ?? heading.value;
  configure.value = slot;
  error.value = "";
}
function saveConfiguration(overrides: AgentRuntimeOverrides | null) {
  if (configure.value) void updateSlot({ action: "configure", slotId: configure.value.id, overrides });
}
function draftText(draft: ComposerDraftInput) {
  return draft.parts.map(part => part.type === "text" ? part.text : part.label).join("");
}
function updateDraft(event: CustomEvent<ComposerChangeDetail>) {
  prompt.value = draftText(event.detail.draft);
}
async function send(event: CustomEvent<ComposerSendDetail>) {
  const submission = event.detail;
  const value = draftText(submission.draft).trim();
  if (!value || [...value].length > maxExperimentPrompt) return;
  const sent = await change((repository, id, signal) => repository.sendPrompt(id, value, signal, turn => {
    if (!signal.aborted) pendingTurn.value = turn;
  }));
  pendingTurn.value = null;
  if (sent) composerControl.value?.element?.acknowledge(submission);
}
function retryLane(turnId: string, slotId: string) {
  void change((repository, id, signal) => repository.retryLane!(id, turnId, slotId, signal));
}
function evaluationQueued(run: ExperimentEvaluation) {
  if (!props.session) return;
  emit("updated", { ...props.session, evaluationRuns: [...(props.session.evaluationRuns ?? []).filter(item => item.run !== run.run), run] });
}
function openEvaluation(event: MouseEvent, path: string) {
  if (event.button || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  event.preventDefault();
  emit("navigate", path);
}
function openExperiments(event: MouseEvent) {
  if (event.button || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  event.preventDefault();
  emit("close");
}
function removeRun(slotId: string) {
  void updateSlot({ action: "remove", slotId });
}
function requestSuggestions() {
  const feedback = suggestionFeedback.value;
  if (!canRequestSuggestions.value || !writeAvailable.value || !goal.value.trim() ||
    feedback.length > maxExperimentRecommendationFeedback || suggestionPending.value) return;
  if (props.followUp?.mode === "assisted") {
    emit("followUpRequested", { mode: "assisted", goal: goal.value, context: context.value });
  }
  void change((repository, id, signal) => repository.updateRecommendations!(id,
    { action: "generate", feedback }, signal)).then(saved => {
      if (saved && !lifetime.signal.aborted) emit("followUpFinished");
    });
}
function reviewSuggestion(action: "approve" | "reject", proposalId: string) {
  if (!props.repository?.updateRecommendations) return;
  void change((repository, id, signal) => repository.updateRecommendations!(id, { action, proposalId }, signal));
}
function openSuggestions() {
  showSuggestions.value = true;
  if (!goal.value) goal.value = props.session?.auto?.feedback?.text ?? "";
}
watch([() => props.followUp, () => props.session], ([followUp, session]) => {
  if (followUpApplied || !followUp || !session?.sourceSeed || !editable.value) return;
  followUpApplied = true;
  if (followUp.mode === "manual") {
    const variant = session.slots[1];
    if (variant) openConfiguration(variant.id);
    emit("followUpFinished");
    return;
  }
  showSuggestions.value = true;
  goal.value = followUp.goal;
  context.value = followUp.context;
  if (!props.followUpRequested) requestSuggestions();
}, { immediate: true, flush: "post" });
function schedulePoll() {
  if (busy.value || !props.session) {
    statusPoller.stop();
    return;
  }
  const pending = props.session.turns.some(turn => turn.lanes.some(lane =>
    ["queued", "pending", "running", "streaming"].includes(lane.status ?? "")));
  const recommending = ["queued", "processing"].includes(props.session.auto?.attempt?.status ?? "");
  if (pending || recommending) statusPoller.start();
  else statusPoller.stop();
}
watch([() => props.session, busy], schedulePoll, { immediate: true });
defineExpose({ focusHeading: () => { if (!configure.value) heading.value?.focus({ preventScroll: true }); }, busy: working });
watch([workspace, composer, titleBar, actionsBar], ([host, prompt, identity, actions], _previous, onCleanup) => {
  if (!host) return;
  let frame = 0;
  const measure = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      const height = host.clientHeight;
      const promptHeight = prompt?.offsetHeight ?? 0;
      const chromeHeight = promptHeight + (identity?.offsetHeight ?? 0) + (actions?.offsetHeight ?? 0);
      scrollWholePanel.value = height < 360 || chromeHeight > height * 0.65;
      shortWorkspace.value = scrollWholePanel.value || host.clientWidth < 600 || height < 600;
    });
  };
  const observer = new ResizeObserver(measure);
  observer.observe(host);
  if (prompt) observer.observe(prompt);
  if (identity) observer.observe(identity);
  if (actions) observer.observe(actions);
  measure();
  onCleanup(() => { observer.disconnect(); cancelAnimationFrame(frame); });
}, { flush: "post" });
onBeforeUnmount(() => { lifetime.abort(); statusPoller.stop(); });
</script>

<template>
  <main v-show="!suspended" ref="workspace" class="experiment-detail-workspace acorn-chat-conversation" :class="{ 'experiment-short': shortWorkspace, 'experiment-scroll-panel': scrollWholePanel }" aria-labelledby="experiment-detail-title">
    <AcornPanel id="experiment-workspace-panel" label="Experiment workspace" :body-scroll="scrollWholePanel ? 'panel' : 'content'" dismiss-action="none">
        <div ref="titleBar" slot="header" class="experiment-workspace-identity">
          <AcornBreadcrumb variant="path">
            <nav aria-label="Breadcrumb"><ol role="list">
              <li><a :href="experimentsPath" @click="openExperiments"><AcornText size="md"><span>Experiments</span></AcornText></a></li>
              <li aria-current="page"><AcornHeading size="sm"><h1 id="experiment-detail-title" ref="heading" tabindex="-1">
                <AppIcon name="page.experiments" data-acorn-heading-icon /><span ref="titleText">{{ title }}</span>
              </h1></AcornHeading></li>
            </ol></nav>
          </AcornBreadcrumb>
        </div>
        <AcornButton v-if="repository && slots.length && (repository.getCandidateDetails || canManageRuns)" slot="actions" variant="ghost" size="sm">
          <button ref="compareButton" type="button" aria-haspopup="dialog" @click="comparing = true">
            <AppIcon name="area.configuration" data-acorn-button-icon="start" />Configuration
          </button>
        </AcornButton>
        <div v-if="session?.evaluation || ((hasSavedSuggestions || (canRequestSuggestions && editable)) && !showSuggestions)"
          ref="actionsBar" slot="header-content" class="experiment-mode">
          <div v-if="session?.evaluation" class="experiment-run-actions">
            <AcornButton variant="secondary" size="sm"><a :href="experimentEvaluationPath(session.evaluation)" @click="openEvaluation($event, experimentEvaluationPath(session.evaluation))">View source evaluation</a></AcornButton>
            <AcornButton v-for="(link, index) in session.evaluationRuns" :key="link.run" variant="secondary" size="sm"><a :href="experimentEvaluationPath(link)" @click="openEvaluation($event, experimentEvaluationPath(link))">View evaluation {{ index + 1 }}</a></AcornButton>
          </div>
          <AcornButton v-else variant="secondary" size="sm">
            <button type="button" @click="openSuggestions">{{ hasSavedSuggestions ? 'Review suggestions' : 'Help choosing settings' }}</button>
          </AcornButton>
        </div>

      <div v-if="experiment" class="experiment-content-layout acorn-chat-workflow">
      <AcornMainContent variant="full-width" class="experiment-comparison-body" :style="{ '--experiment-run-count': Math.max(1, slots.length) }">
        <AcornBox v-if="(session?.evaluation && !session.canPrepareEvaluation) || repository?.executionUnavailable || session?.moreTurns">
          <AcornText size="sm" tone="secondary"><p>{{ session?.evaluation && !session.canPrepareEvaluation ? 'Validation requires edit access and a tenant admin in the tenant workspace.' : (repository?.executionUnavailable || 'Earlier turns are unavailable in this view.') }}</p></AcornText>
        </AcornBox>
        <AcornBox v-if="error && !picker && !configure">
          <AcornInlineAlert tone="warning" announcement="assertive">
            <div data-acorn-inline-alert-message><p>{{ error }}</p></div>
            <div v-if="unconfirmed" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="checkSavedState">Check saved state</button></AcornButton></div>
          </AcornInlineAlert>
        </AcornBox>
        <div class="experiment-timeline" role="region" aria-label="Saved comparison turns" tabindex="0">
          <AcornBox v-if="titleTruncated"><AcornText size="sm"><p class="lab-message-content">{{ experiment.title }}</p></AcornText></AcornBox>
        <ExperimentEvaluationControls v-if="session?.evaluation && session.canPrepareEvaluation && repository?.validateEvaluation"
          :session="session" :repository="repository" @queued="evaluationQueued" @updated="emit('updated', $event)" />
        <AcornBox v-if="showSuggestions && (hasSavedSuggestions || canRequestSuggestions)">
          <AcornStack>
            <AcornHeading size="sm"><h2>Suggested configurations</h2></AcornHeading>
            <LoadingStatus v-if="suggestionPending || (busy && !session?.auto?.attempt)" message="Requesting suggestions…" />
            <AcornInlineAlert v-if="session?.auto?.attempt?.status === 'failed'" tone="warning" announcement="assertive">
              <div data-acorn-inline-alert-message><p>{{ session.auto.attempt.error || 'Couldn’t generate suggestions. Try again.' }}</p></div>
            </AcornInlineAlert>
            <AcornText v-if="session?.auto?.attempt?.status === 'completed' && !session.auto.proposals.length"><p>Lab found no settings changes to suggest for this answer.</p></AcornText>
            <AcornForm v-if="canRequestSuggestions && editable && !suggestionPending && !session?.auto?.proposals.length" layout="vertical">
              <form aria-label="Request configuration suggestions" @submit.prevent="requestSuggestions">
                <AcornStack>
                  <AcornTextArea><AcornFormField :label="experimentImprovementQuestion">
                    <textarea v-model="goal" rows="2" :maxlength="maxExperimentRecommendationFeedback - (context.length ? context.length + 2 : 0)" placeholder="For example, cite a source for each claim." required :disabled="!writeAvailable"></textarea>
                  </AcornFormField></AcornTextArea>
                  <AcornTextArea><AcornFormField label="Additional context (optional)">
                    <textarea v-model="context" rows="2" :maxlength="Math.min(2000, Math.max(0, maxExperimentRecommendationFeedback - goal.length - 2))"
                      placeholder="For example, use the latest policy." :disabled="!writeAvailable"></textarea>
                  </AcornFormField></AcornTextArea>
                  <AcornButton variant="secondary" size="sm"><button type="submit" :disabled="!writeAvailable || !goal.trim() || suggestionFeedback.length > maxExperimentRecommendationFeedback">Generate suggestions</button></AcornButton>
                </AcornStack>
              </form>
            </AcornForm>
            <AcornText v-if="session?.auto?.proposals.some(item => ['recommended', 'edited'].includes(item.status)) && slots.length >= maxExperimentCandidates" size="sm">
              <p>Remove a comparison run to make room for another configuration.</p>
            </AcornText>
            <AcornStack v-for="item in session?.auto?.proposals" :key="item.proposal.id">
              <AcornHeading size="sm"><h3>{{ item.proposal.title }}</h3></AcornHeading>
              <AcornText><p>{{ item.proposal.hypothesis }}</p></AcornText>
              <AcornText v-for="setting in item.proposal.changes" :key="setting.path" size="sm"><p>{{ setting.rationale }}</p></AcornText>
              <AcornText size="sm" tone="secondary"><p>{{ item.proposal.expected_tradeoffs }}</p></AcornText>
              <AcornText v-if="item.status === 'approved'" size="sm"><p>Added to comparison</p></AcornText>
              <AcornText v-else-if="item.status === 'rejected'" size="sm"><p>Dismissed</p></AcornText>
              <div v-if="editable && repository?.updateRecommendations && ['recommended', 'edited'].includes(item.status)" class="experiment-run-actions">
                <AcornButton variant="secondary" size="sm"><button type="button" :disabled="!writeAvailable || slots.length >= maxExperimentCandidates" @click="reviewSuggestion('approve', item.proposal.id)">Use this configuration</button></AcornButton>
                <AcornButton variant="ghost" size="sm"><button type="button" :disabled="!writeAvailable" @click="reviewSuggestion('reject', item.proposal.id)">Dismiss suggestion</button></AcornButton>
              </div>
            </AcornStack>
          </AcornStack>
        </AcornBox>
          <div v-if="!turns.length" class="lab-feedback"><AcornEmptyState :value="{
            heading: editable ? 'Send a prompt' : 'No saved turns',
            headingLevel: 2,
            description: editable ? 'Each selected agent answers in its own lane.' : undefined,
          }" /></div>
          <article v-for="turn in turns" :key="turn.id" class="experiment-turn" :aria-label="`Saved turn ${turn.number}`">
            <NativeChatItem class="experiment-turn-prompt acorn-chat-workflow--workspace" kind="user-message-item" :value="turn.message" />
            <ExperimentRunComparisonGrid>
              <section v-for="lane in turn.lanes" :key="lane.id" class="experiment-track" :aria-label="`Turn ${turn.number}, ${lane.run ? 'Run ' + lane.run : 'Historical run'}, ${lane.candidate}`">
                <AcornCard body-inset="flush" class="experiment-run-card">
                  <div class="experiment-run-card-body">
                    <div data-experiment-row="heading">
                      <header class="experiment-run-identity" data-experiment-row-content>
                        <AcornHeading size="sm"><h3>{{ session ? lane.candidate : lane.candidate.replace(/ · Run \d+$/, '') }}</h3></AcornHeading>
                        <AcornTooltip v-if="lane.response" class="experiment-run-open">
                          <AcornButton variant="ghost" size="icon-sm">
                            <button type="button" :aria-label="`Open run for ${lane.candidate}`" aria-haspopup="dialog" @click="openRun($event, lane)">
                              <AppIcon name="action.open-drawer" data-acorn-button-icon="start" />
                            </button>
                          </AcornButton>
                          <template #content><span>Open run</span></template>
                        </AcornTooltip>
                      </header>
                    </div>
                    <ExperimentRunResponse :response="lane.response" :can-open-artifacts="Boolean(repository?.getRunArtifact)"
                      @artifact="openRunArtifact(turn.id, lane.response, $event)">
                      <template #details>
                        <div v-if="(lane.response?.observed && session?.sourceSeed) || !lane.run || lane.id === evaluationCandidate" class="experiment-run-labels">
                          <AcornBadge v-if="lane.response?.observed && session?.sourceSeed" size="sm">Original answer</AcornBadge>
                          <AcornBadge v-else-if="!lane.run" size="sm">Historical run</AcornBadge>
                          <AcornBadge v-if="lane.id === evaluationCandidate" size="sm">Evaluated configuration</AcornBadge>
                        </div>
                        <AcornText v-if="lane.response?.recommendation" size="sm" tone="secondary"><p>{{ lane.response.recommendation }}</p></AcornText>
                      </template>
                    </ExperimentRunResponse>
                    <div data-experiment-row="scope">
                      <div data-experiment-row-content>
                        <ExperimentRunScope v-if="turn.compareScopes && lane.response?.scope" :scope="lane.response.scope" presentation="comparison" />
                      </div>
                    </div>
                    <div data-experiment-row="actions">
                      <div data-experiment-row-content>
                        <AcornButton v-if="editable && repository?.retryLane && typeof turn.id === 'string' &&
                          lane.response?.slotId && !lane.response.observed &&
                          ['idle', 'dispatch_pending', 'failed', 'failed_partial', 'cancelled', 'cancelled_partial'].includes(lane.response.status ?? '')"
                          variant="secondary" size="sm"><button type="button" :disabled="!writeAvailable" @click="retryLane(turn.id, lane.response.slotId)">{{ lane.response.error ? 'Retry run' : 'Run candidate' }}</button></AcornButton>
                        <ExperimentResponseActions v-if="session && repository && typeof turn.id === 'string' &&
                            lane.response?.slotId && lane.response.conversationId && lane.response.messageId &&
                            (lane.response.feedbackAvailable || lane.response.traceAvailable || lane.response.promotionAvailable || lane.response.feedback !== 'None')"
                          :session="session" :repository="repository" :response="lane.response" :editable="editable" :disabled="!writeAvailable"
                          :target="{ turnId: turn.id, slotId: lane.response.slotId, conversationId: lane.response.conversationId, messageId: lane.response.messageId }"
                          @busy="responseBusy = $event" @updated="emit('updated', $event)" @promoted="emit('promoted')" @navigate="emit('navigate', $event)" />
                        <AcornButton v-if="lane.response?.experimentSeed && repository?.getSeed && !repository.executionUnavailable" variant="ghost" size="sm">
                          <button type="button" :disabled="working" @click="emit('startFromAnswer', lane.response.experimentSeed, $event.currentTarget as HTMLElement)">Start experiment from this answer</button>
                        </AcornButton>
                        <AcornText v-if="!session || lane.response?.error" size="sm" tone="secondary"><p>{{ lane.response?.error ? 'Saved response failed' : !lane.response || lane.response.feedback === 'None' ? 'No feedback' : `${lane.response.feedback} feedback` }}</p></AcornText>
                      </div>
                    </div>
                  </div>
                </AcornCard>
              </section>
            </ExperimentRunComparisonGrid>
          </article>
        </div>
      </AcornMainContent>

        <AcornBox v-if="session && !readOnly" class="experiment-composer-region">
          <div ref="composer" role="group" aria-label="Shared experiment prompt">
            <AcornComposer ref="composerControl" placeholder="Ask each selected agent the same thing…"
              :read-only="!editable || unconfirmed" :availability="composerAvailability"
              @composer-change="updateDraft" @composer-send-request="send">
              <div data-acorn-composer-editor role="textbox" aria-multiline="true" aria-label="Shared prompt"></div>
              <div data-acorn-composer-controls class="experiment-composer-controls">
                <AcornBadge size="sm">{{ slots.length }} {{ slots.length === 1 ? 'run' : 'runs' }}</AcornBadge>
                <AcornButton size="icon-sm"><button type="button" data-acorn-composer-send aria-label="Send" aria-keyshortcuts="Enter" title="Send (Enter)">
                  <AppIcon name="action.send" data-acorn-button-icon="start" />
                </button></AcornButton>
              </div>
            </AcornComposer>
          </div>
        </AcornBox>
      </div>
      <AcornBox v-else-if="!unavailable">
        <AcornStack>
          <LoadingStatus v-if="loadState === 'loading' || loadState === 'idle'" message="Loading saved runs…" />
          <AcornButton v-else-if="loadState === 'error'" variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry</button></AcornButton>
        </AcornStack>
      </AcornBox>
    </AcornPanel>
  </main>
  <ExperimentSettingsDrawer v-if="comparing && experiment && repository" :experiment-id="experiment.id" :runs="slots"
    :repository="repository" :skills-repository="skillsRepository" :return-focus="compareButton" @close="!busy && (comparing = false, picker = null)">
    <template v-if="canManageRuns" #run-management>
      <AcornDisclosure label="Manage runs" size="sm" content-alignment="edge">
        <AcornStack gap="--acorn-space-sm">
          <AcornText v-if="error && !configure" role="alert"><p>{{ error }}</p></AcornText>
          <ExperimentRunItems :baseline="managedRuns.slice(0, 1)" :items="comparisons" :editable="canChangeRuns"
            :disabled="editable && !writeAvailable" :editing-id="picker?.id" :apply-disabled="!picked"
            :apply-label="picker?.action === 'replace' ? 'Replace run' : 'Add run'"
            :add-label="canChangeRuns && slots.length < maxExperimentCandidates ? 'Add comparison run' : undefined"
            @add="openPicker('add')" @edit="openPicker('replace', $event)" @apply="applyCandidate"
            @cancel="closeRunEditor" @remove="removeRun" @configure="openConfiguration">
            <template #editor>
              <LoadingStatus v-if="!catalog" message="Loading candidates…" />
              <ExperimentAgentField v-else v-model="picked" label="Agent" :choices="knownCatalog" :disabled="!writeAvailable" />
            </template>
          </ExperimentRunItems>
        </AcornStack>
      </AcornDisclosure>
    </template>
  </ExperimentSettingsDrawer>
  <ExperimentRunDrawer v-if="openedRun" :title="openedRun.title" :opener="openedRun.opener" :conversation-id="openedRun.conversationId" :turns="runTranscript"
    :can-open-artifacts="Boolean(repository?.getRunArtifact)" :artifact-open="Boolean(openedArtifact)"
    @close="openedArtifact = null; openedRun = null" @artifact="openRunArtifact" @close-artifact="closeRunArtifact">
    <template #artifact="{ compact }">
      <ExperimentArtifactDrawer v-if="openedArtifact && experiment && repository" sibling :compact="compact"
        :artifact="openedArtifact.ref" :run="openedArtifact.run" :opener="openedArtifact.opener" :experiment-id="experiment.id"
        :target="openedArtifact.target" :repository="repository" @close="closeRunArtifact" />
    </template>
  </ExperimentRunDrawer>
  <ExperimentArtifactDrawer v-else-if="openedArtifact && experiment && repository"
    :artifact="openedArtifact.ref" :run="openedArtifact.run" :opener="openedArtifact.opener" :experiment-id="experiment.id"
    :target="openedArtifact.target" :repository="repository" @close="closeRunArtifact" />
  <ExperimentRunSettingsDialog v-if="repository" :candidate="configure" :repository="repository" :experiment-id="session?.id"
    :return-focus="dialogReturn" :editable="editable" :busy="busy" :can-save="writeAvailable" :error="error"
    @close="closeRunEditor" @save="saveConfiguration" />
</template>
