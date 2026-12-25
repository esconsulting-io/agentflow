<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from "vue";
import { AcornForm, AcornFormField, AcornInput, AcornSelect, AcornStack, AcornTextArea } from "@es-agentflow/acorn-ui-vue";
import CreateDialog from "../../CreateDialog.vue";
import AgentIconField from "../AgentIconField.vue";
import { descriptionMax, descriptionValid, nameBounds, nameValid } from "../../../lib/agents/create";
import { replyModeChoices } from "../../../lib/agents/config";
import type { CreationIdentity } from "../../../lib/agents/create";

const props = defineProps<{
  open: boolean;
  identity?: CreationIdentity;
  editable: boolean;
  busy: boolean;
  showSubmit: boolean;
  recoveryFocus?: HTMLElement | null;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ close: []; create: []; change: [identity: CreationIdentity] }>();
const formId = useId();
const nameInput = ref<HTMLInputElement | null>(null);
const descriptionInput = ref<HTMLTextAreaElement | null>(null);
const submitted = ref(false);
const iconBusy = ref(false);
const name = computed(() => props.identity?.name ?? "");
const description = computed(() => props.identity?.description ?? "");
const nameError = computed(() => submitted.value && !nameValid(name.value) ? `Enter a name of ${nameBounds.min}–${nameBounds.max} characters.` : "");
const descriptionError = computed(() => {
  if (!submitted.value || descriptionValid(description.value)) return "";
  return description.value.trim() ? `Use ${descriptionMax} characters or fewer.` : "Enter a description.";
});
watch(() => props.open, open => { if (!open) submitted.value = false; });

function changeReplyMode(value: string | null) {
  const choice = replyModeChoices.find(item => item.value === value);
  if (props.identity && props.editable && choice) emit("change", { ...props.identity, replyMode: choice.value });
}
function change(field: "name" | "description", event: Event) {
  if (!props.identity || !props.editable) return;
  emit("change", { ...props.identity, [field]: (event.target as HTMLInputElement | HTMLTextAreaElement).value });
}

async function submit() {
  if (!props.editable || iconBusy.value) return;
  submitted.value = true;
  if (nameError.value || descriptionError.value) {
    await nextTick();
    (nameError.value ? nameInput.value : descriptionInput.value)?.focus();
    return;
  }
  emit("create");
}
</script>

<template>
  <CreateDialog body-scroll="content" :open="open" title="New agent" :form-id="formId" :submit-label="showSubmit ? 'Create agent' : undefined"
    :initial-focus="recoveryFocus ?? nameInput" :return-focus="returnFocus" :busy="busy || iconBusy" :submit-disabled="!editable || iconBusy" @close="emit('close')">
    <AcornStack>
      <AcornForm layout="vertical" control-size="md">
        <form :id="formId" novalidate @submit.prevent="submit">
          <AcornStack gap="--acorn-space-md">
            <AcornInput><AcornFormField label="Name" :error-message="nameError">
              <input ref="nameInput" name="name" placeholder="e.g. Weekly planner" required :value="name" :disabled="!editable" @input="change('name', $event)">
            </AcornFormField></AcornInput>
            <AcornTextArea><AcornFormField label="Description" :error-message="descriptionError">
              <textarea ref="descriptionInput" name="description" placeholder="Describe what this agent helps with." required rows="3" :value="description" :disabled="!editable" @input="change('description', $event)" />
            </AcornFormField></AcornTextArea>
            <AcornFormField label="Reply behavior">
              <AcornSelect controlled :value="identity?.replyMode ?? 'when_relevant'" :disabled="!editable" @select-change-request="changeReplyMode($event.detail.value)">
                <select data-acorn-select-control :disabled="!editable">
                  <option v-for="choice in replyModeChoices" :key="choice.value" :value="choice.value">{{ choice.label }}</option>
                </select>
              </AcornSelect>
            </AcornFormField>
            <AgentIconField v-if="open && identity && showSubmit" vertical :disabled="!editable"
              :value="{ icon: identity.icon ?? '', iconColor: identity.iconColor }"
              @busy="iconBusy = $event" @change="emit('change', { ...identity, ...$event })" />
          </AcornStack>
        </form>
      </AcornForm>
      <slot />
    </AcornStack>
  </CreateDialog>
</template>
