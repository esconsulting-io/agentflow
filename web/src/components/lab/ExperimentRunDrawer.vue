<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import { computed, ref } from "vue";
import { AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import CollectionDetailDrawer from "../CollectionDetailDrawer.vue";
import type { Lane } from "../../lib/agent-lab";
import type { ChatArtifactRef, ChatEntry } from "../../lib/live-chat";
import ChatSurface from "../chat/ChatSurface.vue";
import ExperimentRunScope from "./ExperimentRunScope.vue";
import { experimentChatConversation } from "../../lib/experiment-chat";

const props = defineProps<{
  title: string; opener: HTMLElement; conversationId?: string;
  turns: { id: string | number; message: { id: string; plainText: string }; response: Lane }[];
  canOpenArtifacts: boolean;
  artifactOpen?: boolean;
}>();
const emit = defineEmits<{ close: []; artifact: [turnId: string | number, response: Lane, reference: ChatArtifactRef]; 'close-artifact': [] }>();
const heading = ref<HTMLElement | null>(null);
const scope = computed(() => props.turns.find(turn => turn.response.scope)?.response.scope);
const segments = computed(() => props.turns.map(turn => ({
  turn, transcript: experimentChatConversation(turn.response, { id: turn.message.id, text: turn.message.plainText }),
})));
const recorded = computed(() => {
  const first = segments.value[0]?.transcript;
  if (!first) return;
  return {
    ...first, id: props.conversationId ?? first.id, title: props.title,
    entries: segments.value.flatMap(item => item.transcript.entries),
    active: segments.value.some(item => item.transcript.active),
  };
});

function openArtifact(reference: ChatArtifactRef, entry: ChatEntry) {
  const source = segments.value.find(item => item.transcript.entries.includes(entry));
  if (source) emit('artifact', source.turn.id, source.turn.response, reference);
}
</script>

<template>
  <CollectionDetailDrawer :label="title" dismiss-label="Close run" size="lg"
    :companion-open="artifactOpen" companion-label="Run artifact"
    :initial-focus="heading" :return-focus="opener" @close="emit('close')"
    @close-companion="emit('close-artifact')">
    <template #heading><AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1">{{ title }}</h2></AcornHeading></template>
    <DrawerRegion>
      <AcornStack>
        <ExperimentRunScope v-if="scope" :scope="scope" />
        <ChatSurface v-if="recorded" :recorded="recorded" :can-open-artifacts="canOpenArtifacts" @artifact="openArtifact" />
        <AcornText v-else tone="secondary"><p>No messages in this run yet.</p></AcornText>
      </AcornStack>
    </DrawerRegion>
    <template #companion="scope"><slot name="artifact" v-bind="scope" /></template>
  </CollectionDetailDrawer>
</template>
