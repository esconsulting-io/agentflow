<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import type { ConversationTopicWrite } from "../../lib/responses/topics.ts";
import CreateDialog from "../CreateDialog.vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import TopicColorPicker from "./TopicColorPicker.vue";
import { reservedTopicId, type TopicDraft } from "../../lib/conversation-topics";

const props = defineProps<{ busy: boolean; error: string }>();
const draft = defineModel<TopicDraft | null>({ required: true });
const returnFocus = ref<HTMLElement | null>(null);
const emit = defineEmits<{ close: []; save: [topic: ConversationTopicWrite] }>();
const id = useId();
const nameInput = ref<HTMLInputElement | null>(null);
const keepEditingButton = ref<HTMLButtonElement | null>(null);
const confirmingDiscard = ref(false);
const discardReturnFocus = ref<HTMLElement | null>(null);
let initialColor = "";
const nameError = computed(() => {
  const name = draft.value?.name;
  if (name && !name.trim()) return "Enter a topic name.";
  if (name?.trim().toLowerCase() === reservedTopicId) return "Other is reserved. Choose a different name.";
});
const definitionError = computed(() => draft.value?.description && !draft.value.description.trim() ? "Enter a definition." : undefined);
const valid = computed(() => {
  const name = draft.value?.name.trim() ?? "";
  const definition = draft.value?.description.trim() ?? "";
  return name.length > 0 && name.length <= 80 && definition.length > 0 && definition.length <= 500 && !nameError.value;
});
function requestClose() {
  const current = draft.value;
  if (!current || props.busy || confirmingDiscard.value) return;
  if (!current.original && (current.name.trim() || current.description.trim() || current.color.toUpperCase() !== initialColor)) {
    discardReturnFocus.value = document.activeElement instanceof HTMLElement ? document.activeElement : nameInput.value;
    confirmingDiscard.value = true;
    return;
  }
  emit("close");
}
function focusDiscardAction(event: FocusEvent) {
  const confirmation = event.currentTarget;
  requestAnimationFrame(() => {
    if (confirmingDiscard.value && document.activeElement === confirmation) keepEditingButton.value?.focus({ preventScroll: true });
  });
}
async function decideDiscard(discard: boolean) {
  const current = draft.value;
  const origin = discardReturnFocus.value;
  confirmingDiscard.value = false;
  await nextTick();
  if (!current || draft.value !== current) return;
  if (!discard) {
    origin?.focus({ preventScroll: true });
    return;
  }
  emit("close");
  await nextTick();
  if (!draft.value && document.activeElement === document.body) current.returnFocus.focus({ preventScroll: true });
}
function change(values: Partial<TopicDraft>) {
  if (draft.value && !props.busy) draft.value = { ...draft.value, ...values };
}
function save(active = draft.value?.original?.active ?? true) {
  if (!draft.value || !valid.value || props.busy) return;
  emit("save", {
    name: draft.value.name.trim(), description: draft.value.description.trim(),
    color: draft.value.color.toUpperCase(), active,
  });
}
watch(() => Boolean(draft.value), async open => {
  confirmingDiscard.value = false;
  if (!open) return;
  returnFocus.value = draft.value?.returnFocus ?? null;
  initialColor = draft.value?.color.toUpperCase() ?? "";
  await nextTick();
  nameInput.value?.focus();
}, { flush: "post" });
</script>

<template>
  <Teleport to="body">
    <CreateDialog :open="Boolean(draft)" :title="draft?.original ? 'Edit topic' : 'Create topic'"
      :form-id="id" :submit-label="draft?.original ? 'Save topic' : 'Create topic'"
      :busy="busy" :submit-disabled="!valid" :initial-focus="nameInput" :return-focus="returnFocus" @close="requestClose">
      <AcornForm v-if="draft" layout="vertical">
        <form :id="id" aria-label="Topic details" novalidate @submit.prevent="save()">
          <AcornStack>
            <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
              <div data-acorn-inline-alert-message>
                <AcornText size="sm"><p>{{ error }}</p></AcornText>
                <AcornText v-if="error === 'Couldn’t save topic.'" size="sm"><p>Your changes are still here. Try saving again.</p></AcornText>
              </div>
            </AcornInlineAlert>
            <AcornInput>
              <AcornFormField label="Name (required)" :error-message="nameError">
                <input :id="`${id}-name`" ref="nameInput" :value="draft.name" placeholder="e.g. Billing questions" maxlength="80" required :disabled="busy"
                  @input="change({ name: ($event.target as HTMLInputElement).value })">
              </AcornFormField>
            </AcornInput>
            <AcornTextArea>
              <AcornFormField label="Definition (required)" help-text="Describe when this topic should be selected." :error-message="definitionError">
                <textarea :id="`${id}-definition`" :value="draft.description" placeholder="e.g. Questions about invoices, charges, or refunds." maxlength="500" rows="3" required :disabled="busy"
                  @input="change({ description: ($event.target as HTMLTextAreaElement).value })"></textarea>
              </AcornFormField>
            </AcornTextArea>
            <TopicColorPicker :id="`${id}-color`" :color="draft.color" :disabled="busy" @change="change({ color: $event })" />
            <AcornText v-if="draft.original" size="sm" tone="secondary"><p>Archiving preserves existing conversation labels.</p></AcornText>
          </AcornStack>
        </form>
      </AcornForm>
      <template v-if="draft?.original" #footer-actions>
        <AcornButton variant="ghost" size="sm">
          <button type="button" :disabled="busy || !valid" @click="save(!draft.original.active)">{{ draft.original.active ? "Archive topic" : "Restore topic" }}</button>
        </AcornButton>
      </template>
    </CreateDialog>
    <AcornConfirmationDialog :open="confirmingDiscard" :final-focus-element="discardReturnFocus" hide-header-close
      @confirmation-action="decideDiscard($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content @focus="focusDiscardAction">
        <header>
          <AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Discard new topic?</h2></AcornHeading>
        </header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText><p data-acorn-confirmation-dialog-message>Your unsaved topic details and color selection will be lost.</p></AcornText></AcornBox>
        </div>
        <footer>
          <AcornButton variant="secondary" size="sm">
            <button ref="keepEditingButton" type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button>
          </AcornButton>
          <AcornButton variant="destructive" size="sm">
            <button type="button" data-acorn-confirmation-dialog-confirm>Discard topic</button>
          </AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>
