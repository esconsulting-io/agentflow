<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { AcornButton, AcornInlineAlert, AcornPopover } from "@es-agentflow/acorn-ui-vue";
import type { PopoverOpenChangeDetail } from "@es-agentflow/acorn-ui-vue";
import type { ConversationDiagnostics } from "../../../lib/responses/conversations.ts";
import type { EvaluationTranscript } from "../../../lib/evaluations/contracts";
import { retryRead } from "../../../lib/read-recovery";
import AppIcon from "../../AppIcon.vue";
import { AcornText } from "../../AcornTypography";
import LoadingStatus from "../../LoadingStatus.vue";
import { formatBudgetUsd, formatDuration } from "./evaluation-format";

const props = defineProps<{
  access: NonNullable<EvaluationTranscript["infoAccess"]>;
  read: (signal: AbortSignal) => Promise<ConversationDiagnostics | null>;
}>();
const content = ref<HTMLElement | null>(null);
const open = ref(false);
const unavailable = ref(false);
const state = ref<"loading" | "ready" | "error">("loading");
const info = ref<ConversationDiagnostics>();
let request: AbortController | undefined;

const rows = computed(() => {
  const current = info.value;
  if (!current) return [];
  const owner = current.owner_user_id === null ? "—" :
    (current.owner_user_id === props.access.ownerId && props.access.ownerName) || "Unknown owner";
  const details = [
    ["Owner", owner], ["Cost", formatBudgetUsd(Number(current.total_cost_usd))],
    ["Messages", current.message_count], ["Tool calls", current.tool_call_count],
    ["Artifacts", current.artifact_count], ["Span", formatDuration(current.duration_seconds)],
  ];
  const { contextUtilization } = props.access;
  if (contextUtilization !== undefined) {
    const percentage = Math.min(100, Math.max(0, contextUtilization));
    details.push(["Context utilization", Math.round(percentage * 10) / 10 + "%"]);
  }
  return details;
});

async function load() {
  request?.abort();
  const { read } = props;
  const controller = request = new AbortController();
  state.value = "loading";
  info.value = undefined;
  try {
    const result = await retryRead(read, controller.signal);
    if (controller.signal.aborted) return;
    if (result === null) {
      open.value = false;
      unavailable.value = true;
      return;
    }
    info.value = result;
    state.value = "ready";
  } catch {
    if (!controller.signal.aborted) state.value = "error";
  }
}

function toggle(event: CustomEvent<PopoverOpenChangeDetail>) {
  open.value = event.detail.open;
  if (open.value) void load();
  else request?.abort();
}
function closeFromTrigger(event: KeyboardEvent) {
  if (!open.value) return;
  event.preventDefault();
  event.stopPropagation();
  open.value = false;
  request?.abort();
}
function retry() {
  content.value?.focus({ preventScroll: true });
  void load();
}
onBeforeUnmount(() => request?.abort());
</script>

<template>
  <AcornPopover v-if="!unavailable" :open="open" controlled placement="bottom-end" @popover-open-change="toggle">
    <AcornButton variant="ghost" size="icon-sm">
      <button type="button" aria-label="View conversation info" title="View conversation info" data-acorn-popover-trigger @keydown.esc="closeFromTrigger">
        <AppIcon name="status.info" data-acorn-button-icon="start" />
      </button>
    </AcornButton>
    <div ref="content" class="conversation-info-content" data-acorn-popover-content aria-label="Conversation info" hidden>
      <LoadingStatus v-if="state === 'loading'" message="Loading conversation info…" />
      <AcornInlineAlert v-else-if="state === 'error'" tone="critical" announcement="assertive">
        <div data-acorn-inline-alert-message>Couldn’t load conversation info.</div>
        <div data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm">
            <button type="button" @click="retry">Reload conversation info</button>
          </AcornButton>
        </div>
      </AcornInlineAlert>
      <dl v-else class="conversation-info-list">
        <div v-for="[label, value] in rows" :key="label">
          <dt><AcornText size="sm" tone="secondary"><span>{{ label }}</span></AcornText></dt>
          <dd><AcornText size="sm"><span>{{ value }}</span></AcornText></dd>
        </div>
      </dl>
    </div>
  </AcornPopover>
</template>

<style scoped>
.conversation-info-content { inline-size: 16rem; }
.conversation-info-list { display: grid; gap: var(--acorn-space-xs); margin: 0; }
.conversation-info-list > div {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr);
  align-items: baseline;
  gap: var(--acorn-space-sm);
}
.conversation-info-list dd { margin: 0; text-align: end; }
</style>
