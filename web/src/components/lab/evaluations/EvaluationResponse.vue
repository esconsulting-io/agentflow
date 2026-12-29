<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef } from "vue";
import { AcornButton, AcornInlineAlert, AcornMarkdown, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { EvaluationsRepository, Run } from "../../../lib/evaluations/contracts";
import type { ChatArtifactRef, ChatArtifactSelection } from "../../../lib/live-chat";
import { toolsActiveElement } from "../../../lib/tools-focus";
import { AcornHeading } from "../../AcornTypography";
import ChatArtifactPreview from "../../chat/ChatArtifactPreview.vue";
import LoadingStatus from "../../LoadingStatus.vue";
import { answerContent } from "./evaluation-format";

const props = defineProps<{ run: Run; repository: EvaluationsRepository; conversationId?: string | null; answer?: string }>();
const content = computed(() => answerContent(props.answer));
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
async function openArtifact(reference: ChatArtifactRef) {
  resetArtifact();
  artifactOpener = toolsActiveElement();
  const controller = new AbortController();
  artifactRequest = controller;
  artifact.value = { ref: reference, status: "loading", value: null };
  void nextTick(() => {
    if (!controller.signal.aborted) artifactHeading.value?.focus();
  });
  try {
    if (!props.conversationId) throw new Error("Missing recorded conversation");
    const result = await props.repository.artifact(props.run, props.conversationId, reference.id, controller.signal);
    if (result.id !== reference.id || result.type !== "artifact" && result.type !== reference.type) throw new Error("Artifact identity changed.");
    if (!controller.signal.aborted) artifact.value = { ref: reference, status: "ready", value: result };
  } catch {
    if (!controller.signal.aborted) artifact.value = { ref: reference, status: "error", value: null };
  }
}
onBeforeUnmount(resetArtifact);
</script>
<template>
  <slot :open-artifact="openArtifact">
    <AcornMarkdown v-if="content.text" :content="content.text" />
    <AcornButton v-for="item in content.artifacts" :key="item.id" variant="secondary" size="sm">
      <button type="button" @click="openArtifact(item)">{{ item.title }}</button>
    </AcornButton>
  </slot>
  <AcornStack v-if="artifact">
    <AcornHeading size="sm"><h3 ref="artifactHeading" tabindex="-1">{{ artifact.value?.title || artifact.ref.title }}</h3></AcornHeading>
    <LoadingStatus v-if="artifact.status === 'loading'" message="Loading artifact…" />
    <AcornInlineAlert v-else-if="artifact.status === 'error'" tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>The recorded artifact is unavailable or you don’t have access.</p></div>
    </AcornInlineAlert>
    <ChatArtifactPreview v-else :selection="artifact" @close="closeArtifact" />
    <AcornButton variant="secondary" size="sm"><button type="button" @click="closeArtifact">Close artifact</button></AcornButton>
  </AcornStack>
</template>
