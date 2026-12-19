<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import {
  AcornButton, AcornContentSection, AcornDisclosure, AcornForm, AcornFormField, AcornInlineAlert, AcornInput,
  AcornRadio, AcornRadioGroup, AcornStack, AcornTextArea,
} from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import CreateWorkspace from "../CreateWorkspace.vue";
import CreateChoiceLabel from "../CreateChoiceLabel.vue";
import CreateFormSections from "../CreateFormSections.vue";
import ExperimentSetupRuns from "./ExperimentSetupRuns.vue";
import { WriteUnconfirmedError } from "../../lib/agents/write-outcome";
import { experimentImprovementQuestion, experimentKinds, maxExperimentTitle } from "../../lib/experiments";
import type { ExperimentCandidate, ExperimentFollowUp, ExperimentKind, ExperimentSession, ExperimentsRepository, ExperimentSetupRun } from "../../lib/experiments";
import type { AgentRuntimeOverrides } from "../../lib/responses/agents.ts";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import type { AppIconName } from "../../lib/icons";

const props = defineProps<{ repository: ExperimentsRepository; responseSeed?: AgentLabSeedRequest }>();
const emit = defineEmits<{ close: []; created: [session: ExperimentSession, followUp: ExperimentFollowUp | null] }>();
const kindIcons = {
  agents: "experiment.compare-agents",
  configurations: "experiment.compare-configurations",
  consistency: "experiment.test-consistency",
} satisfies Record<ExperimentKind, AppIconName>;
const followUpChoices = [
  { id: "assisted", label: "Have Lab suggest settings", description: "Describe what you want to improve, then review Lab’s suggestions.", icon: "page.experiments" },
  { id: "manual", label: "Choose settings myself", description: "Set up a comparison run for the same agent.", icon: "experiment.compare-configurations" },
] as const;
const canSuggest = Boolean(props.repository.updateRecommendations);
const followUpMode = ref<ExperimentFollowUp["mode"]>(canSuggest ? "assisted" : "manual");
const goal = ref("");
const context = ref("");
const title = ref(""), kind = ref<ExperimentKind>("agents"), selected = ref<string | null>(null);
const draftRuns = ref<ExperimentSetupRun[] | null>(null);
const workspace = ref<InstanceType<typeof CreateWorkspace> | null>(null);
const candidates = ref<ExperimentCandidate[]>([]);
const preview = ref<{ prompt: string; response: string } | null>(null);
const answerOpen = ref(false);
const answerExcerpt = computed(() => {
  const answer = preview.value?.response.trim() ?? "";
  const lines = answer.split(/\r\n?|\n/, 4);
  if (lines.length <= 3 && [...answer].length <= 180) return null;
  const characters = [...lines.slice(0, 3).join(" ").replace(/\s+/gu, " ")];
  return characters.slice(0, 180).join("").trimEnd().replace(/[.…]+$/u, "") + "…";
});
const state = ref<"loading" | "ready" | "error" | "saving" | "unconfirmed" | "checking">("loading");
const message = ref("");
const lifetime = new AbortController();
const seed = props.responseSeed;
const followUp = computed<ExperimentFollowUp | null>(() => {
  if (followUpMode.value === "manual") return { mode: "manual" };
  if (followUpMode.value === "assisted" && goal.value.trim()) return { mode: "assisted", goal: goal.value.trim(), context: context.value.trim() };
  return null;
});
const available = computed(() => candidates.value.filter(candidate => candidate.available && (!seed || candidate.agentId === seed.source_agent_id)));
const readyToCreate = computed(() => state.value === "ready" &&
  (seed ? Boolean(selected.value && followUp.value) : Boolean(draftRuns.value?.length)));
const busy = computed(() => state.value === "saving" || state.value === "checking");
let acceptedId: string | null = null;
let initialRuns: ExperimentSetupRun[] = [];
let pendingOverrides: Map<string, AgentRuntimeOverrides | null> | null = null;

async function saveInitialRunSettings(session: ExperimentSession) {
  if (!initialRuns.some(run => run.overrides !== undefined)) return session;
  if (!pendingOverrides) {
    if (session.slots.length !== initialRuns.length || session.slots.some((slot, index) =>
      slot.agentId !== initialRuns[index].candidate.agentId || slot.parentId !== initialRuns[index].candidate.parentId)) {
      throw new Error("The saved runs could not be matched to their settings.");
    }
    pendingOverrides = new Map(session.slots.flatMap((slot, index) => {
      const overrides = initialRuns[index].overrides;
      return overrides === undefined ? [] : [[slot.id, overrides]];
    }));
  }
  for (const [slotId, overrides] of pendingOverrides) {
    session = await props.repository.updateSlot(session.id, { action: "configure", slotId, overrides }, lifetime.signal);
    pendingOverrides.delete(slotId);
  }
  return session;
}

async function load() {
  state.value = "loading";
  message.value = "";
  try {
    if (seed && !props.repository.getSeed) throw new Error();
    const [catalog, source] = await Promise.all([
      props.repository.listCandidates(lifetime.signal),
      seed && props.repository.getSeed ? props.repository.getSeed(seed, lifetime.signal) : Promise.resolve(null),
    ]);
    lifetime.signal.throwIfAborted();
    candidates.value = catalog;
    preview.value = source;
    selected.value = available.value[0]?.id ?? null;
    state.value = "ready";
  } catch {
    if (lifetime.signal.aborted) return;
    state.value = "error";
    message.value = seed ? "Couldn’t load the saved answer or its agent. Try loading them again." : "Couldn’t load candidates.";
  }
}
async function create() {
  if (!readyToCreate.value) return;
  state.value = "saving";
  message.value = "";
  try {
    initialRuns = draftRuns.value ?? [];
    const candidateIds = seed
      ? Array.from({ length: followUpMode.value === "manual" ? 2 : 1 }, () => selected.value!)
      : initialRuns.map(run => run.candidate.id);
    const session = await props.repository.createExperiment({
      title: title.value, kind: seed && followUpMode.value === "manual" ? "configurations" : kind.value, candidateIds,
      ...(seed ? { seed } : {}),
    }, lifetime.signal);
    acceptedId = session.id;
    const saved = await saveInitialRunSettings(session);
    if (!lifetime.signal.aborted) emit("created", saved, followUp.value);
  } catch (error) {
    if (lifetime.signal.aborted) return;
    if (error instanceof WriteUnconfirmedError && typeof error.observed === "string") acceptedId ??= error.observed;
    state.value = acceptedId || error instanceof WriteUnconfirmedError ? "unconfirmed" : "ready";
    message.value = acceptedId ? "The experiment was created. Retry to finish checking and saving its run settings."
      : state.value === "unconfirmed" ? "Couldn’t confirm that the experiment was created. Check saved experiments before trying again."
      : "Couldn’t create the experiment. Review the setup and try again.";
  }
}
async function recover() {
  state.value = "checking";
  try {
    if (acceptedId) {
      const session = await props.repository.getExperiment(acceptedId, lifetime.signal);
      const saved = await saveInitialRunSettings(session);
      if (!lifetime.signal.aborted) emit("created", saved, followUp.value);
      return;
    }
    await props.repository.listExperiments(lifetime.signal);
    message.value = "The new experiment couldn’t be identified. Close setup to review your saved experiments.";
  } catch {
    message.value = acceptedId ? "Couldn’t finish saving the run settings. Try again." : "Couldn’t check saved experiments. Try checking again.";
  } finally {
    if (!lifetime.signal.aborted) state.value = "unconfirmed";
  }
}
onMounted(() => { workspace.value?.focusHeading(); void load(); });
onBeforeUnmount(() => lifetime.abort());
defineExpose({ focusHeading: () => workspace.value?.focusHeading() });
holdStartupWhile(() => state.value === "loading");
</script>

<template>
  <CreateWorkspace ref="workspace" title="New experiment"
    :form-title="seed ? 'Create experiment from this answer' : 'Create New Experiment'"
    heading-id="experiment-setup-title" dismiss-label="Close setup" @close="!busy && emit('close')">
    <LoadingStatus v-if="state === 'loading'" message="Loading candidates…" />
    <AcornInlineAlert v-if="message" tone="warning" announcement="assertive">
      <div data-acorn-inline-alert-message><p>{{ message }}</p></div>
      <div v-if="state === 'error' || state === 'unconfirmed'" data-acorn-inline-alert-actions>
        <AcornButton variant="secondary" size="sm"><button v-if="state === 'error'" type="button" @click="load">Retry</button><button v-else type="button" @click="recover">{{ acceptedId ? 'Retry setup' : 'Check saved experiments' }}</button></AcornButton>
      </div>
    </AcornInlineAlert>
    <AcornText v-if="state === 'ready' && !available.length"><p>No candidates are available for this experiment.</p></AcornText>
    <AcornForm v-if="available.length" layout="vertical" control-size="md"><form id="experiment-setup-form" aria-labelledby="experiment-setup-title-form" @submit.prevent="create">
      <CreateFormSections>
      <AcornStack gap="--acorn-space-md">
        <AcornRadioGroup v-if="!seed" appearance="tiles" orientation="horizontal">
          <fieldset :disabled="state !== 'ready'">
            <legend>Experiment type</legend>
            <div data-acorn-radio-options>
              <AcornRadio v-for="option in experimentKinds" :key="option.id">
                <label>
                  <input v-model="kind" type="radio" name="experiment-kind" :value="option.id"
                    :aria-labelledby="`experiment-kind-${option.id}-label`" :aria-describedby="`experiment-kind-${option.id}-help`">
                  <AppIcon :name="kindIcons[option.id]" data-acorn-radio-icon />
                  <span>
                    <CreateChoiceLabel :id="`experiment-kind-${option.id}-label`">{{ option.label }}</CreateChoiceLabel>
                    <span :id="`experiment-kind-${option.id}-help`" data-radio-description>{{ option.description }}</span>
                  </span>
                </label>
              </AcornRadio>
            </div>
          </fieldset>
        </AcornRadioGroup>
        <template v-else>
          <AcornRadioGroup appearance="tiles" orientation="horizontal">
            <fieldset data-acorn-fieldset :disabled="state !== 'ready'">
              <legend>How would you like to improve this response?</legend>
              <div data-acorn-radio-options>
                <AcornRadio v-for="option in followUpChoices" v-show="option.id !== 'assisted' || canSuggest" :key="option.id">
                  <label>
                    <input v-model="followUpMode" type="radio" name="experiment-follow-up" :value="option.id"
                      :aria-labelledby="`experiment-follow-up-${option.id}-label`" :aria-describedby="`experiment-follow-up-${option.id}-help`">
                    <AppIcon :name="option.icon" data-acorn-radio-icon />
                    <span>
                      <CreateChoiceLabel :id="`experiment-follow-up-${option.id}-label`">{{ option.label }}</CreateChoiceLabel>
                      <span :id="`experiment-follow-up-${option.id}-help`" data-radio-description>{{ option.description }}</span>
                    </span>
                  </label>
                </AcornRadio>
              </div>
            </fieldset>
          </AcornRadioGroup>
          <template v-if="followUpMode === 'assisted'">
            <AcornTextArea><AcornFormField :label="experimentImprovementQuestion">
              <textarea v-model="goal" rows="3" maxlength="1000" placeholder="For example, cite a source for each claim." required :disabled="state !== 'ready'"></textarea>
            </AcornFormField></AcornTextArea>
            <AcornTextArea><AcornFormField label="Additional context (optional)">
              <textarea v-model="context" rows="2" maxlength="2000" placeholder="For example, use the latest policy." :disabled="state !== 'ready'"></textarea>
            </AcornFormField></AcornTextArea>
          </template>
        </template>
        <AcornInput><AcornFormField label="Name (optional)">
          <input id="experiment-title" v-model="title" :maxlength="maxExperimentTitle" :disabled="state !== 'ready'">
        </AcornFormField></AcornInput>
      </AcornStack>
      <ExperimentSetupRuns v-if="!seed" :kind="kind" :candidates="available" :repository="repository"
        :disabled="state !== 'ready'" @change="draftRuns = $event" />
      </CreateFormSections>
    </form></AcornForm>
    <template v-if="preview" #preview>
      <section aria-labelledby="experiment-conversation-title">
        <AcornStack gap="--acorn-space-lg">
          <AcornStack gap="--acorn-space-xs">
            <AcornHeading size="lg"><h2 id="experiment-conversation-title">Conversation preview</h2></AcornHeading>
            <AcornText v-if="available[0]" tone="secondary"><p>{{ available[0].name }}</p></AcornText>
          </AcornStack>
          <AcornContentSection>
            <AcornHeading slot="heading" size="lg"><h3>Prompt</h3></AcornHeading>
            <AcornText><p class="lab-message-content">{{ preview.prompt }}</p></AcornText>
          </AcornContentSection>
          <AcornContentSection>
            <AcornHeading slot="heading" size="lg"><h3>Saved answer</h3></AcornHeading>
            <AcornStack v-if="answerExcerpt" gap="--acorn-space-xs">
              <AcornText v-if="!answerOpen" :max-lines="3"><p class="lab-message-content">{{ answerExcerpt }}</p></AcornText>
              <AcornDisclosure label="Read full answer" size="sm" content-alignment="edge"
                :open="answerOpen" @disclosure-toggle="answerOpen = $event.detail.open">
                <AcornText><p class="lab-message-content">{{ preview.response }}</p></AcornText>
              </AcornDisclosure>
            </AcornStack>
            <AcornText v-else><p class="lab-message-content">{{ preview.response }}</p></AcornText>
          </AcornContentSection>
        </AcornStack>
      </section>
    </template>
    <template #actions>
      <AcornButton v-if="available.length" slot="footer" variant="primary">
        <button type="submit" form="experiment-setup-form" :disabled="!readyToCreate">{{ state === 'saving' ? 'Creating…' : 'Create experiment' }}</button>
      </AcornButton>
    </template>
  </CreateWorkspace>
</template>
