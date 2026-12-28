<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from 'vue';
import type { ChatArtifactRendererContext } from '@es-agentflow/acorn-ui-agentflow';
import {
  AcornBadge, AcornButton, AcornCard, AcornDatePicker, AcornForm, AcornFormField, AcornHeading,
  AcornInformationList, AcornInlineAlert, AcornInput, AcornSelect, AcornStack, AcornText, AcornTextArea, AcornTooltip,
} from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../components/AppIcon.vue';

type Save = NonNullable<ChatArtifactRendererContext['saveWorkItemDraft']>;
type Draft = Parameters<Save>[0];
const props = defineProps<Pick<ChatArtifactRendererContext, 'headerStatus' | 'saveWorkItemDraft' | 'signal'> & { draft: Draft }>();
const revision = shallowRef<Save>();
const editor = ref<Draft>();
const first = ref<HTMLTextAreaElement>();
const editButton = ref<HTMLButtonElement>();
const busy = ref(false);
const failed = ref(false);
const priorities = [
  { value: 'high', label: 'High' },
  { value: 'medium', label: 'Medium' },
  { value: 'low', label: 'Low' },
];
const metadata = computed(() => {
  const { assignees, dueDate, relatedRecord, priority } = props.draft;
  return [
    { label: 'Assignees', value: assignees },
    { label: 'Due date', value: dueDate && new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' }).format(new Date(dueDate)) },
    { label: 'Priority', value: priorities.find(item => item.value === priority)?.label },
    { label: 'Record', value: relatedRecord },
  ].filter(item => item.value);
});
async function edit() {
  revision.value = props.saveWorkItemDraft;
  editor.value = { ...props.draft };
  await nextTick();
  first.value?.focus();
}
function close() {
  editor.value = undefined;
  revision.value = undefined;
  failed.value = false;
  void nextTick(() => editButton.value?.focus());
}
watch(() => props.saveWorkItemDraft, save => { if (!save) close(); });
async function save() {
  if (!editor.value?.subject.trim() || !revision.value || busy.value) return;
  busy.value = true;
  failed.value = false;
  try {
    await revision.value({ ...editor.value, subject: editor.value.subject.trim() }, props.signal);
    close();
  } catch {
    failed.value = true;
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <AcornCard>
    <AcornStack v-if="!editor">
      <header>
        <AcornHeading size="lg"><h3>{{ draft.subject }}</h3></AcornHeading>
        <Teleport :to="headerStatus" :disabled="!headerStatus">
          <AcornBadge size="sm" tone="neutral">Draft</AcornBadge>
        </Teleport>
        <AcornTooltip v-if="saveWorkItemDraft">
          <AcornButton variant="ghost" size="icon-sm">
            <button ref="editButton" type="button" aria-label="Edit draft" @click="edit"><AppIcon name="action.edit" data-acorn-button-icon="start" /></button>
          </AcornButton>
          <template #content>Edit draft</template>
        </AcornTooltip>
      </header>
      <AcornText v-if="draft.details"><p>{{ draft.details }}</p></AcornText>
      <AcornInformationList v-if="metadata.length" separators="none" density="compact" class="details">
        <dl>
          <div v-for="field in metadata" :key="field.label"><dt>{{ field.label }}</dt><dd>{{ field.value }}</dd></div>
        </dl>
      </AcornInformationList>
    </AcornStack>
    <AcornForm v-else layout="vertical" control-size="sm">
      <form @submit.prevent="save">
        <AcornStack>
          <header>
            <AcornBadge size="sm" tone="neutral">Draft</AcornBadge>
            <AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="close">Cancel</button></AcornButton>
            <AcornButton variant="primary" size="sm" :loading="busy"><button type="submit" :disabled="busy || !editor.subject.trim()">Save</button></AcornButton>
          </header>
          <AcornInlineAlert v-if="failed" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>Couldn’t save the task. Your edits are still here. Check for a newer version before retrying.</div></AcornInlineAlert>
          <AcornTextArea><AcornFormField label="Task name (required)"><textarea ref="first" v-model="editor.subject" rows="2" required :disabled="busy" class="subject" /></AcornFormField></AcornTextArea>
          <AcornTextArea><AcornFormField label="Description"><textarea v-model="editor.details" rows="4" :disabled="busy" /></AcornFormField></AcornTextArea>
          <div class="fields">
            <AcornInput><AcornFormField label="Assignees"><input v-model="editor.assignees" :disabled="busy" /></AcornFormField></AcornInput>
            <AcornDatePicker :inert="busy" :value="editor.dueDate ? [editor.dueDate] : []"
              @acorn-date-picker-request="editor.dueDate = $event.detail.value[0] ?? ''">
              <AcornInput><AcornFormField label="Due date"><input data-acorn-date-picker-input placeholder="YYYY-MM-DD" /></AcornFormField></AcornInput>
              <button type="button" data-acorn-date-picker-trigger aria-label="Choose due date"></button>
            </AcornDatePicker>
            <AcornFormField label="Priority" width="full">
              <AcornSelect :value="editor.priority" @select-change-request="editor.priority = $event.detail.value ?? ''">
                <select data-acorn-select-control :disabled="busy">
                  <option value="">None</option>
                  <option v-for="item in priorities" :key="item.value" :value="item.value">{{ item.label }}</option>
                </select>
              </AcornSelect>
            </AcornFormField>
            <AcornInput><AcornFormField label="Related record"><input v-model="editor.relatedRecord" :disabled="busy" /></AcornFormField></AcornInput>
          </div>
        </AcornStack>
      </form>
    </AcornForm>
  </AcornCard>
</template>

<style scoped>
header { display: flex; align-items: center; gap: var(--acorn-space-sm); }
header > :first-child { margin-inline-end: auto; min-width: 0; }
header > :not(:first-child) { flex: none; }
.fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr)); gap: var(--acorn-space-sm); }
.subject { field-sizing: content; max-block-size: 5lh; }
.details { --acorn-information-list-term-inline-size: 6rem; }
h3, p, dd { overflow-wrap: anywhere; }
p { white-space: pre-wrap; }
</style>
