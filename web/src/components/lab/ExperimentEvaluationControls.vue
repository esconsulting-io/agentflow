<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId } from "vue";
import { AcornBox, AcornButton, AcornCheckbox, AcornDialog, AcornForm, AcornFormField, AcornInput, AcornRadio, AcornRadioGroup, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import { WriteUnconfirmedError } from "../../lib/agents/write-outcome";
import { validEvaluationCap } from "../../lib/experiment-evaluation-wire";
import type { ExperimentEvaluation, ExperimentRecommendationChange, ExperimentSession, ExperimentValidationDraft, ExperimentsRepository } from "../../lib/experiments";

const props = defineProps<{ session: ExperimentSession; repository: ExperimentsRepository }>();
const emit = defineEmits<{ queued: [run: ExperimentEvaluation]; updated: [session: ExperimentSession] }>();
const lifetime = new AbortController(), formId = useId(), scopeName = useId();
const open = ref(false), busy = ref(false), retryKey = ref(""), unavailable = ref(false);
const scope = ref<ExperimentValidationDraft["scope"]>("question_set");
const candidates = ref<string[]>([]);
const cap = ref("1.00"), suggestions = ref(""), notice = ref(""), error = ref("");
const opener = ref<HTMLElement | null>(null), title = ref<HTMLElement | null>(null);
const eligible = computed(() => props.session.slots.filter(slot => props.session.validationCandidateIds?.includes(slot.id)));
const pendingRecommendations = computed(() => ["queued", "processing"].includes(props.session.auto?.attempt?.status ?? ""));
const hasOpenProposals = computed(() => props.session.auto?.proposals.some(item => ["recommended", "edited"].includes(item.status)));

function launch(event: MouseEvent) {
  opener.value = event.currentTarget as HTMLElement;
  if (!retryKey.value) {
    candidates.value = eligible.value.slice(0, 1).map(slot => slot.id);
    scope.value = "question_set";
    error.value = "";
  }
  open.value = true;
}
function chooseScope(next: ExperimentValidationDraft["scope"]) {
  scope.value = next;
  if (next === "question_set") candidates.value = candidates.value.slice(0, 1);
}
function chooseCandidate(id: string, checked: boolean) {
  candidates.value = checked ? [...candidates.value, id] : candidates.value.filter(candidate => candidate !== id);
}
async function validate() {
  if (busy.value || unavailable.value || !props.repository.validateEvaluation) return;
  const maximumCost = cap.value.trim();
  if (!candidates.value.length || !validEvaluationCap(maximumCost)) {
    error.value = "Choose an eligible variant and enter a positive cost cap.";
    return;
  }
  busy.value = true;
  error.value = "";
  const key = retryKey.value || crypto.randomUUID();
  try {
    const run = await props.repository.validateEvaluation(props.session.id, {
      candidateIds: [...candidates.value], scope: scope.value, maximumCost,
    }, key, lifetime.signal);
    if (lifetime.signal.aborted) return;
    emit("queued", run);
    notice.value = "Validation requested. Open the saved evaluation to see its status.";
    retryKey.value = "";
    open.value = false;
  } catch (failure) {
    if (lifetime.signal.aborted) return;
    retryKey.value = failure instanceof WriteUnconfirmedError ? key : "";
    error.value = retryKey.value ? "Couldn’t confirm validation. Retry this request to recover its outcome." :
      failure instanceof Error ? failure.message : "Couldn’t queue validation.";
    unavailable.value = error.value === "Lab validation is unavailable in this deployment.";
  } finally { if (!lifetime.signal.aborted) busy.value = false; }
}
async function recommendations(change: ExperimentRecommendationChange) {
  if (busy.value || !props.repository.updateRecommendations) return;
  busy.value = true;
  notice.value = "";
  try {
    const result = await props.repository.updateRecommendations(props.session.id, change, lifetime.signal);
    if (!lifetime.signal.aborted) emit("updated", result);
  } catch {
    if (!lifetime.signal.aborted) notice.value = "Couldn’t save the recommendation change. Check the saved session.";
  } finally { if (!lifetime.signal.aborted) busy.value = false; }
}
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <AcornBox>
    <AcornStack>
      <AcornText size="sm"><p>Compare a variant on the original question or validate it on the original question set.</p></AcornText>
      <AcornText v-if="notice" role="status"><p>{{ notice }}</p></AcornText>
      <AcornText v-if="unavailable" role="status"><p>{{ error }}</p></AcornText>
      <div v-if="eligible.length && !unavailable">
        <AcornButton variant="primary" size="sm"><button type="button" :disabled="busy" @click="launch">Validate configuration</button></AcornButton>
      </div>
      <template v-if="session.auto && repository.updateRecommendations">
        <AcornHeading size="sm"><h2>Variant proposals</h2></AcornHeading>
        <AcornText v-if="session.auto.attempt" role="status" size="sm"><p>Recommendation status: {{ session.auto.attempt.status }}</p></AcornText>
        <template v-if="!pendingRecommendations && !hasOpenProposals && !eligible.length">
          <AcornTextArea size="sm"><textarea v-model="suggestions" rows="2" aria-label="Variant guidance (optional)" placeholder="What should improve?"></textarea></AcornTextArea>
          <div><AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy"
            @click="recommendations({ action: 'generate', feedback: suggestions })">Generate variants</button></AcornButton></div>
        </template>
        <AcornStack v-for="item in session.auto.proposals" :key="item.proposal.id">
          <AcornHeading size="sm"><h3>{{ item.proposal.title }}</h3></AcornHeading>
          <AcornText size="sm"><p>{{ item.proposal.hypothesis }}</p></AcornText>
          <div v-if="['recommended', 'edited'].includes(item.status)" class="experiment-run-actions">
            <AcornButton variant="secondary" size="sm"><button type="button" :disabled="busy" @click="recommendations({ action: 'approve', proposalId: item.proposal.id })">Approve variant</button></AcornButton>
            <AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="recommendations({ action: 'reject', proposalId: item.proposal.id })">Reject variant</button></AcornButton>
          </div>
        </AcornStack>
      </template>
    </AcornStack>
  </AcornBox>
  <Teleport v-if="opener" to="body">
    <AcornDialog :open="open" controlled :initial-focus-element="title" :final-focus-element="opener"
      @dialog-open-change="!$event.detail.open && !busy && (open = false)">
      <section data-acorn-dialog-content>
        <header>
          <AcornHeading size="sm"><h2 ref="title" data-acorn-dialog-title tabindex="-1">Validate configuration</h2></AcornHeading>
          <AcornButton data-acorn-modal-header-close variant="ghost" size="icon-sm">
            <button type="button" data-acorn-dialog-close :disabled="busy" aria-label="Close dialog">
              <AppIcon name="action.close" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
        </header>
        <div data-acorn-dialog-body>
          <AcornBox><AcornStack>
            <AcornText v-if="error" size="sm" role="alert"><p>{{ error }}</p></AcornText>
            <AcornForm layout="vertical"><form :id="formId" @submit.prevent="validate"><AcornStack>
              <AcornRadioGroup><fieldset :disabled="busy || !!retryKey || unavailable">
                <legend>Validation scope</legend>
                <div data-acorn-radio-options>
                  <AcornRadio><label><input :name="scopeName" type="radio" :checked="scope === 'question_set'" @change="chooseScope('question_set')">Original question set</label></AcornRadio>
                  <AcornRadio><label><input :name="scopeName" type="radio" :checked="scope === 'attempt'" @change="chooseScope('attempt')">Original question</label></AcornRadio>
                </div>
              </fieldset></AcornRadioGroup>
              <AcornRadioGroup v-if="scope === 'question_set'"><fieldset :disabled="busy || !!retryKey || unavailable">
                <legend>Variant</legend>
                <div data-acorn-radio-options>
                  <AcornRadio v-for="slot in eligible" :key="slot.id"><label><input :name="`${scopeName}-variant`" type="radio" :checked="candidates.includes(slot.id)"
                    @change="candidates = [slot.id]">{{ slot.name }}</label></AcornRadio>
                </div>
              </fieldset></AcornRadioGroup>
              <AcornStack v-else>
                <AcornText size="sm"><p>Choose up to two variants.</p></AcornText>
                <AcornCheckbox v-for="slot in eligible" :key="slot.id"><label><input type="checkbox" :checked="candidates.includes(slot.id)"
                  :disabled="busy || !!retryKey || unavailable || candidates.length >= 2 && !candidates.includes(slot.id)"
                  @change="chooseCandidate(slot.id, ($event.target as HTMLInputElement).checked)">{{ slot.name }}</label></AcornCheckbox>
              </AcornStack>
              <AcornInput><AcornFormField label="Maximum cost (USD) (required)"><input v-model="cap" inputmode="decimal" required maxlength="16" :disabled="busy || !!retryKey || unavailable"></AcornFormField></AcornInput>
            </AcornStack></form></AcornForm>
          </AcornStack></AcornBox>
        </div>
        <footer v-if="!unavailable" class="experiment-dialog-actions">
          <AcornButton variant="primary" size="sm"><button type="submit" :form="formId" :disabled="busy || !candidates.length">{{ retryKey ? 'Retry validation' : 'Queue validation' }}</button></AcornButton>
        </footer>
      </section>
    </AcornDialog>
  </Teleport>
</template>
