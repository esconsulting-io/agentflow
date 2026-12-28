<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, useId } from "vue";
import { AcornButton, AcornForm, AcornFormField, AcornInput, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import CreateDialog from "../CreateDialog.vue";
import ExperimentTraceDialog from "./ExperimentTraceDialog.vue";
import { WriteUnconfirmedError } from "../../lib/agents/write-outcome";
import { agentPath } from "../../lib/agents";
import type { Lane } from "../../lib/agent-lab";
import type { ExperimentSession, ExperimentsRepository } from "../../lib/experiments";
import type { ExperimentPromotedAgent, ExperimentResponseTarget, ResponseFeedback } from "../../lib/experiment-responses";

const props = defineProps<{
  session: ExperimentSession; repository: ExperimentsRepository; response: Lane;
  target: ExperimentResponseTarget; editable: boolean; disabled: boolean;
}>();
const emit = defineEmits<{
  updated: [value: ExperimentSession]; busy: [value: boolean]; promoted: []; navigate: [path: string];
}>();
const lifetime = new AbortController();
const formId = useId();
const traceOpen = ref(false), promotionOpen = ref(false);
const traceLauncher = ref<HTMLElement | null>(null), promotionLauncher = ref<HTMLElement | null>(null);
const nameInput = ref<HTMLInputElement | null>(null);
const working = ref(false), reviewFeedback = ref(false), reviewPromotion = ref(false);
const feedbackError = ref(""), promotionError = ref("");
const promoted = shallowRef<ExperimentPromotedAgent | null>(null);
const name = ref(""), description = ref("");

function setWorking(value: boolean) {
  working.value = value;
  emit("busy", value);
}
async function setFeedback(value: Exclude<ResponseFeedback, null>) {
  if (!props.editable || props.disabled || working.value || !props.repository.setResponseFeedback) return;
  const selected = value === "thumbs_up" ? "Positive" : "Negative";
  setWorking(true);
  feedbackError.value = "";
  try {
    const saved = await props.repository.setResponseFeedback(props.session.id, props.target,
      props.response.feedback === selected ? null : value, lifetime.signal);
    if (!lifetime.signal.aborted) emit("updated", saved);
  } catch (error) {
    if (lifetime.signal.aborted) return;
    reviewFeedback.value = error instanceof WriteUnconfirmedError;
    feedbackError.value = reviewFeedback.value ? "Couldn’t verify feedback. Check the saved response." : "Couldn’t save feedback. Try again.";
  } finally { if (!lifetime.signal.aborted) setWorking(false); }
}
async function checkFeedback() {
  if (working.value) return;
  setWorking(true);
  try {
    const saved = await props.repository.getExperiment(props.session.id, lifetime.signal);
    if (!lifetime.signal.aborted) { emit("updated", saved); feedbackError.value = ""; reviewFeedback.value = false; }
  } catch {
    if (!lifetime.signal.aborted) feedbackError.value = "Couldn’t load the saved response. Try again.";
  } finally { if (!lifetime.signal.aborted) setWorking(false); }
}
function openTrace(event: MouseEvent) {
  traceLauncher.value = event.currentTarget as HTMLElement;
  traceOpen.value = true;
}
async function promote() {
  if (!props.editable || props.disabled || working.value || promoted.value || reviewPromotion.value ||
      !name.value.trim() || !props.repository.promoteResponse) return;
  setWorking(true);
  promotionError.value = "";
  try {
    const receipt = await props.repository.promoteResponse(props.session.id, props.target,
      { name: name.value, description: description.value }, lifetime.signal);
    if (!lifetime.signal.aborted) { promoted.value = receipt; emit("promoted"); }
  } catch (error) {
    if (lifetime.signal.aborted) return;
    reviewPromotion.value = error instanceof WriteUnconfirmedError;
    promotionError.value = reviewPromotion.value ? "Couldn’t confirm the new agent. Check the agent catalog." : "Couldn’t promote this response. Check the name and try again.";
  } finally { if (!lifetime.signal.aborted) setWorking(false); }
}
async function checkPromotion() {
  if (working.value || !props.repository.checkPromotion) return;
  setWorking(true);
  try {
    const receipt = await props.repository.checkPromotion(props.session.id, props.target, lifetime.signal);
    if (lifetime.signal.aborted) return;
    promoted.value = receipt;
    promotionError.value = receipt ? "" : "The server did not return the new agent ID. Review the agent catalog before attempting another promotion.";
    if (receipt) emit("promoted");
  } catch {
    if (!lifetime.signal.aborted) promotionError.value = "Couldn’t verify the new agent. Check the catalog again.";
  } finally { if (!lifetime.signal.aborted) setWorking(false); }
}
function openPromotion(event: MouseEvent) {
  promotionLauncher.value = event.currentTarget as HTMLElement;
  promotionOpen.value = true;
}
function navigate(event: MouseEvent, path: string) {
  if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  emit("navigate", path);
}
onBeforeUnmount(() => {
  if (working.value) emit("busy", false);
  lifetime.abort();
});
</script>

<template>
  <div class="experiment-run-actions">
    <template v-if="editable && response.feedbackAvailable && repository.setResponseFeedback">
      <AcornButton variant="ghost" size="sm"><button type="button" :disabled="disabled || working || reviewFeedback"
        :aria-pressed="response.feedback === 'Positive'" @click="setFeedback('thumbs_up')">Positive feedback</button></AcornButton>
      <AcornButton variant="ghost" size="sm"><button type="button" :disabled="disabled || working || reviewFeedback"
        :aria-pressed="response.feedback === 'Negative'" @click="setFeedback('thumbs_down')">Negative feedback</button></AcornButton>
    </template>
    <AcornText v-else-if="response.feedback !== 'None'" size="sm" tone="secondary"><p>{{ response.feedback }} feedback</p></AcornText>
    <AcornButton v-if="response.traceAvailable && repository.getResponseTrace" variant="ghost" size="sm">
      <button type="button" @click="openTrace">View execution trace</button>
    </AcornButton>
    <AcornButton v-if="editable && response.promotionAvailable && repository.promoteResponse" variant="ghost" size="sm">
      <button type="button" :disabled="disabled || working" @click="openPromotion">{{ promoted ? 'View promoted agent' : 'Create agent from this run' }}</button>
    </AcornButton>
  </div>
  <AcornText v-if="feedbackError" role="alert" size="sm"><p>{{ feedbackError }}</p></AcornText>
  <AcornButton v-if="reviewFeedback" variant="secondary" size="sm"><button type="button" :disabled="working" @click="checkFeedback">Check saved response</button></AcornButton>
  <ExperimentTraceDialog v-if="response.traceAvailable && repository.getResponseTrace" :open="traceOpen"
    :return-focus="traceLauncher" :repository="repository" :session-id="session.id" :target="target" @close="traceOpen = false" />
  <Teleport v-if="promotionLauncher" to="body">
    <CreateDialog :open="promotionOpen" title="Create agent from this run" :form-id="formId"
      :submit-label="promoted || reviewPromotion ? undefined : 'Create agent'"
      :busy="working" :submit-disabled="!name.trim()" :initial-focus="nameInput" :return-focus="promotionLauncher" @close="promotionOpen = false">
          <AcornStack>
            <AcornText v-if="promoted" role="status"><p>{{ promoted.name }} is available in the agent catalog.</p></AcornText>
            <AcornText v-if="promotionError" role="alert"><p>{{ promotionError }}</p></AcornText>
            <AcornText v-if="!promoted && !reviewPromotion" size="sm"><p>Creates a specialist from the tested configuration for {{ response.name }}.</p></AcornText>
            <AcornForm v-if="!promoted && !reviewPromotion" layout="vertical"><form :id="formId" @submit.prevent="promote">
              <AcornStack>
                <AcornInput><AcornFormField label="Agent name (required)"><input ref="nameInput" v-model="name" required maxlength="255" :disabled="working"></AcornFormField></AcornInput>
                <AcornTextArea><AcornFormField label="Description (optional)"><textarea v-model="description" rows="3" maxlength="2000" :disabled="working"></textarea></AcornFormField></AcornTextArea>
              </AcornStack>
            </form></AcornForm>
          </AcornStack>
        <template v-if="promoted || reviewPromotion" #footer-actions>
          <AcornButton v-if="promoted" variant="primary" size="sm"><a :href="agentPath(promoted.id)" @click="navigate($event, agentPath(promoted.id))">View agent</a></AcornButton>
          <AcornButton v-else-if="reviewPromotion" variant="primary" size="sm"><button type="button" :disabled="working" @click="checkPromotion">Check agent catalog</button></AcornButton>
        </template>
    </CreateDialog>
  </Teleport>
</template>
