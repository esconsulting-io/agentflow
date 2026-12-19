<script setup lang="ts">
import { computed } from "vue";
import { AcornEmptyState } from "@esconsulting-io/acorn-ui-vue";
import type { Lane } from "../../lib/agent-lab";
import type { ChatArtifactRef } from "../../lib/live-chat";
import { chatStatus, experimentChatConversation } from "../../lib/experiment-chat";
import { AcornHeading, AcornText } from "../AcornTypography";
import ChatSurface from "../chat/ChatSurface.vue";

const props = defineProps<{ response?: Lane; canOpenArtifacts: boolean }>();
defineEmits<{ artifact: [reference: ChatArtifactRef] }>();
const detailRows = [
  { part: "activity", heading: "Activity", empty: "No activity" },
  { part: "artifacts", heading: "Artifacts", empty: "No artifacts" },
] as const;
const notStarted = computed(() => ["idle", "dispatch_pending"].includes(props.response?.status ?? ""));
const recorded = computed(() => {
  const response = props.response;
  if (!response || !(response.chat?.length || response.reasoning?.trim() || response.content.trim() || response.error ||
    !notStarted.value && chatStatus(response.status) === "pending")) return;
  return experimentChatConversation(response);
});
</script>

<template>
  <div data-experiment-row="response">
    <div data-experiment-row-content>
      <AcornHeading size="sm"><h4>Response</h4></AcornHeading>
      <ChatSurface v-if="recorded" :recorded="recorded" part="response"
        :can-open-artifacts="canOpenArtifacts" @artifact="$emit('artifact', $event)" />
      <AcornEmptyState v-else :value="{ heading: notStarted ? 'Run hasn’t started' : 'No saved response', headingLevel: 5 }" />
      <slot name="details" />
    </div>
  </div>
  <div v-for="row in detailRows" :key="row.part" :data-experiment-row="row.part">
    <div data-experiment-row-content>
      <div class="experiment-run-details">
        <AcornHeading size="sm"><h4>{{ row.heading }}</h4></AcornHeading>
        <div class="experiment-run-detail-content">
          <ChatSurface v-if="recorded" :recorded="recorded" :part="row.part"
            :can-open-artifacts="canOpenArtifacts" @artifact="$emit('artifact', $event)" />
        </div>
        <AcornText class="experiment-run-detail-empty" tone="secondary" size="sm">
          <span><span aria-hidden="true">—</span><span class="sr-only">{{ row.empty }}</span></span>
        </AcornText>
      </div>
    </div>
  </div>
</template>
