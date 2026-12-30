<script setup lang="ts">
import { computed, ref, useId } from "vue";
import { AcornButton, AcornHeading } from "@es-agentflow/acorn-ui-vue";
import { useAgentScene, useSessionSnapshot } from "./scene-context";
import { instructionsBlockId } from "../../lib/agents/sdk-context";
import { instructionsSlice } from "../../lib/agents/scenes/p09";
import { reasoningFromChoice } from "../../lib/agents/reasoning";
import { samplingFields, samplingSlice, samplingUpdate, samplingValues } from "../../lib/agents/config";
import type { EvaluationDraft, EvaluationsRepository } from "../../lib/evaluations/contracts";
import ChatEvaluationResults from "../chat/ChatEvaluationResults.vue";
import type { ChatQuestionSetContext } from "../../lib/chat-question-set";
import CollectionDetailDrawer from "../CollectionDetailDrawer.vue";
import DrawerRegion from "../DrawerRegion.vue";
import EvaluationSetup from "../lab/evaluations/EvaluationSetup.vue";

defineProps<{ repository: EvaluationsRepository; context: ChatQuestionSetContext }>();
const { edit, workspace } = useAgentScene();
const session = useSessionSnapshot(edit);
const setup = ref<InstanceType<typeof EvaluationSetup>>();
const heading = useId();
const open = ref(false);
const result = ref("");
const supported = new Set<string>([instructionsSlice, "config.model", ...samplingFields.map(field => samplingSlice(field.key))]);
const draft = computed<EvaluationDraft | undefined>(() => {
  const { agentId, slices, dirty, unreconciledDomains } = session.value;
  if (!dirty || unreconciledDomains.length || Object.entries(slices).some(([key, state]) =>
    state?.dirty && (!supported.has(key) || state.incoming !== undefined))) return;
  const candidate: EvaluationDraft = { agentId };
  const model = slices["config.model"];
  if (model?.dirty) {
    if (!model.draft?.model) return;
    const reasoning = reasoningFromChoice(model.draft.reasoning);
    candidate.model = { model_id: model.draft.model, reasoning: reasoning?.mode ? { ...reasoning, mode: reasoning.mode } : { mode: "omitted" } };
  }
  if (workspace.instructionsDirty.value) {
    const body = workspace.draftInstructions.value.trim();
    candidate.overrides = { prompt_blocks: body ? { unsaved: [{ name: instructionsBlockId, body, message: "system" }] } : { remove: [instructionsBlockId] } };
  }
  if (samplingFields.some(field => slices[samplingSlice(field.key)]?.dirty)) {
    const values = (key: "baseline" | "draft") => samplingValues(Object.fromEntries(
      samplingFields.map(field => [samplingSlice(field.key), slices[samplingSlice(field.key)]?.[key]])));
    try {
      candidate.overrides = { ...candidate.overrides, runtime_overrides: samplingUpdate(values("draft"), values("baseline")) };
    } catch { return; }
  }
  return candidate;
});
function close() {
  open.value = false;
  result.value = "";
}
</script>
<template>
  <AcornButton v-if="draft" variant="secondary" size="sm">
    <button type="button" :disabled="session.busy" @click="open = true">Evaluate draft</button>
  </AcornButton>
  <CollectionDetailDrawer v-if="open && draft" label="Evaluate draft" dismiss-label="Close evaluation" size="lg"
    @close="setup ? setup.requestLeave(close) : close()">
    <template #heading><AcornHeading size="sm"><h2 data-acorn-drawer-title tabindex="-1">{{ workspace.detail.value?.config.name }}</h2></AcornHeading></template>
    <DrawerRegion v-if="result">
      <ChatEvaluationResults :run-id="result" :context="context" open-in-new-tab />
    </DrawerRegion>
    <EvaluationSetup v-else ref="setup" :heading-id="heading" :repository="repository" :editor-draft="draft" :selected="[]" :source="null"
      @close="close" @launched="result = $event.id" />
  </CollectionDetailDrawer>
</template>
