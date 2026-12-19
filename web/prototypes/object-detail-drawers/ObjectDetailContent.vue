<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  AcornConfigurationForm, AcornForm, AcornFormField, AcornInput, AcornSelect, AcornStack, AcornText, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import type { ConfigurationChangeDetail, ConfigurationFormConfiguration } from '@esconsulting-io/acorn-ui-vue';
import SettingsSection from '../../src/components/settings/SettingsSection.vue';
import { displayOptions } from './detail-edits';
import type { DetailEdits } from './detail-edits';
import type { DetailRecord, DetailRow } from './records';
import ObjectInformation from './ObjectInformation.vue';

const props = defineProps<{
  record: DetailRecord;
  editing: boolean;
  values: DetailEdits;
  settingsValues: DetailEdits;
  nameError: string;
  formId: string;
  single: boolean;
  skillDisplay: boolean;
}>();
const emit = defineEmits<{ change: [values: Partial<DetailEdits>]; save: [] }>();
const nameInput = ref<HTMLInputElement | null>(null);

function focusName() {
  nameInput.value?.focus();
}
defineExpose({ focusName });

function editControlId(key: string) {
  return props.editing ? props.formId + '-' + key : undefined;
}

const informationRows = computed<DetailRow[]>(() => {
  const { facts, tags, preview } = props.record;
  return [
    ...facts.map(fact => ({ ...fact, key: 'fact-' + fact.label })),
    ...(tags !== undefined ? [{ key: 'tags', label: 'Tags', value: tags, controlId: editControlId('tags') }] : []),
    ...(preview ? [{
      key: 'displayMode', label: 'Display mode',
      value: displayOptions.find(option => option.value === preview.display_mode)?.label ?? 'Panel',
      controlId: editControlId('displayMode'),
    }] : []),
  ];
});

const descriptionRow = computed<DetailRow>(() => ({
  key: 'description',
  label: 'Description',
  value: props.record.description,
  maxLines: 3,
  controlId: editControlId('description'),
}));

const rows = computed<DetailRow[]>(() => [
  { key: 'name', label: 'Name', value: props.record.name, controlId: editControlId('name') },
  descriptionRow.value,
  ...informationRows.value,
]);

const settingsConfiguration = computed<ConfigurationFormConfiguration>(() => {
  const values = { email: props.settingsValues.email === true, phone: props.settingsValues.phone === true };
  return {
    fields: [
      { key: 'email', kind: 'boolean', label: 'Email addresses' },
      { key: 'phone', kind: 'boolean', label: 'Phone numbers' },
    ],
    values,
    defaults: values,
  };
});

function changeSettings(event: ConfigurationChangeDetail) {
  if (props.editing) emit('change', { email: event.values.email === true, phone: event.values.phone === true });
}

function changeDisplayMode(value: string | null) {
  const option = displayOptions.find(option => option.value === value);
  if (option) emit('change', { displayMode: option.value });
}
</script>

<template>
  <AcornStack v-if="skillDisplay" gap="--acorn-space-md">
    <ObjectInformation :rows="[descriptionRow]" stacked />
    <hr class="skill-section-divider">
    <ObjectInformation :rows="informationRows" flush />
    <hr class="skill-section-divider">
    <slot />
  </AcornStack>
  <AcornStack v-else gap="--acorn-space-xl">
    <AcornForm layout="horizontal" control-size="md">
      <form :id="formId" novalidate @submit.prevent="emit('save')">
        <AcornStack gap="--acorn-space-xl">
          <component :is="single ? SettingsSection : 'div'" v-bind="single ? { title: 'Details', headingLevel: 3, variant: 'form' } : {}">
            <ObjectInformation :rows="rows">
              <template v-if="editing" #value="{ row }">
                <AcornInput v-if="row.key === 'name'">
                  <AcornFormField :label="row.label" label-visibility="visually-hidden" layout="vertical" :error-message="nameError" class="detail-control">
                    <input ref="nameInput" :id="row.controlId" :aria-labelledby="row.controlId + '-label'" name="name" type="text" maxlength="100" required :value="values.name"
                      @input="emit('change', { name: ($event.target as HTMLInputElement).value })">
                  </AcornFormField>
                </AcornInput>
                <AcornFormField v-else-if="row.key === 'description'" :label="row.label" label-visibility="visually-hidden" layout="vertical" class="detail-control">
                  <AcornTextArea>
                    <textarea :id="row.controlId" :aria-labelledby="row.controlId + '-label'" class="description-editor" name="description" :rows="row.maxLines" maxlength="1000" :value="values.description"
                      @input="emit('change', { description: ($event.target as HTMLTextAreaElement).value })"></textarea>
                  </AcornTextArea>
                </AcornFormField>
                <AcornInput v-else-if="row.key === 'tags'">
                  <AcornFormField :label="row.label" label-visibility="visually-hidden" layout="vertical" class="detail-control">
                    <input :id="row.controlId" :aria-labelledby="row.controlId + '-label'" name="tags" type="text" maxlength="200" :value="values.tags" :aria-describedby="formId + '-tags-help'"
                      @input="emit('change', { tags: ($event.target as HTMLInputElement).value })">
                  </AcornFormField>
                </AcornInput>
                <AcornFormField v-else-if="row.key === 'displayMode'" :label="row.label" label-visibility="visually-hidden" layout="vertical" class="detail-control">
                  <AcornSelect :value="values.displayMode" controlled @select-change-request="changeDisplayMode($event.detail.value)">
                    <select :id="row.controlId" :aria-labelledby="row.controlId + '-label'" name="displayMode" data-acorn-select-control>
                      <option v-for="option in displayOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                    </select>
                  </AcornSelect>
                </AcornFormField>
              </template>
              <template v-if="editing" #help="{ row }">
                <AcornText v-if="row.key === 'tags'" size="sm" tone="secondary"><span :id="formId + '-tags-help'">Separate tags with commas.</span></AcornText>
              </template>
            </ObjectInformation>
          </component>
          <SettingsSection v-if="record.settings" title="Settings" variant="form" description="Choose which contact details to flag." :heading-level="3">
            <AcornConfigurationForm :configuration="settingsConfiguration" :mode="editing ? 'edit' : 'display'"
              layout="sectioned" @configuration-change="changeSettings" />
          </SettingsSection>
        </AcornStack>
      </form>
    </AcornForm>
    <slot />
  </AcornStack>
</template>

<style scoped>
.detail-control { --acorn-form-field-row-gap: 0px; }

.skill-section-divider {
  inline-size: 100%;
  margin: 0;
  border: 0;

  border-block-start: 1px solid var(--acorn-app-border-color);
}

.description-editor {
  max-block-size: calc(3lh + 2 * var(--acorn-form-control-multiline-padding-block) + 2px);
  overflow-y: auto;
  resize: none;
}
</style>
