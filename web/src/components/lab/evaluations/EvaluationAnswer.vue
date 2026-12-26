<script setup lang="ts">
import { answerLabel } from "./evaluation-format";
import { vDrawerScrollFade } from "../../../composables/drawer-scroll-fade";
import { formatModelName } from "../../../lib/model-display";
import LoadingStatus from "../../LoadingStatus.vue";
import { computed, inject, nextTick, onBeforeUnmount, ref, shallowRef, watch, watchEffect } from "vue";
import { AcornMarkdown, AcornModelChip, AcornBadge, AcornBox, AcornButton, AcornEmptyState, AcornInformationList, AcornInlineAlert, AcornMenu, AcornMenuItem, AcornStack, AcornTooltip } from "@es-agentflow/acorn-ui-vue";
import type { MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import AppIcon from "../../AppIcon.vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import type { Attempt, EvaluationTranscript, EvaluationsRepository, RetryKind, Run, RunQuestion } from "../../../lib/evaluations/contracts";
import type { ChatArtifactRef, ChatArtifactSelection } from "../../../lib/live-chat";
import { runAttemptOutcome, attemptReason, canRetry } from "../../../lib/evaluations/state";
import { answerStoreKey, type AnswerEntry } from "../../../lib/evaluations/answer-store";
import { metricLabel, readable, unrecordedAnswerLabel } from "./evaluation-format";
import { evaluationWorkspaceCompanionKey, type AnswerLayout, type EvaluationAnswerHeaderTargets, type EvaluationWorkspaceConversation } from "../../../lib/evaluations/workspace-companion";
import type { RecordedChatConversation } from "../../../lib/live-chat-workspace-view";
import { toolsActiveElement } from "../../../lib/tools-focus";
import EvaluationHumanReview from "./EvaluationHumanReview.vue";
import ChatArtifactPreview from "../../chat/ChatArtifactPreview.vue";
import ChatSurface from "../../chat/ChatSurface.vue";
import EvaluationConversationInfo from "./EvaluationConversationInfo.vue";
import EvaluationQuestion from "./EvaluationQuestion.vue";

const props = defineProps<{ run: Run; question: RunQuestion; attempt: Attempt; repository: EvaluationsRepository; label: string;
  admin: boolean; busy: boolean; outsideFilters: boolean; copyLinkNotice: string;
  layout?: AnswerLayout; headerTargets?: EvaluationAnswerHeaderTargets }>();
const emit = defineEmits<{ retry: [kind: RetryKind, id: string]; "copy-link": [] }>();
const workspace = inject(evaluationWorkspaceCompanionKey);
if (!workspace) throw new Error("An evaluation answer requires an evaluation workspace layout.");
const { conversation, conversationTarget, conversationActions, answerHeader } = workspace;
const header = computed(() => props.headerTargets ?? answerHeader.value);
type RerunAction = { value: string; label: string; kind: RetryKind; id: string };
const reviewingConversations = computed(() => props.layout === "review-conversations");
const transcript = ref<EvaluationTranscript | null>(null);
const infoAccess = computed(() => transcript.value?.infoAccess);
const readInfo = computed(() => {
  const saved = transcript.value;
  const { repository, run } = props;
  return saved && repository.conversationInfo?.bind(repository, run, saved.id);
});
const showSavedConversation = ref(false);
const conversationFocus = ref(0);
const artifact = shallowRef<ChatArtifactSelection | null>(null);
const artifactHeading = ref<HTMLElement | null>(null);
let artifactRequest: AbortController | null = null;
let artifactOpener: HTMLElement | null = null;
function resetArtifact() {
  artifactRequest?.abort();
  artifactRequest = null;
  artifact.value = null;
  artifactOpener = null;
}
function closeArtifact() {
  const opener = artifactOpener;
  resetArtifact();
  if (opener?.isConnected) opener.focus();
}
const transcriptState = ref<"idle" | "loading" | "error">("idle");
const judges = computed(() => [...props.attempt.judge_attempts].sort((a, b) => b.attempt_number - a.attempt_number));
const answerStore = inject(answerStoreKey, null);
const answerEntry = ref<AnswerEntry | null>(null);
watchEffect(() => { answerEntry.value = props.run.answers_omitted ? answerStore?.get(props.question.id) ?? null : null; });
const loadedAttempt = computed(() => answerEntry.value?.state === "ready" ? answerStore?.attempt(props.question.id, props.attempt.id) : null);
const answerState = computed(() => answerEntry.value?.state ?? "ready");
const matchingVerdicts = computed(() => !!props.question.turns[0]?.reviewed_turn_count);
const candidateAnswer = computed(() => answerLabel(props.question.turns[0], (loadedAttempt.value ?? props.attempt).candidate_answer));
const evidence = ref<InstanceType<typeof AcornBox> | null>(null);
let request: AbortController | null = null;
const conversationId = ref<string | null>(null);
const conversationTitle = computed(() => {
  const id = conversationId.value;
  if (!id) return showSavedConversation.value ? "Recorded conversation" : undefined;
  const title = transcript.value?.title;
  if (title && title !== "Recorded conversation") return title;
  if (id === props.attempt.conversation_id) return "Candidate conversation";
  const judge = judges.value.find(item => item.conversation_id === id);
  return judge && judges.value.length > 1 ? `Judge conversation · Attempt ${judge.attempt_number}` : "Judge conversation";
});
const recordedConversation = computed<RecordedChatConversation | undefined>(() => {
  const saved = transcript.value;
  if (!saved) return;
  const candidate = saved.id === props.attempt.conversation_id;
  return {
    id: saved.id, title: saved.title, entries: saved.entries, active: false,
    agentId: candidate ? props.attempt.agent_id : saved.id,
    agentName: candidate ? props.label : "Evaluation Judge",
  };
});
let transcriptTrigger: HTMLElement | null = null;
function resetTranscript() {
  request?.abort();
  resetArtifact();
  conversationId.value = null;
  transcript.value = null;
  transcriptState.value = "idle";
}
async function closeConversation() {
  const trigger = transcriptTrigger;
  const { id } = props.attempt;
  const runId = props.run.id;
  const { key } = props.repository;
  showSavedConversation.value = false;
  resetTranscript();
  transcriptTrigger = null;
  await nextTick();
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (conversationTitle.value || props.run.id !== runId || props.attempt.id !== id || props.repository.key !== key) return;
    const target = trigger?.isConnected ? trigger : evidence.value?.element?.closest("acorn-panel")
      ?.querySelector<HTMLElement>('h2[tabindex="-1"]');
    target?.focus({ preventScroll: true });
  }));
}
let publishedConversation: EvaluationWorkspaceConversation | null = null;
function clearWorkspaceConversation() {
  if (conversation.value === publishedConversation) conversation.value = null;
  publishedConversation = null;
}
watch([conversationTitle, conversationFocus], ([title, focusKey]) => {
  if (!title) {
    clearWorkspaceConversation();
    return;
  }
  publishedConversation = { title, focusKey, close: closeConversation };
  conversation.value = publishedConversation;
}, { immediate: true });
onBeforeUnmount(() => {
  clearWorkspaceConversation();
  resetTranscript();
});
async function openConversation(id: string, trigger: HTMLElement | null = null) {
  resetTranscript();
  transcriptTrigger = trigger;
  conversationId.value = id;
  conversationFocus.value++;
  const controller = new AbortController();
  request = controller;
  transcriptState.value = "loading";
  try {
    const result = await props.repository.conversation(props.run, id, controller.signal);
    if (controller.signal.aborted) return;
    transcript.value = result;
    transcriptState.value = "idle";
  } catch { if (!controller.signal.aborted) transcriptState.value = "error"; }
}
const firstConversation = computed(() => props.attempt.conversation_id ?? judges.value.find(judge => judge.conversation_id)?.conversation_id);
watch([reviewingConversations, () => props.run.id, () => props.attempt.id, () => props.repository.key], ([enabled]) => {
  resetTranscript();
  transcriptTrigger = null;
  showSavedConversation.value = enabled;
  if (enabled && firstConversation.value) void openConversation(firstConversation.value);
}, { immediate: true });
watch(firstConversation, id => {
  if (showSavedConversation.value && id && !conversationId.value) void openConversation(id);
});

const judgment = computed(() => runAttemptOutcome(props.attempt, judges.value[0]));
const scoredJudgment = computed(() => judgment.value === "pass" || judgment.value === "fail");
const judgmentTone = { pass: "success", fail: "danger", error: "danger", running: "info", pending: "info", unjudged: "neutral" } as const;
const judgmentReason = computed(() => attemptReason(props.attempt, judges.value[0]));
function retryAction(kind: RetryKind, id: string, label: string): RerunAction[] {
  if (!canRetry(props.run, kind, id)) return [];
  return [{ value: `retry-${kind}-${id}`, label, kind, id }];
}
const rerunActions = computed(() => [
  ...retryAction("candidate-attempts", props.attempt.id, "Rerun candidate"),
  ...retryAction("questions", props.question.id, "Rerun candidates for this question"),
  ...judges.value.flatMap(judge => retryAction("judge-attempts", judge.id, "Rerun judge")),
]);
function rerun(event: CustomEvent<MenuSelectDetail>) {
  const action = rerunActions.value.find(item => item.value === event.detail.value);
  if (action && !props.busy) emit("retry", action.kind, action.id);
}
async function openArtifact(reference: ChatArtifactRef) {
  const saved = transcript.value;
  if (!saved) return;
  resetArtifact();
  artifactOpener = toolsActiveElement();
  const controller = new AbortController();
  artifactRequest = controller;
  artifact.value = { ref: reference, status: "loading", value: null };
  void nextTick(() => {
    if (!controller.signal.aborted) artifactHeading.value?.focus();
  });
  try {
    const result = await props.repository.artifact(props.run, saved.id, reference.id, controller.signal);
    if (result.id !== reference.id || result.type !== "artifact" && result.type !== reference.type) throw new Error("Artifact identity changed.");
    if (!controller.signal.aborted) artifact.value = { ref: reference, status: "ready", value: result };
  } catch {
    if (!controller.signal.aborted) artifact.value = { ref: reference, status: "error", value: null };
  }
}
</script>
<template>
    <Teleport v-if="header?.titleActions" :to="header.titleActions">
      <AcornTooltip>
        <AcornButton variant="ghost" size="icon-sm">
          <button type="button" aria-label="Copy answer link" @click="emit('copy-link')">
            <AppIcon name="action.copy-link" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <template #content><span>Copy answer link</span></template>
      </AcornTooltip>
    </Teleport>
    <Teleport v-if="header?.actions && rerunActions.length" :to="header.actions">
      <AcornMenu label="Rerun" placement="bottom-end" @menu-select="rerun">
        <AcornButton variant="secondary" size="sm">
          <button type="button" data-acorn-menu-trigger>
            Rerun<AppIcon name="action.dropdown" data-acorn-button-icon="end" />
          </button>
        </AcornButton>
        <div data-acorn-menu-content hidden>
          <AcornMenuItem v-for="action in rerunActions" :key="action.value" :value="action.value" :disabled="busy">
            <AppIcon name="action.rerun" /><span>{{ action.label }}</span>
          </AcornMenuItem>
        </div>
      </AcornMenu>
    </Teleport>
    <AcornBox ref="evidence" v-drawer-scroll-fade class="answer-evidence" :data-question-layout="layout" inset="md">
      <AcornStack>
        <AcornInlineAlert v-if="scoredJudgment" class="answer-verdict" :tone="judgment === 'pass' ? 'success' : 'critical'" announcement="off">
          <div class="answer-verdict-message" data-acorn-inline-alert-message>
            <span data-acorn-inline-alert-icon aria-hidden="true">
              <AppIcon :name="judgment === 'pass' ? 'status.success' : 'action.close'" />
            </span>
            <AcornText size="md" weight="medium"><span>{{ matchingVerdicts ? (judgment === 'pass' ? 'Agree' : 'Disagree') : readable(judgment) }}</span></AcornText>
          </div>
        </AcornInlineAlert>
        <slot name="context" />
        <AcornText v-if="copyLinkNotice" size="sm" role="status"><p>{{ copyLinkNotice }}</p></AcornText>
        <AcornText v-if="outsideFilters" size="sm" role="status"><p>This answer is outside the current filters.</p></AcornText>
        <AcornInformationList layout="stacked" separators="none" value-width="full">
          <dl aria-label="Answer review">
            <div>
              <dt><AcornText size="sm" tone="secondary"><span>Candidate</span></AcornText></dt>
              <dd>
                <div class="eval-answer-model">
                  <AcornModelChip :model="attempt.model_id ?? undefined" :label="label" presentation="inline" />
                  <AcornText size="sm" tone="secondary">
                    <span><template v-if="(run.trials_per_question ?? 1) > 1">Trial {{ question.trial_number }}<template v-if="attempt.attempt_number > 1"> · Retry {{ attempt.attempt_number - 1 }}</template></template><template v-else>Attempt {{ attempt.attempt_number }}</template><template v-if="attempt.status !== 'completed'"> · {{ readable(attempt.status) }}</template></span>
                  </AcornText>
                </div>
              </dd>
            </div>
            <EvaluationQuestion :question="question" :response="{ run, repository, attempt }" />
            <div>
              <dt><AcornText size="sm" tone="secondary"><span>{{ matchingVerdicts ? 'Judge response' : question.turns.length > 1 ? 'Conversation' : 'Candidate answer' }}</span></AcornText></dt>
              <dd>
                <div class="answer-value">
                  <LoadingStatus v-if="answerState === 'loading' || answerState === 'idle'" message="Loading answer…" />
                  <AcornInlineAlert v-else-if="answerState === 'error'" tone="critical">
                    <div data-acorn-inline-alert-message>Couldn’t load this answer.</div>
                    <div data-acorn-inline-alert-actions>
                      <AcornButton variant="secondary" size="sm"><button type="button" @click="answerEntry?.retry()">Try again</button></AcornButton>
                    </div>
                  </AcornInlineAlert>
                  <AcornMarkdown v-else-if="question.turns.length === 1" :content="candidateAnswer || unrecordedAnswerLabel(attempt.status)" />
                  <AcornText v-if="attempt.error" size="sm" role="status"><p>{{ attempt.error }}</p></AcornText>
                  <AcornText v-if="attempt.failed_turn" size="sm" tone="secondary"><p>Failed on turn {{ attempt.failed_turn }}</p></AcornText>
                  <AcornButton v-if="attempt.conversation_id" variant="link" alignment="content-start" size="sm">
                    <button type="button" :aria-expanded="conversationId === attempt.conversation_id"
                      @click="openConversation(attempt.conversation_id, $event.currentTarget as HTMLElement)">
                      View conversation
                      <AppIcon name="action.continue" data-acorn-button-icon="end" />
                    </button>
                  </AcornButton>
                </div>
              </dd>
            </div>
            <div v-if="!matchingVerdicts || !scoredJudgment">
              <dt><AcornText size="sm" tone="secondary"><span>Judgment</span></AcornText></dt>
              <dd>
                <div class="answer-value">
                  <div v-if="!scoredJudgment">
                    <AcornBadge size="sm" :tone="judgmentTone[judgment]">{{ judgment === 'unjudged' ? 'Not judged' : readable(judgment) }}</AcornBadge>
                  </div>
                  <AcornText v-if="judgmentReason" size="md"><p class="eval-review-text">{{ judgmentReason }}</p></AcornText>
                  <template v-for="(judge, index) in judges" :key="judge.id">
                    <AcornText v-if="index" size="sm" tone="secondary">
                      <p>{{ formatModelName(judge.model_id) }} · Attempt {{ judge.attempt_number }} · {{ readable(judge.verdict?.verdict ?? judge.status) }}<span v-if="judge.verdict?.reason || judge.error"> · {{ judge.verdict?.reason || judge.error }}</span></p>
                    </AcornText>
                    <AcornButton v-if="judge.conversation_id" variant="link" alignment="content-start" size="sm">
                      <button type="button" :aria-expanded="conversationId === judge.conversation_id"
                        @click="openConversation(judge.conversation_id, $event.currentTarget as HTMLElement)">
                        {{ judges.length > 1 ? `View judge conversation · Attempt ${judge.attempt_number}` : "View judge conversation" }}
                        <AppIcon name="action.continue" data-acorn-button-icon="end" />
                      </button>
                    </AcornButton>
                  </template>
                </div>
              </dd>
            </div>
            <EvaluationHumanReview v-if="!matchingVerdicts && repository.reviews && judges[0]?.human_review_available && candidateAnswer"
              :key="judges[0].id" :api="repository.reviews" :run="run.id" :judge="judges[0].id" />
            <div v-if="attempt.metrics?.cost || attempt.metrics?.held_usd">
              <dt><AcornText size="sm" tone="secondary"><span>Cost</span></AcornText></dt>
              <dd>
                <AcornText size="md"><span>{{ metricLabel(attempt.metrics?.cost) }}</span></AcornText>
                <AcornText v-if="attempt.metrics?.held_usd" size="sm" tone="secondary"><p>Unsettled holds ${{ attempt.metrics.held_usd }}</p></AcornText>
              </dd>
            </div>
            <div v-if="attempt.metrics?.execution_time">
              <dt><AcornText size="sm" tone="secondary"><span>Latency</span></AcornText></dt>
              <dd><AcornText size="md"><span>{{ metricLabel(attempt.metrics?.execution_time) }}</span></AcornText></dd>
            </div>
            <div v-if="attempt.metrics?.tokens || attempt.metrics?.llm_calls != null">
              <dt><AcornText size="sm" tone="secondary"><span>Tokens</span></AcornText></dt>
              <dd>
                <AcornText size="md"><span>{{ attempt.metrics?.tokens?.total?.toLocaleString() ?? 'Unavailable' }}</span></AcornText>
                <AcornText v-if="attempt.metrics?.llm_calls != null && attempt.metrics?.tool_calls != null" size="sm" tone="secondary">
                  <p>{{ attempt.metrics.llm_calls }} model calls · {{ attempt.metrics.tool_calls }} tool calls</p>
                </AcornText>
              </dd>
            </div>
          </dl>
        </AcornInformationList>
        <AcornButton v-if="admin && !run.is_holdout && attempt.status === 'completed' && run.questions.every(q => !q.turns[0]?.reviewed_turn_count || q.turns[0]?.review_split === 'development')" variant="secondary" size="sm">
          <a :href="`/chat/conversations?layout=focused&evalRun=${run.id}&evalAttempt=${attempt.id}`">{{ matchingVerdicts ? 'Improve judge in chat' : 'Improve agent in chat' }}</a>
        </AcornButton>
      </AcornStack>
    </AcornBox>
    <Teleport v-if="infoAccess && readInfo && conversationActions" :to="conversationActions">
      <EvaluationConversationInfo :key="conversationFocus" :access="infoAccess" :read="readInfo" />
    </Teleport>
    <Teleport v-if="conversationTitle && conversationTarget" :to="conversationTarget">
      <AcornStack>
        <AcornText v-if="!conversationId" size="sm"><p>No conversations were recorded for this answer.</p></AcornText>
        <LoadingStatus v-if="transcriptState === 'loading'" message="Loading recorded conversation…" />
        <AcornInlineAlert v-if="transcriptState === 'error'" tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message>Couldn’t load the recorded conversation.</div>
          <div v-if="conversationId" data-acorn-inline-alert-actions>
            <AcornButton variant="secondary" size="sm">
              <button type="button" @click="openConversation(conversationId, transcriptTrigger)">Retry conversation</button>
            </AcornButton>
          </div>
        </AcornInlineAlert>
        <AcornStack v-if="transcript">
          <ChatSurface v-if="recordedConversation?.entries.length" :recorded="recordedConversation" can-open-artifacts @artifact="openArtifact" />
          <AcornEmptyState v-else variant="panel" :value="{ heading: 'No recorded messages', headingLevel: 3 }" />
          <AcornStack v-if="artifact">
            <AcornHeading size="sm"><h3 ref="artifactHeading" tabindex="-1">{{ artifact.value?.title || artifact.ref.title }}</h3></AcornHeading>
            <LoadingStatus v-if="artifact.status === 'loading'" message="Loading artifact…" />
            <AcornInlineAlert v-else-if="artifact.status === 'error'" tone="critical" announcement="assertive">
              <div data-acorn-inline-alert-message><p>The recorded artifact is unavailable or you don’t have access.</p></div>
            </AcornInlineAlert>
            <ChatArtifactPreview v-else :selection="artifact" @close="closeArtifact" />
            <AcornButton variant="secondary" size="sm"><button type="button" @click="closeArtifact">Close artifact</button></AcornButton>
          </AcornStack>
        </AcornStack>
      </AcornStack>
    </Teleport>
</template>
<style scoped>
.answer-evidence { flex: 1; min-block-size: 0; min-inline-size: 0; overflow: auto; overscroll-behavior: contain; }
.answer-verdict-message { align-items: center; }
.answer-value { display: grid; gap: var(--acorn-space-xs); }
.eval-answer-model { display: flex; flex-wrap: wrap; align-items: center; gap: var(--acorn-space-sm); }
.eval-review-text { margin: 0; overflow-wrap: anywhere; white-space: pre-wrap; }
</style>
