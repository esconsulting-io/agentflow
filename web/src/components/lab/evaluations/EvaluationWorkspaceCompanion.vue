<script setup lang="ts">
import { inject, onBeforeUnmount } from "vue";
import { evaluationWorkspaceCompanionKey } from "../../../lib/evaluations/workspace-companion";
import type { EvaluationCompanionOptions } from "../../../lib/evaluations/workspace-companion";

const { detail, ...options } = defineProps<EvaluationCompanionOptions & { detail?: EvaluationCompanionOptions }>();
const emit = defineEmits<{ close: []; "close-detail": [] }>();
const workspace = inject(evaluationWorkspaceCompanionKey);
if (!workspace) throw new Error("An evaluation companion requires an evaluation workspace layout.");

const { companion, target, headerTarget, detailTarget, detailHeader } = workspace;
const view = { options, get detail() { return detail; }, close: () => emit("close"), closeDetail: () => emit("close-detail") };
companion.value = view;
onBeforeUnmount(() => {
  if (companion.value === view) companion.value = null;
});
</script>

<template>
  <Teleport v-if="headerTarget && headerContent" :to="headerTarget"><slot name="header" /></Teleport>
  <Teleport v-if="target" :to="target"><slot /></Teleport>
  <Teleport v-if="detailTarget && $slots.detail" :to="detailTarget">
    <slot name="detail" :header-targets="detailHeader" />
  </Teleport>
</template>
