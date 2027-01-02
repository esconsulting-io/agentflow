<script setup lang="ts">
import { inject, onBeforeUnmount } from "vue";
import { evaluationWorkspaceCompanionKey } from "../../../lib/evaluations/workspace-companion";
import type { EvaluationCompanionOptions } from "../../../lib/evaluations/workspace-companion";

const options = defineProps<EvaluationCompanionOptions>();
const emit = defineEmits<{ close: [] }>();
const workspace = inject(evaluationWorkspaceCompanionKey);
if (!workspace) throw new Error("An evaluation companion requires an evaluation workspace layout.");

const { companion, target } = workspace;
const view = { options, close: () => emit("close") };
companion.value = view;
onBeforeUnmount(() => {
  if (companion.value === view) companion.value = null;
});
</script>

<template>
  <Teleport v-if="target" :to="target"><slot /></Teleport>
</template>
