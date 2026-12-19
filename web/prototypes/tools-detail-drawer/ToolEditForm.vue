<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue';
import {
  AcornBox, AcornConfigurationForm, AcornForm, AcornFormField,
  AcornInput, AcornSelect, AcornStack, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import type { ConfigurationChangeDetail, ConfigurationFormConfiguration, SelectChangeRequestDetail } from '@esconsulting-io/acorn-ui-vue';
import ModelPickerField from '../../src/components/ModelPickerField.vue';
import DrawerSaveViewport from '../../src/components/settings/DrawerSaveViewport.vue';
import SettingsSection from '../../src/components/settings/SettingsSection.vue';
import UnsavedChangesFooter from '../../src/components/settings/UnsavedChangesFooter.vue';
import {
  applyToolDraft, argumentLabel, previewToolDraft, toolDefinitionHint, toolEditCapabilities, toolIcons, toolSourceLabels,
} from './tool-edit-settings';
import type { LockableArgument, PreviewTool } from './tool-edit-settings';

const props = defineProps<{ tool: PreviewTool; otherApiNames: readonly string[]; returnFocus: () => void }>();
const emit = defineEmits<{ save: [tool: PreviewTool] }>();
const capability = computed(() => toolEditCapabilities(props.tool));
const draft = ref(previewToolDraft(props.tool));
const id = useId();
const attempted = ref(false);
const source = computed(() => props.tool.toolInfo && toolSourceLabels[props.tool.toolInfo.source]);
const workspaceFields: ConfigurationFormConfiguration['fields'] = [
  { key: 'enabled', label: 'Available in this workspace', kind: 'boolean' },
  { key: 'requiresApproval', label: 'Require approval', kind: 'boolean' },
];
const workspaceSettings = computed<ConfigurationFormConfiguration>(() => ({
  fields: workspaceFields,
  values: { enabled: draft.value.enabled, requiresApproval: draft.value.requiresApproval },
  defaults: { enabled: props.tool.enabled === 'Enabled', requiresApproval: props.tool.requiresApproval ?? false },
}));
const argumentModes = [
  { value: 'agent', label: 'Agent decides' },
  { value: 'fixed', label: 'Fixed' },
] as const;
const workspaceDefault = 'workspace-default';
const awaitingValue = ref<Record<string, boolean>>({});
const dirty = computed(() => JSON.stringify(draft.value) !== JSON.stringify(previewToolDraft(props.tool))
  || Object.values(awaitingValue.value).some(Boolean));
const definitionHint = computed(() => toolDefinitionHint(props.tool));
const apiNameError = computed(() => {
  if (!capability.value.rename) return '';
  const value = draft.value.apiName.trim();
  if (!/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(value)) {
    return 'Start with a letter or underscore. Use up to 128 letters, numbers, and underscores.';
  }
  return props.otherApiNames.includes(value) ? 'This API name is already in use. Enter a different name.' : '';
});

function changeWorkspaceSettings({ values }: ConfigurationChangeDetail) {
  draft.value.enabled = values.enabled === true;
  draft.value.requiresApproval = values.requiresApproval === true;
}

function isFixed(argument: LockableArgument) {
  return draft.value.lockedArguments[argument.name] !== undefined || Boolean(awaitingValue.value[argument.name]);
}

function setArgumentMode(argument: LockableArgument, mode: string | null) {
  if (mode === 'agent') {
    delete draft.value.lockedArguments[argument.name];
    delete awaitingValue.value[argument.name];
    return;
  }
  if (mode !== 'fixed' || isFixed(argument)) return;
  if (argument.nullable || argument.defaultValue !== null) {
    draft.value.lockedArguments[argument.name] = argument.nullable ? null : argument.defaultValue;
  } else {
    awaitingValue.value[argument.name] = true;
  }
}

function setFixedValue(argument: LockableArgument, value: string | null) {
  if (value === null) return;
  draft.value.lockedArguments[argument.name] = value === workspaceDefault ? null : value;
  delete awaitingValue.value[argument.name];
}

function fixedValue(argument: LockableArgument) {
  if (awaitingValue.value[argument.name]) return null;
  return draft.value.lockedArguments[argument.name] ?? workspaceDefault;
}

function fixedValueOptions(argument: LockableArgument) {
  return argument.nullable ? [{ value: workspaceDefault, label: argumentLabel(argument, null) }, ...argument.options] : argument.options;
}

function selectIcon(event: CustomEvent<SelectChangeRequestDetail>) {
  const selected = toolIcons.find(icon => icon.value === event.detail.value);
  if (selected) draft.value.icon = selected.value;
}

function clear() {
  draft.value = previewToolDraft(props.tool);
  awaitingValue.value = {};
  attempted.value = false;
}

async function save() {
  if (!dirty.value) return;
  attempted.value = true;
  if (apiNameError.value || Object.values(awaitingValue.value).some(Boolean)) {
    await nextTick();
    document.getElementById(id)?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
    return;
  }
  emit('save', applyToolDraft(props.tool, draft.value));
}

defineExpose({ hasChanges: () => dirty.value, previewIcon: computed(() => draft.value.icon) });
</script>

<template>
  <DrawerSaveViewport class="tool-edit-viewport" label="Tool settings">
    <AcornBox inset="md">
      <AcornForm layout="horizontal" control-size="md" class="tool-settings-form">
        <form :id="id" novalidate aria-label="Edit tool settings" @submit.prevent="save">
          <AcornStack gap="--acorn-space-lg">
            <SettingsSection title="Workspace settings" variant="card" :heading-level="3">
              <AcornConfigurationForm :configuration="workspaceSettings" mode="edit" layout="sectioned"
                @configuration-change="changeWorkspaceSettings" />
            </SettingsSection>

            <SettingsSection v-if="tool.lockableArguments?.length" title="Fixed arguments" variant="card" :heading-level="3">
              <div data-acorn-settings-rows>
                <AcornStack v-for="argument in tool.lockableArguments" :key="argument.name" gap="--acorn-space-sm">
                  <AcornFormField :label="argument.label" :help-text="isFixed(argument) ? undefined
                    : argument.defaultValue === null ? 'No workspace default' : 'Defaults to ' + argumentLabel(argument, argument.defaultValue)">
                    <AcornSelect :value="isFixed(argument) ? 'fixed' : 'agent'"
                      @select-change-request="setArgumentMode(argument, $event.detail.value)">
                      <select data-acorn-select-control>
                        <option v-for="mode in argumentModes" :key="mode.value" :value="mode.value">{{ mode.label }}</option>
                      </select>
                    </AcornSelect>
                  </AcornFormField>
                  <template v-if="isFixed(argument)">
                    <ModelPickerField v-if="argument.kind === 'model'" layout="horizontal" :label="`Fixed ${argument.label.toLowerCase()}`"
                      :model-value="fixedValue(argument) ?? ''" :choices="fixedValueOptions(argument)"
                      :error-message="attempted && awaitingValue[argument.name] ? 'Choose a model.' : undefined"
                      @update:model-value="setFixedValue(argument, $event)" />
                    <AcornFormField v-else :label="`Fixed ${argument.label.toLowerCase()}`"
                      :error-message="attempted && awaitingValue[argument.name] ? 'Choose a value.' : undefined">
                      <AcornSelect :value="fixedValue(argument)"
                        @select-change-request="setFixedValue(argument, $event.detail.value)">
                        <select data-acorn-select-control>
                          <option v-if="awaitingValue[argument.name]" value="" disabled>Choose a value</option>
                          <option v-for="option in fixedValueOptions(argument)" :key="option.value" :value="option.value">{{ option.label }}</option>
                        </select>
                      </AcornSelect>
                    </AcornFormField>
                  </template>
                </AcornStack>
              </div>
            </SettingsSection>

            <SettingsSection title="Tool definition" variant="card" :heading-level="3">
              <div data-acorn-settings-rows>
                <AcornInput v-if="source">
                  <AcornFormField label="Source" :display-value="tool.mcpServer || tool.uploadedModule || source">
                    <input type="text" readonly>
                  </AcornFormField>
                </AcornInput>
                <AcornInput v-if="capability.rename">
                  <AcornFormField label="API name" :help-text="definitionHint" :error-message="attempted ? apiNameError : undefined">
                    <input v-model="draft.apiName" type="text" autocomplete="off" required
                      :aria-invalid="attempted && Boolean(apiNameError) || undefined">
                  </AcornFormField>
                </AcornInput>
                <AcornInput v-else-if="tool.toolInfo">
                  <AcornFormField label="API name" :display-value="tool.toolInfo.name" :help-text="definitionHint">
                    <input type="text" readonly>
                  </AcornFormField>
                </AcornInput>
                <template v-if="capability.metadata">
                  <AcornTextArea>
                    <AcornFormField label="Description" layout="vertical"><textarea v-model="draft.description" rows="3" /></AcornFormField>
                  </AcornTextArea>
                  <AcornInput>
                    <AcornFormField label="Group"><input v-model="draft.group" type="text" autocomplete="off"></AcornFormField>
                  </AcornInput>
                  <AcornInput>
                    <AcornFormField label="Tags" help-text="Separate tags with commas.">
                      <input v-model="draft.tags" type="text" autocomplete="off">
                    </AcornFormField>
                  </AcornInput>
                </template>
                <AcornFormField v-if="capability.icon" label="Icon">
                  <AcornSelect :value="draft.icon" fit-content @select-change-request="selectIcon">
                    <select data-acorn-select-control>
                      <option v-for="icon in toolIcons" :key="icon.value" :value="icon.value">{{ icon.label }}</option>
                    </select>
                  </AcornSelect>
                </AcornFormField>
              </div>
            </SettingsSection>
          </AcornStack>
        </form>
      </AcornForm>
    </AcornBox>
    <template #save-bar>
      <UnsavedChangesFooter placement="drawer" save-label="Save changes" clear-label="Clear changes" :form="id"
        :visible="dirty" :busy="false" :disabled="false" :clear-disabled="false" :return-focus="returnFocus" @clear="clear" />
    </template>
  </DrawerSaveViewport>
</template>

<style scoped>
.tool-edit-viewport { block-size: 100%; }

.tool-settings-form {
  --acorn-form-field-horizontal-columns: minmax(0, 1fr) fit-content(40%);
  --acorn-form-field-horizontal-control-start-margin: auto;
}
</style>
