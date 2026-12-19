<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import DrawerCompanionPanel from "../DrawerCompanionPanel.vue";
import { computed, ref, shallowRef, watch } from "vue";
import { AcornButton, AcornInlineAlert, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import CollectionDetailDrawer from "../CollectionDetailDrawer.vue";
import LoadingStatus from "../LoadingStatus.vue";
import type { ChatArtifactRef, ChatArtifactSelection } from "../../lib/live-chat";
import type { ExperimentResponseTarget } from "../../lib/experiment-responses";
import type { ExperimentsRepository } from "../../lib/experiments";
import ChatArtifactPreview from "../chat/ChatArtifactPreview.vue";

const props = defineProps<{
  artifact: ChatArtifactRef; run: string; opener: HTMLElement | null; experimentId: string;
  target: ExperimentResponseTarget; repository: ExperimentsRepository;
  sibling?: boolean; compact?: boolean;
}>();
defineEmits<{ close: [] }>();
const heading = ref<HTMLElement | null>(null);
const revision = ref(0);
const selection = shallowRef<ChatArtifactSelection | null>(null);
const surface = computed(() => props.sibling ? DrawerCompanionPanel : CollectionDetailDrawer);
const surfaceProps = computed(() => props.sibling ? {
  id: "run-artifact-preview", open: true, compact: Boolean(props.compact), title: props.artifact.title,
  closeLabel: "Close artifact", returnLabel: "Back to run", returnFocus: () => props.opener,
} : { label: props.artifact.title, dismissLabel: "Close artifact", initialFocus: heading.value, returnFocus: props.opener });

watch([() => props.target, () => props.artifact, () => props.repository, revision], async (_, __, cleanup) => {
  const controller = new AbortController();
  cleanup(() => controller.abort());
  const artifact = props.artifact;
  selection.value = { ref: artifact, status: "loading", value: null };
  try {
    const value = await props.repository.getRunArtifact?.(props.experimentId, props.target, artifact.id, controller.signal);
    if (!controller.signal.aborted) selection.value = { ref: artifact, status: value ? "ready" : "error", value: value ?? null };
  } catch {
    if (!controller.signal.aborted) selection.value = { ref: artifact, status: "error", value: null };
  }
}, { immediate: true });
</script>

<template>
  <component :is="surface" v-bind="surfaceProps" @close="$emit('close')">
    <template v-if="!sibling" #heading><AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1">{{ artifact.title }}</h2></AcornHeading></template>
    <DrawerRegion><AcornStack>
      <AcornText tone="secondary" size="sm"><p>{{ run }}</p></AcornText>
      <LoadingStatus v-if="selection?.status === 'loading'" message="Loading artifact…" />
      <AcornInlineAlert v-else-if="selection?.status === 'error'" tone="warning" announcement="polite">
        <div data-acorn-inline-alert-message><p>Couldn’t load this run’s artifact.</p></div>
        <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="revision++">Retry artifact</button></AcornButton></div>
      </AcornInlineAlert>
      <ChatArtifactPreview v-else-if="selection" :selection="selection" @close="$emit('close')" />
    </AcornStack></DrawerRegion>
  </component>
</template>
