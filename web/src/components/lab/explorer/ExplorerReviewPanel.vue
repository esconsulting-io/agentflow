<script setup lang="ts">
import { withModelLabels } from "../../../lib/model-display";
import LoadingStatus from "../../LoadingStatus.vue";
import ReadFailureAlert from "../../ReadFailureAlert.vue";
import { retryRead } from "../../../lib/read-recovery";
import type { ResponseActionsValue } from "@esconsulting-io/acorn-ui-elements";
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import {
  AcornBadge, AcornBox, AcornButton, AcornContentSection, AcornDisclosure, AcornInformationList,
  AcornModelChip, AcornPanel, AcornSplitLayout, AcornStack, type AcornSplitLayoutRef,
} from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import ChatSurface from "../../chat/ChatSurface.vue";
import NativeChatItem from "../../chat/NativeChatItem.vue";
import { useTruncatedTitle } from "../useTruncatedTitle";
import { explorerSourceScope } from "../../../lib/admin-explorer";
import type { ExplorerContext, ExplorerDetail, ExplorerInfo, ExplorerMessage, ExplorerRepository, ExplorerTopic } from "../../../lib/admin-explorer";
import { explorerSeedPath, type ExplorerRoute } from "../../../lib/admin-explorer-route";
import { labDateLabel } from "../../../lib/agent-lab";
import type { RecordedChatConversation } from "../../../lib/live-chat-workspace-view";

const props = defineProps<{
  id: string; state: "loading" | "ready" | "unavailable" | "error"; detail: ExplorerDetail | null;
  repository: ExplorerRepository; route: ExplorerRoute; topics: ExplorerTopic[]; agentName: string | null;
  ownerName: string | null;
}>();
const emit = defineEmits<{ close: []; retry: []; navigate: [event: MouseEvent, path: string] }>();
const heading = ref<HTMLElement | null>(null);
const { titleText, titleTruncated } = useTruncatedTitle(() => props.detail?.row.title);
const split = ref<AcornSplitLayoutRef | null>(null);
const bounds = { primaryMin: 360, companionMin: 208, companionMax: 224 };
const compact = ref(false);
const railOpen = defineModel<boolean>("railOpen", { required: true });
const compactDetails = ref(false);
const detailsOpen = computed(() => compact.value ? compactDetails.value : railOpen.value);
const detailsToggle = ref<HTMLButtonElement | null>(null);
const reviewView = computed(() => !detailsOpen.value ? "primary" : compact.value ? "companion" : "split");
const toggleLabel = computed(() => !detailsOpen.value ? "Show conversation details"
  : compact.value ? "Back to conversation" : "Hide conversation details");
watch(() => split.value?.element, (element, _, cleanup) => {
  if (!element) return;
  const measure = () => {
    const narrow = element.clientWidth <= bounds.primaryMin + bounds.companionMin;
    if (narrow === compact.value) return;
    compact.value = narrow;
    compactDetails.value = false;
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(element);
  cleanup(() => observer.disconnect());
}, { flush: "post" });

function toggleDetails() {
  if (compact.value) compactDetails.value = !compactDetails.value;
  else railOpen.value = !railOpen.value;
}
function dismiss(source: "escape" | "button") {
  if (source === "escape" && reviewView.value === "companion") {
    compactDetails.value = false;
    detailsToggle.value?.focus();
  } else emit("close");
}

const info = shallowRef<ExplorerInfo | null>(null), infoState = ref<"idle" | "loading" | "error" | "ready">("idle");
const diagnosticRequests = new AbortController();
const copyStatus = ref<{ id: string; message: string }>();
const context = shallowRef<ExplorerContext | null>(null);
const contextState = ref<"idle" | "loading" | "error" | "ready">("idle");
const contextMessageId = ref<string | null>(null);
let contextRequest: AbortController | null = null;
let copySequence = 0;

const title = computed(() => props.detail?.row.title ?? (props.state === "unavailable" ? "Conversation unavailable" : "Conversation review"));
const recorded = computed<RecordedChatConversation | undefined>(() => {
  const detail = props.detail;
  if (!detail?.messages.length) return undefined;
  return {
    id: detail.row.id, title: detail.row.title, active: false,
    agentId: detail.row.agentId ?? "agent", agentName: props.agentName ?? detail.row.agent,
    entries: detail.messages.map(message => ({
      id: message.id, kind: message.role, text: message.text, status: message.status ?? "completed",
    })),
  };
});
const reviewMessages = computed(() => props.detail?.messages.filter(message =>
  message.role === "assistant" || message.trace.length || message.contextCallId,
) ?? []);
const traceModelLabels = computed(() => new Map((props.detail?.messages ?? []).map(({ id, trace }) => [
  id, new Map(withModelLabels(trace).map(step => [step.id, step.label])),
])));
const scope = computed(() => explorerSourceScope(props.detail?.row.scope));
const duration = computed(() => {
  if (!info.value) return "";
  const seconds = Math.round(info.value.duration);
  return seconds < 60 ? seconds + " sec" : Math.floor(seconds / 60) + " min " + (seconds % 60) + " sec";
});

function responseActions(message: ExplorerMessage): ResponseActionsValue {
  return {
    id: message.id,
    feedback: { readOnly: true, value: message.feedback === "none" ? null : message.feedback },
    actions: message.text ? [{ id: "copy", label: "Copy response" }] : [],
    onAction: () => void copyResponse(message),
  };
}
async function copyResponse({ id, text }: ExplorerMessage) {
  const sequence = ++copySequence;
  let message = "Response copied.";
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    message = "Couldn’t copy the response.";
  }
  if (sequence === copySequence && !diagnosticRequests.signal.aborted) copyStatus.value = { id, message };
}
async function loadInfo(retry = false) {
  const read = props.repository.info;
  if (!read || infoState.value === "loading" || infoState.value === "ready" || infoState.value === "error" && !retry) return;
  const signal = diagnosticRequests.signal;
  infoState.value = "loading";
  try {
    const value = await retryRead(active => read(props.id, active), signal);
    if (!signal.aborted) { info.value = value; infoState.value = "ready"; }
  } catch {
    if (!signal.aborted) infoState.value = "error";
  }
}
async function inspect(message: ExplorerMessage) {
  contextRequest?.abort();
  const request = contextRequest = new AbortController();
  context.value = null;
  contextMessageId.value = message.id;
  if (!props.repository.context || !message.contextCallId) { contextState.value = "error"; return; }
  contextState.value = "loading";
  try {
    const result = await props.repository.context(props.id, message.contextCallId, request.signal);
    if (!request.signal.aborted) { context.value = result; contextState.value = "ready"; }
  } catch {
    if (!request.signal.aborted) contextState.value = "error";
  }
}
function toggleContext(open: boolean, message: ExplorerMessage) {
  if (open) void inspect(message);
  else if (contextMessageId.value === message.id) {
    contextRequest?.abort();
    contextMessageId.value = null;
  }
}
function sourcePath(message: ExplorerMessage) {
  const agentId = props.detail?.row.agentId;
  return agentId && message.partId && message.requestPartId ? explorerSeedPath(props.route, {
    conversationId: props.id, assistantPartId: message.partId, userPartId: message.requestPartId, agentId,
  }) : null;
}

onBeforeUnmount(() => { diagnosticRequests.abort(); contextRequest?.abort(); });
defineExpose({ focus: () => heading.value?.focus() });
</script>

<template>
  <AcornPanel id="lab-detail-panel" label="Conversation review" :body-scroll="detail ? 'content' : 'panel'"
    :dismiss-action="state === 'unavailable' ? 'return' : 'close'"
    :dismiss-label="state === 'unavailable' ? 'Return to Explorer' : 'Close conversation'"
    @panel-dismiss-request="dismiss($event.detail.source)">
    <AcornHeading size="sm" slot="header"><h2 id="explorer-detail-title" ref="heading" tabindex="-1"><span v-if="detail" ref="titleText">{{ title }}</span><span v-else>{{ title }}</span></h2></AcornHeading>
    <AcornButton v-if="detail" slot="actions" variant="ghost" size="sm">
      <button ref="detailsToggle" type="button" :aria-label="toggleLabel" :title="toggleLabel"
        aria-controls="explorer-details" :aria-expanded="detailsOpen" @click="toggleDetails">
        <AppIcon :name="reviewView === 'companion' ? 'action.chat' : 'status.info'" data-acorn-button-icon="start" />
      </button>
    </AcornButton>
    <AcornStack v-if="state === 'loading' || state === 'error'">
      <AcornContentSection>
        <LoadingStatus v-if="state === 'loading'" message="Loading conversation…" />
        <ReadFailureAlert v-else message="Couldn’t load the conversation." @retry="$emit('retry')" />
      </AcornContentSection>
    </AcornStack>
    <AcornSplitLayout v-else-if="detail" ref="split" :view="reviewView" :bounds="bounds" :resizable="false"
      primary-label="Recorded chat" companion-label="Conversation information" @split-dismiss-request.stop="dismiss('escape')">
      <template #primary>
        <AcornBox inset="md" class="explorer-scroll">
          <AcornStack>
            <AcornContentSection>
              <AcornText v-if="titleTruncated" size="sm"><p class="lab-message-content">{{ title }}</p></AcornText>
              <AcornText v-if="!recorded" size="sm"><p>No messages are available for this conversation.</p></AcornText>
              <ChatSurface v-else :recorded="recorded" :recorded-user="{ label: 'User message', author: 'User' }">
                <template v-for="message in reviewMessages" :key="message.id" #[`review:${message.id}`]>
                  <AcornStack class="explorer-message">
                    <AcornStack v-if="message.role === 'assistant'" direction="inline" gap="--acorn-space-sm">
                      <NativeChatItem kind="response-actions" :value="responseActions(message)" />
                      <AcornText v-if="!message.feedback || message.feedback === 'none'" size="xs" tone="secondary"><span>No feedback</span></AcornText>
                      <AcornButton v-if="sourcePath(message)" variant="secondary" size="sm"><a :href="sourcePath(message)!" @click="$emit('navigate', $event, sourcePath(message)!)"><AppIcon name="page.experiments" data-acorn-button-icon="start" />Test in Agent Lab</a></AcornButton>
                    </AcornStack>
                    <AcornText v-if="copyStatus?.id === message.id" size="sm" role="status"><p>{{ copyStatus.message }}</p></AcornText>
                    <AcornDisclosure v-if="message.trace.length" label="View execution trace">
                      <AcornStack>
                        <AcornDisclosure v-for="step in message.trace" :key="step.id" :label="step.name">
                          <AcornInformationList><dl>
                            <div><dt>Outcome</dt><dd>{{ step.outcome }}</dd></div>
                            <div v-if="step.parent"><dt>Parent step</dt><dd>{{ step.parent }}</dd></div>
                            <div v-if="step.model"><dt>Model</dt><dd><AcornModelChip :model="step.model" :label="traceModelLabels.get(message.id)?.get(step.id)" overflow="wrap" /></dd></div>
                            <div v-if="step.start"><dt>Started</dt><dd><time :datetime="step.start">{{ new Date(step.start).toLocaleTimeString() }}</time></dd></div>
                            <div v-if="step.end"><dt>Ended</dt><dd><time :datetime="step.end">{{ new Date(step.end).toLocaleTimeString() }}</time></dd></div>
                            <div v-if="step.duration !== null"><dt>Duration</dt><dd>{{ step.duration.toLocaleString() }} ms</dd></div>
                            <div v-if="step.error"><dt>Error</dt><dd class="lab-message-content">{{ step.error }}</dd></div>
                          </dl></AcornInformationList>
                        </AcornDisclosure>
                      </AcornStack>
                    </AcornDisclosure>
                    <AcornDisclosure v-if="message.contextCallId" label="Inspect context" :open="contextMessageId === message.id" @disclosure-toggle="toggleContext($event.detail.open, message)">
                      <AcornStack v-if="contextMessageId === message.id">
                        <AcornText v-if="message.contextTokens !== null" size="sm"><p>{{ message.contextTokens }} input tokens</p></AcornText>
                        <LoadingStatus v-if="contextState === 'loading'" message="Loading recorded context…" />
                        <AcornText v-else-if="contextState === 'error'" size="sm"><p>Recorded context detail is unavailable.</p></AcornText>
                        <template v-else-if="context">
                          <AcornDisclosure v-for="category in context.categories" :key="category.id" :label="category.label + ' · ' + category.tokens + ' tokens'">
                            <AcornInformationList><dl><div v-for="item in category.items" :key="item.id"><dt>{{ item.label }}</dt><dd class="lab-message-content">{{ item.content }}</dd></div></dl></AcornInformationList>
                          </AcornDisclosure>
                        </template>
                      </AcornStack>
                    </AcornDisclosure>
                  </AcornStack>
                </template>
              </ChatSurface>
            </AcornContentSection>
          </AcornStack>
        </AcornBox>
      </template>
      <template #companion>
        <aside id="explorer-details" aria-label="Conversation details" class="explorer-scroll">
          <AcornBox inset="md">
            <AcornStack>
              <AcornHeading size="sm"><h3>Details</h3></AcornHeading>
              <AcornInformationList layout="stacked" value-width="full" separators="none"><dl>
                <div><dt>Owner</dt><dd>{{ ownerName ?? detail.row.owner }}</dd></div>
                <div><dt>Agent</dt><dd>{{ agentName ?? detail.row.agent }}</dd></div>
                <div v-if="detail.row.updated"><dt>Updated</dt><dd><time :datetime="detail.row.updated">{{ labDateLabel(detail.row.updated) }} ET</time></dd></div>
                <div><dt>Recorded scope</dt><dd>{{ scope }}</dd></div>
                <div v-if="topics.length"><dt>Topics</dt><dd><AcornStack direction="inline"><AcornBadge v-for="topic in topics" :key="topic.id" size="sm">{{ topic.name }}{{ topic.active ? '' : ' (archived)' }}</AcornBadge></AcornStack></dd></div>
              </dl></AcornInformationList>
              <AcornDisclosure v-if="repository.info" label="Usage and cost" size="sm" content-alignment="edge" content-gap="--acorn-space-sm"
                summary-width="full" indicator-placement="trailing" @disclosure-toggle="event => { if (event.detail.open) loadInfo(); }">
                <LoadingStatus v-if="infoState === 'loading'" message="Loading conversation info…" />
                <ReadFailureAlert v-else-if="infoState === 'error'" message="Couldn’t load usage and cost." @retry="loadInfo(true)" />
                <AcornInformationList v-else-if="info" layout="stacked" value-width="full" separators="none"><dl>
                  <div v-if="info.ownerId && !detail.row.ownerId"><dt>Owner</dt><dd>Unknown owner</dd></div>
                  <div><dt>Cost</dt><dd>${{ info.cost }}</dd></div>
                  <div><dt>Messages</dt><dd>{{ info.messages }}</dd></div>
                  <div><dt>Tool calls</dt><dd>{{ info.toolCalls }}</dd></div>
                  <div><dt>Artifacts</dt><dd>{{ info.artifacts }}</dd></div>
                  <div><dt>Duration</dt><dd>{{ duration }}</dd></div>
                </dl></AcornInformationList>
              </AcornDisclosure>
            </AcornStack>
          </AcornBox>
        </aside>
      </template>
    </AcornSplitLayout>
  </AcornPanel>
</template>

<style scoped>
.explorer-scroll { overflow: auto; overscroll-behavior: contain; overflow-wrap: anywhere; }
.explorer-message { margin-block-start: var(--acorn-space-sm); min-inline-size: 0; overflow-wrap: anywhere; }
</style>
