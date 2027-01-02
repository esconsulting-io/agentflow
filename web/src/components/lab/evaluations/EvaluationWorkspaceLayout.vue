<script setup lang="ts">
import { computed, provide, ref, shallowRef, useId, watch } from "vue";
import { AcornSplitLayout } from "@es-agentflow/acorn-ui-vue";
import DrawerCompanionPanel from "../../DrawerCompanionPanel.vue";
import EvaluationAnswerWorkspace from "./EvaluationAnswerWorkspace.vue";
import { evaluationWorkspaceCompanionKey } from "../../../lib/evaluations/workspace-companion";
import type { EvaluationCompanion, EvaluationWorkspaceConversation } from "../../../lib/evaluations/workspace-companion";

const companion = shallowRef<EvaluationCompanion | null>(null);
const runAnswer = shallowRef<HTMLElement | null>(null);
const reviewAnswer = shallowRef<HTMLElement | null>(null);
const conversation = shallowRef<EvaluationWorkspaceConversation | null>(null);
const conversationTarget = shallowRef<HTMLElement | null>(null);
const runPane = ref<InstanceType<typeof EvaluationAnswerWorkspace> | null>(null);
const review = ref<InstanceType<typeof EvaluationAnswerWorkspace> | null>(null);
const reviewAnswerPane = ref<InstanceType<typeof DrawerCompanionPanel> | null>(null);
const answerPanelId = useId();
const emptyCompanion = { closeLabel: "Close answer", returnFocus: () => null };
const target = computed(() => (conversation.value && reviewAnswer.value) || runAnswer.value);
const answerHeader = computed(() => conversation.value ? reviewAnswerPane.value?.headerTargets : runPane.value?.headerTargets);
const conversationActions = computed(() => review.value?.headerTargets?.actions);
provide(evaluationWorkspaceCompanionKey, { companion, target, conversation, conversationTarget, conversationActions, answerHeader });

watch([() => conversation.value?.focusKey, () => conversation.value?.close], ([key], _, cleanup) => {
  if (key === undefined) return;
  const frame = requestAnimationFrame(() => review.value?.focusCompanion());
  cleanup(() => cancelAnimationFrame(frame));
}, { flush: "post" });

function closeConversation() {
  conversation.value?.close();
}
</script>

<template>
  <AcornSplitLayout class="evaluation-work-area" :view="conversation ? 'companion' : 'primary'" :resizable="false"
    primary-label="Evaluations" companion-label="Conversation review workspace" @split-dismiss-request.stop="closeConversation">
    <template #primary>
      <EvaluationAnswerWorkspace ref="runPane" class="evaluation-run-workspace"
        v-bind="companion?.options ?? emptyCompanion" primary-label="Evaluation run" header-controls
        :expanded="Boolean(companion?.options.expanded)" :suppress-open-focus="Boolean(conversation)"
        @close="companion?.close()">
        <slot />
        <template #answer>
          <div ref="runAnswer" :class="{ 'evaluation-companion-content': companion?.options.companionScroll === 'content' }"></div>
        </template>
      </EvaluationAnswerWorkspace>
    </template>
    <template #companion>
      <EvaluationAnswerWorkspace v-if="conversation" ref="review" class="evaluation-conversation-workspace" header-controls
        :title="conversation.title" :focus-key="String(conversation.focusKey)"
        primary-label="Answer review" companion-label="Recorded conversation"
        :primary-min="300" :companion-min="360" :primary-fraction="0.34"
        close-label="Close conversation" return-label="Return to answer" :return-focus="() => null"
        @close="closeConversation">
        <DrawerCompanionPanel v-if="companion?.options.title" ref="reviewAnswerPane" :id="answerPanelId" open :compact="false" header-controls
          :title="companion.options.title" :close-label="companion.options.closeLabel"
          :body-scroll="companion.options.companionScroll" :return-focus="companion.options.returnFocus"
          suppress-open-focus @close="companion.close()">
          <div ref="reviewAnswer" class="evaluation-companion-content"></div>
        </DrawerCompanionPanel>
        <template #answer>
          <div ref="conversationTarget"></div>
        </template>
      </EvaluationAnswerWorkspace>
    </template>
  </AcornSplitLayout>
</template>

<style scoped>
.evaluation-work-area {
  --acorn-split-layout-expanded-inset: var(--acorn-space-2);
}
.evaluation-conversation-workspace[view="companion"] {
  --acorn-split-layout-expanded-inset: 0;
}
.evaluation-companion-content {
  display: flex;
  flex: 1;
  min-block-size: 0;
  min-inline-size: 0;
}
</style>
