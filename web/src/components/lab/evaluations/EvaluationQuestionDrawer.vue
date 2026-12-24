<script setup lang="ts">
import EvaluationQuestion from "./EvaluationQuestion.vue";
import { questionLabel } from "./evaluation-format";
import { computed, nextTick, ref, shallowRef, useId, watch } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornContentSection, AcornForm, AcornFormField,
  AcornInlineAlert, AcornMenu, AcornMenuItem, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import CollectionDetailDrawer from "../../CollectionDetailDrawer.vue";
import DrawerCompanionPanel from "../../DrawerCompanionPanel.vue";
import DrawerRegion from "../../DrawerRegion.vue";
import DrawerSaveViewport from "../../settings/DrawerSaveViewport.vue";
import SettingsSection from "../../settings/SettingsSection.vue";
import UnsavedChangesFooter from "../../settings/UnsavedChangesFooter.vue";
import ItemDetailInformation from "../../item-detail/ItemDetailInformation.vue";
import EvaluationEnvironmentPicker from "./EvaluationEnvironmentPicker.vue";
import EvaluationToolBehavior from "./EvaluationToolBehavior.vue";
import type { CaseInput, QuestionSetRepository, Turn } from "../../../lib/evaluations/contracts";
import { settleToolsFocus, toolsActiveElement } from "../../../lib/tools-focus";

const props = defineProps<{
  question: CaseInput | null;
  questionIndex: number;
  turnIndex: number;
  saved: boolean;
  editable: boolean;
  locked: boolean;
  removable: boolean;
  repository: QuestionSetRepository;
  agentId?: string;
  environments: { value: string; label: string }[];
  sharedEnvironment: string | null;
  environmentLoading: boolean;
  environmentFailed: boolean;
  retryEnvironments: () => Promise<void>;
  returnFocus: HTMLElement | null;
  individualSave: boolean;
  dirty: boolean;
  saveEnabled: boolean;
  toolsPending: boolean;
  busy: boolean;
  saveError: string;
  saveNotice: string;
  saveRecovery?: "check" | "conflict";
}>();
const emit = defineEmits<{
  close: [];
  save: [];
  clear: [];
  recover: [];
  remove: [];
  turn: [field: "question" | "expected_answer", value: string];
  environment: [value: string | null];
  tools: [question: CaseInput];
  invalid: [value: boolean];
}>();
const heading = ref<HTMLHeadingElement | null>(null);
const recoveryAction = ref<HTMLButtonElement | null>(null);
watch(() => props.saveRecovery, async phase => {
  if (!phase) return;
  await nextTick();
  recoveryAction.value?.focus();
});
const behavior = ref<InstanceType<typeof EvaluationToolBehavior> | null>(null);
const mockTarget = ref<HTMLElement | null>(null);
const mockTitle = ref<string | null>(null);
const mockOpener = ref<HTMLElement | null>(null);
const selected = computed<Turn | undefined>(() => props.question?.turns[props.turnIndex]);
const title = computed(() => props.turnIndex
  ? `Follow-up ${props.turnIndex} for question ${props.questionIndex + 1}`
  : `Question ${props.questionIndex + 1}`);

function showMock(tool: string | null, opener?: HTMLElement) {
  mockTitle.value = tool;
  if (tool) mockOpener.value = opener ?? null;
}
function clearDraft() {
  behavior.value?.resetToolNames();
  emit("clear");
}
const confirmation = ref<"discard-mock" | "remove-question" | null>(null);
const confirmationFocus = shallowRef<HTMLElement | null>(null);
const mockDismissOrigin = shallowRef<HTMLElement | null>(null);
const moreActions = ref<HTMLButtonElement | null>(null);
const removeReason = useId();
const removeSavedQuestion = computed(() => props.editable && props.removable && props.saved && !props.turnIndex);
const confirmationTitle = computed(() => confirmation.value === "discard-mock" ? "Discard mock response changes?" : "Remove question?");
const confirmationMessage = computed(() => {
  if (confirmation.value === "discard-mock") return `Discard your unapplied changes to the ${mockTitle.value} mock response?`;
  const question = questionLabel(selected.value).trim() || title.value;
  return `Remove “${question}” and its follow-ups when you save the question set? Saved runs keep their recorded questions. Any unsaved edits to this question will be discarded.`;
});

function requestMockClose() {
  if (props.busy || confirmation.value) return;
  if (behavior.value?.hasDraftChanges()) {
    mockDismissOrigin.value = toolsActiveElement();
    confirmationFocus.value = behavior.value.mockInput;
    confirmation.value = "discard-mock";
  } else behavior.value?.closeDraft();
}

function requestRemoveQuestion() {
  if (props.locked || mockTitle.value !== null) return;
  confirmationFocus.value = moreActions.value;
  confirmation.value = "remove-question";
}

async function decideConfirmation(accepted: boolean) {
  const action = confirmation.value;
  if (action === "discard-mock" && accepted) confirmationFocus.value = mockOpener.value;
  confirmation.value = null;
  if (action === "discard-mock") {
    const target = confirmationFocus.value;
    const dialogAction = toolsActiveElement();
    if (accepted) behavior.value?.closeDraft();
    await nextTick();
    const drawer = heading.value?.closest("[data-acorn-drawer-content]");
    const active = toolsActiveElement();
    await settleToolsFocus(target, true, () => !confirmation.value && (mockTitle.value === null) === accepted,
      [dialogAction, mockDismissOrigin.value, heading.value, drawer?.contains(active) ? active : null]);
  }
  if (accepted && action === "remove-question" && removeSavedQuestion.value && !props.locked) emit("remove");
}
</script>

<template>
  <CollectionDetailDrawer v-if="question && selected" :label="title" dismiss-label="Close question settings" size="lg"
    :body-scroll="editable && individualSave ? 'content' : 'drawer'" :initial-focus="heading" :return-focus="returnFocus"
    :companion-open="mockTitle !== null" companion-label="Mock response" header-dismisses-companion
    :close-on-outside-pointer="false" :dismiss-disabled="busy || confirmation !== null"
    :data-has-nested="confirmation ? '' : undefined" @close="emit('close')" @close-companion="requestMockClose">
    <template #heading>
      <AcornHeading size="sm"><h2 ref="heading" tabindex="-1" data-acorn-drawer-title>{{ title }}</h2></AcornHeading>
    </template>
    <template v-if="removeSavedQuestion" #actions>
      <AcornMenu label="Question actions" placement="bottom-end" @menu-select="requestRemoveQuestion">
        <AcornButton variant="ghost" size="sm">
          <button ref="moreActions" type="button" data-acorn-menu-trigger aria-label="More question actions">
            <AppIcon name="action.more" data-acorn-button-icon="start" />
          </button>
        </AcornButton>
        <div data-acorn-menu-content hidden>
          <AcornMenuItem value="remove" destructive :disabled="locked || mockTitle !== null"
            :aria-describedby="locked || mockTitle !== null ? removeReason : undefined">
            <AppIcon name="action.remove" />
            <span data-acorn-row-copy>
              <span data-acorn-row-label>Remove question</span>
              <span v-if="locked || mockTitle !== null" :id="removeReason" data-acorn-row-reason>
                {{ mockTitle !== null ? 'Finish editing the mock response first.' : 'Resolve the current save before removing this question.' }}
              </span>
            </span>
          </AcornMenuItem>
        </div>
      </AcornMenu>
    </template>
    <DrawerSaveViewport :floating="editable && individualSave" label="Question settings content">
      <DrawerRegion>
        <AcornStack>
          <AcornInlineAlert v-if="saveError" :tone="saveRecovery ? 'warning' : 'critical'" announcement="polite">
            <div data-acorn-inline-alert-message><p>{{ saveError }}</p></div>
            <div v-if="saveRecovery" data-acorn-inline-alert-actions>
              <AcornButton size="sm" variant="secondary">
                <button ref="recoveryAction" type="button" :disabled="busy" @click="emit('recover')">
                  {{ saveRecovery === "check" ? "Check saved question" : "Reload question set" }}
                </button>
              </AcornButton>
            </div>
          </AcornInlineAlert>
          <AcornContentSection v-if="saveNotice" body-surface="plain">
            <AcornText role="status" size="sm"><p>{{ saveNotice }}</p></AcornText>
          </AcornContentSection>
          <AcornContentSection v-if="selected.reviewed_turn_count" body-surface="plain">
            <dl><EvaluationQuestion :question="question" /></dl>
          </AcornContentSection>
          <AcornContentSection v-else-if="editable" body-surface="plain">
            <AcornForm layout="vertical" control-size="md">
              <form @submit.prevent>
                <AcornStack>
                  <SettingsSection title="Question and answer" variant="form" :heading-level="3">
                    <AcornTextArea><AcornFormField label="Question (required)"
                      :error-message="individualSave && dirty && !selected.question.trim() ? 'Enter a question.' : undefined">
                      <textarea rows="3" placeholder="e.g. Where is the onboarding checklist?" :value="selected.question" required :readonly="locked"
                        @input="emit('turn', 'question', ($event.target as HTMLTextAreaElement).value)"></textarea>
                    </AcornFormField></AcornTextArea>
                    <AcornTextArea><AcornFormField label="Expected answer (required)"
                      :error-message="individualSave && dirty && !selected.expected_answer.trim() ? 'Enter an expected answer.' : undefined">
                      <textarea rows="3" placeholder="e.g. It’s in the employee handbook." :value="selected.expected_answer" required :readonly="locked"
                        @input="emit('turn', 'expected_answer', ($event.target as HTMLTextAreaElement).value)"></textarea>
                    </AcornFormField></AcornTextArea>
                  </SettingsSection>
                  <SettingsSection title="Evaluation environment" variant="form" :heading-level="3">
                    <EvaluationEnvironmentPicker label="Environment" :model-value="question.eval_environment ?? ''"
                      :help-text="question.turns.length > 1 ? 'Applies to every turn in this question.' : undefined"
                      :choices="environments" :disabled="locked" :loading="environmentLoading" :failed="environmentFailed"
                      :retry="retryEnvironments" @update:model-value="emit('environment', $event || null)" />
                  </SettingsSection>
                  <EvaluationToolBehavior ref="behavior" :repository="repository" :question="question" :number="questionIndex + 1"
                    :turn-index="turnIndex" editable :busy="locked" :agent-id="agentId"
                    split-mocks :mock-target="mockTarget" @update="emit('tools', $event)" @invalid="emit('invalid', $event)" @mock="showMock" />
                  <AcornButton v-if="removable && !removeSavedQuestion" variant="ghost" size="sm">
                    <button type="button" :disabled="locked || mockTitle !== null" @click="emit('remove')">
                      {{ turnIndex ? "Remove follow-up" : "Remove question" }}
                    </button>
                  </AcornButton>
                </AcornStack>
              </form>
            </AcornForm>
          </AcornContentSection>
          <template v-else>
            <SettingsSection title="Question and answer" variant="form" :heading-level="3">
              <ItemDetailInformation class="question-detail-values" :rows="[
                { key: 'question', label: 'Question', value: selected.question },
                { key: 'answer', label: 'Expected answer', value: selected.expected_answer },
              ]" stacked flush />
            </SettingsSection>
            <SettingsSection title="Evaluation environment" variant="form" :heading-level="3">
              <AcornText size="md"><p>{{ question.eval_environment ?? sharedEnvironment ?? "No environment" }}</p></AcornText>
            </SettingsSection>
            <EvaluationToolBehavior ref="behavior" :repository="repository" :question="question" :number="questionIndex + 1"
              :turn-index="turnIndex" :editable="false" :busy="false" split-mocks :mock-target="mockTarget" @mock="showMock" />
          </template>
        </AcornStack>
      </DrawerRegion>
      <template #save-bar>
        <UnsavedChangesFooter v-if="editable && individualSave" placement="drawer"
          :visible="dirty || busy || Boolean(saveRecovery)" :busy="busy" :return-focus="heading"
          :disabled="!saveEnabled || mockTitle !== null" :clear-disabled="locked || toolsPending"
          :save-reason="mockTitle ? 'Finish editing the mock response first.' : toolsPending ? 'Wait for the mock response to load.' : saveRecovery
            ? 'Check the saved question before saving again.' : undefined"
          save-label="Save question" @save="emit('save')" @clear="clearDraft" />
      </template>
    </DrawerSaveViewport>
    <template #companion="{ compact }">
      <DrawerCompanionPanel id="question-mock-response" :open="mockTitle !== null" :compact="compact"
        title="Mock response" :subject="mockTitle ?? undefined" :return-focus="() => mockOpener" @close="requestMockClose">
        <DrawerRegion>
          <AcornStack>
            <AcornContentSection body-surface="plain">
              <AcornForm v-if="editable" layout="vertical" control-size="md">
                <form ref="mockTarget" @submit.prevent></form>
              </AcornForm>
              <div v-else ref="mockTarget"></div>
            </AcornContentSection>
          </AcornStack>
        </DrawerRegion>
      </DrawerCompanionPanel>
    </template>
  </CollectionDetailDrawer>
  <Teleport to="body">
    <AcornConfirmationDialog :open="confirmation !== null" :final-focus-element="confirmationFocus"
      @confirmation-action="decideConfirmation($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ confirmationTitle }}</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText size="sm"><p class="question-confirmation-message" data-acorn-confirmation-dialog-message>{{ confirmationMessage }}</p></AcornText></AcornBox>
        </div>
        <footer>
          <AcornButton variant="secondary" size="sm">
            <button type="button" data-acorn-confirmation-dialog-cancel>{{ confirmation === "discard-mock" ? "Keep editing" : "Keep question" }}</button>
          </AcornButton>
          <AcornButton variant="destructive" size="sm">
            <button type="button" data-acorn-confirmation-dialog-confirm>{{ confirmation === "discard-mock" ? "Discard changes" : "Remove question" }}</button>
          </AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>

<style scoped>
.question-confirmation-message, .question-detail-values { overflow-wrap: anywhere; }
</style>
