<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from 'vue';
import {
  AcornCombobox, AcornDatePicker, type ComboboxValue, AcornBadge, AcornButton, AcornCard, AcornForm, AcornFormField, AcornHeading, AcornInformationList,
  AcornInlineAlert, AcornInput, AcornStack, AcornText, AcornTextArea, AcornTooltip,
} from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../components/AppIcon.vue';
import EmailRecipients from './EmailRecipients.vue';
import { splitRecipients, validRecipient } from './email-content';

import { displayWhen, inOrder, schedule, type Invitation, type ScheduledInvitation } from './invitation';
const props = defineProps<{
  draft: Invitation;
  saveInvitationDraft?: (changes: ScheduledInvitation, signal: AbortSignal) => Promise<void>;
  signal: AbortSignal;
}>();
const editor = ref<ScheduledInvitation>();
const zones = computed(() => {
  const zone = 'when' in props.draft ? 'UTC' : props.draft.timeZone;
  return [...new Set(['UTC', zone, ...Intl.supportedValuesOf('timeZone')])]
    .map(value => ({ value, label: value.replaceAll('_', ' ') }));
});
function selectZone(value: ComboboxValue) {
  if (editor.value) editor.value.timeZone = value && 'value' in value ? value.value : '';
}
const reversed = computed(() => {
  const when = editor.value;
  return when?.date && when.endDate && when.start && when.end && !inOrder(when);
});
const endpoints = [
  { label: 'Start', date: 'date', time: 'start' },
  { label: 'End', date: 'endDate', time: 'end' },
] as const;
function setDate(key: 'date' | 'endDate', day: string) {
  const draft = editor.value;
  if (!draft) return;
  if (key === 'date' && (!draft.endDate || draft.endDate === draft.date)) draft.endDate = day;
  draft[key] = day;
}
const revision = shallowRef<typeof props.saveInvitationDraft>();
const pending = ref('');
const busy = ref(false);
const error = ref('');
const first = ref<HTMLInputElement>();
const editButton = ref<HTMLButtonElement>();
const addresses = computed(() => [...new Set([...splitRecipients(editor.value?.recipients ?? ''), ...splitRecipients(pending.value)])]);
const invalid = computed(() => splitRecipients(editor.value?.recipients ?? '').some(address => !validRecipient(address)));
const ready = computed(() => editor.value?.title?.trim() && schedule.safeParse(editor.value).success &&
  addresses.value.length && addresses.value.every(validRecipient));
async function edit() {
  revision.value = props.saveInvitationDraft;
  const { title, recipients, agenda } = props.draft;
  const timing = 'when' in props.draft ? { date: '', endDate: '', start: '', end: '', timeZone: '' } : props.draft;
  editor.value = { ...timing, endDate: timing.endDate ?? timing.date, title: title || 'Meeting invitation', recipients, agenda };
  await nextTick();
  first.value?.focus();
}
function close() {
  editor.value = undefined;
  pending.value = '';
  error.value = '';
  void nextTick(() => editButton.value?.focus());
}
watch(() => props.saveInvitationDraft, save => { if (!save) close(); });
async function save() {
  if (!ready.value || !editor.value || !revision.value || busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    await revision.value({ ...editor.value, recipients: addresses.value.join(', ') }, props.signal);
    close();
  } catch {
    error.value = 'Couldn’t save the invitation. Your edits are still here. Check for a newer version before retrying.';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <AcornCard>
    <AcornStack v-if="!editor">
      <AcornStack direction="inline" class="identity">
        <AcornHeading size="lg"><h3>{{ draft.title || 'Meeting invitation' }}</h3></AcornHeading>
        <AcornBadge size="sm" tone="neutral">Draft</AcornBadge>
        <AcornTooltip v-if="saveInvitationDraft">
          <AcornButton variant="ghost" size="icon-sm">
            <button ref="editButton" type="button" aria-label="Edit draft" @click="edit"><AppIcon name="action.edit" data-acorn-button-icon="start" /></button>
          </AcornButton>
          <template #content>Edit draft</template>
        </AcornTooltip>
      </AcornStack>
      <AcornInformationList separators="none" density="compact" class="details">
        <dl>
          <div><dt>When</dt><dd class="when">{{ displayWhen(draft) }}</dd></div>
          <div><dt>To</dt><dd>{{ draft.recipients }}</dd></div>
          <div><dt>Agenda</dt><dd>{{ draft.agenda }}</dd></div>
        </dl>
      </AcornInformationList>
    </AcornStack>
    <AcornForm v-else layout="vertical" control-size="sm">
      <form @submit.prevent="save">
        <AcornStack>
          <AcornStack direction="inline" class="identity">
            <AcornBadge size="sm" tone="neutral">Draft</AcornBadge>
            <AcornButton variant="ghost" size="sm" class="cancel"><button type="button" :disabled="busy" @click="close">Cancel</button></AcornButton>
            <AcornButton variant="primary" size="sm" :loading="busy"><button type="submit" :disabled="!ready">Save</button></AcornButton>
          </AcornStack>
          <AcornInlineAlert v-if="error" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{ error }}</div></AcornInlineAlert>
          <AcornInput><AcornFormField label="Title (required)"><input ref="first" v-model="editor.title" required :disabled="busy" /></AcornFormField></AcornInput>
          <AcornText v-if="'when' in draft" size="sm" tone="secondary"><span>Original time · {{ draft.when }}</span></AcornText>
          <AcornStack class="schedule" :inert="busy">
            <AcornStack v-for="endpoint in endpoints" :key="endpoint.date" direction="inline" class="times">
              <AcornDatePicker :value="editor[endpoint.date] ? [editor[endpoint.date]] : []" :time-zone="editor.timeZone || 'UTC'"
                @acorn-date-picker-request="setDate(endpoint.date, $event.detail.value[0] ?? '')">
                <AcornInput><AcornFormField :label="endpoint.label + ' date (required)'"><input :name="endpoint.date" type="text" data-acorn-date-picker-input placeholder="YYYY-MM-DD" required /></AcornFormField></AcornInput>
                <button type="button" data-acorn-date-picker-trigger :aria-label="'Choose ' + endpoint.time + ' date'"></button>
              </AcornDatePicker>
              <AcornInput><AcornFormField :label="endpoint.label + ' time (required)'" width="full"><input v-model="editor[endpoint.time]" :name="endpoint.time" type="time" required /></AcornFormField></AcornInput>
            </AcornStack>
            <AcornCombobox :options="zones" search="local" :value="zones.find(zone => zone.value === editor?.timeZone) ?? null"
              @combobox-change-request="selectZone($event.detail.state.value)">
              <AcornFormField label="Time zone" width="full"><input aria-label="Time zone" data-acorn-combobox-input autocomplete="off" placeholder="Search time zones" /></AcornFormField>
            </AcornCombobox>
          </AcornStack>
          <div v-if="reversed" role="alert"><AcornText size="sm"><span>End time must be after start time.</span></AcornText></div>
          <AcornStack class="addresses" :inert="busy">
            <AcornText size="sm"><span>To</span></AcornText>
            <EmailRecipients v-model="editor.recipients" v-model:pending="pending" label="To" />
            <div v-if="invalid" role="alert"><AcornText size="sm"><span>Use an email address for each invitee.</span></AcornText></div>
          </AcornStack>
          <AcornTextArea><AcornFormField label="Agenda"><textarea v-model="editor.agenda" rows="4" :disabled="busy" /></AcornFormField></AcornTextArea>
        </AcornStack>
      </form>
    </AcornForm>
  </AcornCard>
</template>

<style scoped>
.identity { flex-wrap: nowrap; align-items: center; --acorn-stack-gap: var(--acorn-space-sm); }
.identity acorn-heading { flex: 1; overflow-wrap: anywhere; }
.cancel { margin-inline-start: auto; }
.addresses { --acorn-stack-gap: var(--acorn-space-xs); }
.details { --acorn-information-list-term-inline-size: 4rem; }
.schedule { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr)); }
.times { flex-wrap: wrap; --acorn-stack-gap: var(--acorn-space-sm); }
.times > acorn-date-picker { flex: 1.1 1 8.2rem; min-inline-size: 0; }
.times > acorn-input { flex: 1 1 7.5rem; min-inline-size: 0; }
.when { text-wrap: balance; }
dd { white-space: pre-line; overflow-wrap: anywhere; }
</style>
