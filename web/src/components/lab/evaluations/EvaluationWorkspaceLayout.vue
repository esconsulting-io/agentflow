<script setup lang="ts">
import { computed, provide, ref, shallowRef, useId, watch } from "vue";
import { AcornSplitLayout } from "@esconsulting-io/acorn-ui-vue";
import DrawerCompanionPanel from "../../DrawerCompanionPanel.vue";
import EvaluationAnswerWorkspace from "./EvaluationAnswerWorkspace.vue";
import { evaluationWorkspaceCompanionKey } from "../../../lib/evaluations/workspace-companion";
import type { EvaluationCompanion, EvaluationWorkspaceConversation } from "../../../lib/evaluations/workspace-companion";

const companion = shallowRef<EvaluationCompanion | null>(null);
const runAnswer = shallowRef<HTMLElement | null>(null);
const runAnswerHeader = shallowRef<HTMLElement | null>(null);
const detailTarget = shallowRef<HTMLElement | null>(null);
const reviewAnswer = shallowRef<HTMLElement | null>(null);
const reviewAnswerHeader = shallowRef<HTMLElement | null>(null);
const conversation = shallowRef<EvaluationWorkspaceConversation | null>(null);
const conversationTarget = shallowRef<HTMLElement | null>(null);
const runPane = ref<InstanceType<typeof EvaluationAnswerWorkspace> | null>(null);
const detailPane = ref<InstanceType<typeof EvaluationAnswerWorkspace> | null>(null);
const review = ref<InstanceType<typeof EvaluationAnswerWorkspace> | null>(null);
const reviewAnswerPane = ref<InstanceType<typeof DrawerCompanionPanel> | null>(null);
const answerPanelId = useId();
const emptyCompanion = { closeLabel: "Close answer", returnFocus: () => null };
const detail = computed(() => companion.value?.detail);
const target = computed(() => (conversation.value && reviewAnswer.value) || runAnswer.value);
const headerTarget = computed(() => (conversation.value && reviewAnswerHeader.value) || runAnswerHeader.value);
const answerHeader = computed(() => conversation.value ? reviewAnswerPane.value?.headerTargets : runPane.value?.headerTargets);
const detailHeader = computed(() => detailPane.value?.headerTargets);
const conversationActions = computed(() => review.value?.headerTargets?.actions);
provide(evaluationWorkspaceCompanionKey, { companion, target, headerTarget, detailTarget, detailHeader, conversation, conversationTarget, conversationActions, answerHeader });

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
      <EvaluationAnswerWorkspace ref="detailPane" v-bind="detail ?? emptyCompanion" :primary-label="detail ? 'Candidate details' : 'Evaluation workspace'" header-controls
        :suppress-open-focus="Boolean(conversation)" @close="companion?.closeDetail()">
        <EvaluationAnswerWorkspace ref="runPane" class="evaluation-run-workspace" :class="{ 'is-promoted': detail }"
          v-bind="companion?.options ?? emptyCompanion" primary-label="Evaluation run" header-controls
          :expanded="Boolean(detail || companion?.options.expanded)" :suppress-open-focus="Boolean(conversation || detail)"
          @close="companion?.close()">
          <slot />
          <template v-if="companion?.options.headerContent" #header>
            <div ref="runAnswerHeader"></div>
          </template>
          <template #answer>
            <div ref="runAnswer" :class="{ 'evaluation-companion-content': companion?.options.companionScroll === 'content' }"></div>
          </template>
        </EvaluationAnswerWorkspace>
        <template #answer>
          <div ref="detailTarget" class="evaluation-companion-content"></div>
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
          <template v-if="companion.options.headerContent" #header>
            <div ref="reviewAnswerHeader"></div>
          </template>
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
  --acorn-split-layout-expanded-inset: var(--acorn-space-sm);
  --acorn-split-layout-expanded-background: var(--acorn-app-subtle-background);
  --acorn-split-layout-border-color: var(--acorn-app-border-color);
}
.evaluation-conversation-workspace[view="companion"],
.evaluation-run-workspace.is-promoted {
  --acorn-split-layout-expanded-inset: 0;
  --acorn-split-layout-border-color: var(--acorn-app-surface-background);
}
.evaluation-companion-content {
  display: flex;
  flex: 1;
  min-block-size: 0;
  min-inline-size: 0;
}
</style>
