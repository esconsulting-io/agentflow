<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue';
import {
  AcornBox, AcornConfigurationForm, AcornForm, AcornFormField, AcornInput, AcornSelect, AcornStack, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import type { ConfigurationFormConfiguration, SelectChangeRequestDetail } from '@esconsulting-io/acorn-ui-vue';
import type { ArtifactTypeUpdateRequest as ArtifactTypeUpdateOptions } from '@es-agentflow/sdk';
import DrawerSaveViewport from '../../src/components/settings/DrawerSaveViewport.vue';
import SettingsSection from '../../src/components/settings/SettingsSection.vue';
import UnsavedChangesFooter from '../../src/components/settings/UnsavedChangesFooter.vue';
import type { ArtifactTypeRecord } from '../../src/lib/artifacts';
import { artifactEditChanges, artifactEditDraft, artifactEditMode, rendererByteLimit } from './artifact-edit-settings';

const props = defineProps<{ record: ArtifactTypeRecord; returnFocus: () => void }>();
const emit = defineEmits<{ save: [changes: ArtifactTypeUpdateOptions] }>();
const form = ref<HTMLFormElement | null>(null);
const formId = useId();
const draft = ref(artifactEditDraft(props.record));
const attempted = ref(false);
const mode = computed(() => artifactEditMode(props.record));
const update = computed(() => artifactEditChanges(props.record, draft.value));
const hasErrors = computed(() => Object.keys(update.value.errors).length > 0);
const dirty = computed(() => hasErrors.value || Object.keys(update.value.changes).length > 0);
const errors = computed(() => attempted.value ? update.value.errors : {});
const workspaceSettings = computed<ConfigurationFormConfiguration>(() => ({
  fields: [{ key: 'available', label: 'Available in this workspace', kind: 'boolean' }],
  values: { available: draft.value.available },
  defaults: { available: props.record.available },
}));
const agentSettings = computed<ConfigurationFormConfiguration>(() => ({
  fields: [{ key: 'supportsStreaming', label: 'Stream results', kind: 'boolean' }],
  values: { supportsStreaming: draft.value.supportsStreaming },
  defaults: { supportsStreaming: props.record.supports_streaming },
}));

function setDisplayMode(event: CustomEvent<SelectChangeRequestDetail>) {
  const { value } = event.detail;
  if (value === 'inline' || value === 'panel') draft.value.displayMode = value;
}

function clear() {
  draft.value = artifactEditDraft(props.record);
  attempted.value = false;
}

async function save() {
  if (!dirty.value) return;
  attempted.value = true;
  if (hasErrors.value) {
    await nextTick();
    form.value?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
    return;
  }
  emit('save', update.value.changes);
}

defineExpose({ hasChanges: () => dirty.value });
</script>

<template>
  <DrawerSaveViewport class="artifact-edit-viewport" label="Artifact settings">
    <AcornBox inset="md">
      <AcornForm layout="horizontal" control-size="md" class="artifact-settings-form">
        <form :id="formId" ref="form" novalidate aria-label="Edit artifact settings" @submit.prevent="save">
          <AcornStack gap="--acorn-space-lg">
            <SettingsSection title="Workspace settings" variant="card" :heading-level="3">
              <AcornConfigurationForm :configuration="workspaceSettings" mode="edit" layout="sectioned"
                @configuration-change="draft.available = $event.values.available === true" />
            </SettingsSection>

            <SettingsSection v-if="mode !== 'availability'" title="Artifact definition" variant="card" :heading-level="3">
              <div data-acorn-settings-rows>
                <AcornInput>
                  <AcornFormField label="Name" layout="vertical" :error-message="errors.label">
                    <input v-model="draft.label" placeholder="e.g. Quarterly brief" required maxlength="255"
                      :aria-invalid="Boolean(errors.label) || undefined">
                  </AcornFormField>
                </AcornInput>
                <AcornTextArea>
                  <AcornFormField label="Description" layout="vertical" :error-message="errors.description">
                    <textarea v-model="draft.description" placeholder="Summarize what this artifact shows." rows="3" required maxlength="1024"
                      :aria-invalid="Boolean(errors.description) || undefined" />
                  </AcornFormField>
                </AcornTextArea>
                <AcornFormField v-if="mode === 'tag'" label="Display mode">
                  <AcornSelect :value="draft.displayMode" @select-change-request="setDisplayMode">
                    <select data-acorn-select-control>
                      <option value="inline">Inline in chat</option>
                      <option value="panel">Side panel</option>
                    </select>
                  </AcornSelect>
                </AcornFormField>
              </div>
            </SettingsSection>

            <SettingsSection v-if="mode === 'tag'" title="Agent behavior" variant="card" :heading-level="3">
              <div data-acorn-settings-rows>
                <AcornConfigurationForm :configuration="agentSettings" mode="edit" layout="sectioned"
                  @configuration-change="draft.supportsStreaming = $event.values.supportsStreaming === true" />
                <AcornTextArea>
                  <AcornFormField label="Agent instructions" layout="vertical" :error-message="errors.body">
                    <textarea v-model="draft.body" placeholder="Tell the agent what to include and how to format it."
                      rows="6" maxlength="32000" spellcheck="false"
                      :aria-invalid="Boolean(errors.body) || undefined" />
                  </AcornFormField>
                </AcornTextArea>
              </div>
            </SettingsSection>

            <SettingsSection v-if="mode === 'mdx'" title="Renderer" variant="card" :heading-level="3">
              <div data-acorn-settings-rows>
                <AcornTextArea>
                  <AcornFormField label="MDX source" layout="vertical" :error-message="errors.renderer">
                    <textarea v-model="draft.renderer" placeholder="e.g. @surface summary catalog=basic" rows="6" :maxlength="rendererByteLimit" spellcheck="false"
                      :aria-invalid="Boolean(errors.renderer) || undefined" />
                  </AcornFormField>
                </AcornTextArea>
                <AcornTextArea>
                  <AcornFormField label="Example data" layout="vertical" help-text="Enter a JSON object with sample values for the renderer."
                    :error-message="errors.example">
                    <textarea v-model="draft.example" placeholder='{"/summary": "Confirm the renewal date."}' rows="4" spellcheck="false"
                      :aria-invalid="Boolean(errors.example) || undefined" />
                  </AcornFormField>
                </AcornTextArea>
              </div>
            </SettingsSection>
          </AcornStack>
        </form>
      </AcornForm>
    </AcornBox>
    <template #save-bar>
      <UnsavedChangesFooter placement="drawer" save-label="Save changes" clear-label="Reset to saved" :form="formId"
        :visible="dirty" :busy="false" :disabled="false" :clear-disabled="false" :return-focus="returnFocus" @clear="clear" />
    </template>
  </DrawerSaveViewport>
</template>

<style scoped>
.artifact-edit-viewport { block-size: 100%; }

.artifact-settings-form {
  --acorn-form-field-horizontal-columns: minmax(0, 1fr) fit-content(40%);
  --acorn-form-field-horizontal-control-start-margin: auto;
}

</style>
