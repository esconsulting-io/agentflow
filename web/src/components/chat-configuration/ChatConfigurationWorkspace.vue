<script setup lang="ts">
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, useId } from 'vue';
import {
  AcornButton, AcornConfigurationForm, AcornForm, AcornFormField, AcornInformationList, AcornInput, AcornModelChip, AcornSelect, AcornStack,
  type AcornConfigurationFormRef, type ConfigurationChangeDetail, type ConfigurationFormConfiguration,
  type SelectChangeRequestDetail, type SelectElement,
} from '@es-agentflow/acorn-ui-vue';
import ModelPickerField from '../ModelPickerField.vue';
import { formatModelName, withModelLabels, type ModelChoice } from '../../lib/model-display';
import { AcornText } from '../AcornTypography';
import ReadFailureAlert from '../ReadFailureAlert.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { settleToolsFocus, toolsActiveElement } from '../../lib/tools-focus';
import ChatConfigurationFeedback from './ChatConfigurationFeedback.vue';
import {
  ChatConfigurationError, chatBackgrounds, chatHelpers, chatHelperValue, chatPreferenceChanges, chatSwitches, chatTitleInterval,
  type ChatConfigurationChange, type ChatConfigurationRepository, type ChatConfigurationSnapshot, type ChatHelper, type ChatPreferences,
} from '../../lib/chat-configuration';

const props = defineProps<{ repository: ChatConfigurationRepository }>();
const id = useId();
const snapshot = shallowRef<ChatConfigurationSnapshot>();
const draft = ref<ChatPreferences>();
const switchForm = ref<AcornConfigurationFormRef>();
const switchConfiguration = shallowRef<ConfigurationFormConfiguration>();
const interval = ref('');
const intervalInput = ref<HTMLInputElement>();
const name = ref('');
const nameInput = ref<HTMLInputElement>();
const invalidName = ref(false);
const invalidInterval = ref(false);
const busy = ref(false);
type Target = 'preferences' | 'identity' | 'helpers' | ChatHelper;
type Activity = 'load' | 'save' | 'check' | 'reload';
const operationTarget = ref<Target>();
const activity = ref<Activity>('load');
const saving = shallowRef<ChatConfigurationChange>();
const notice = ref('');
const error = ref('');
const conflict = ref(false);
const pending = shallowRef<ChatConfigurationChange>();
let operation: AbortController | undefined;

const tenantPreferences = computed(() => snapshot.value?.preferenceOwner === 'tenant');
const preferenceHeading = computed(() => tenantPreferences.value ? 'Tenant settings' : 'Personal settings');
const preferenceScope = computed(() => {
  const tenant = snapshot.value?.tenant;
  if (!tenantPreferences.value) return `Changes apply to your chats in ${tenant} after you save.`;
  if (snapshot.value?.canSetPreferences) return `Applies to everyone in ${tenant} after you save.`;
  return `Applies to everyone in ${tenant}. A tenant admin can change these settings.`;
});
const visibleSwitches = computed(() => tenantPreferences.value ? chatSwitches.filter(setting => setting.key !== 'autocomplete') : chatSwitches);
const blocked = computed(() => busy.value || pending.value !== undefined || conflict.value);
const displayName = computed(() => {
  const identity = snapshot.value?.identity;
  return identity?.override_display_name ?? identity?.default_display_name ?? '';
});
const helperSettings = computed(() => typeof snapshot.value?.helpers === 'object' ? snapshot.value.helpers : null);
const preferencesDirty = computed(() => Boolean(snapshot.value && draft.value && (interval.value !== String(snapshot.value.preferences.titleInterval) || Object.keys(chatPreferenceChanges(snapshot.value.preferences, draft.value)).length)));
const identityDirty = computed(() => name.value.trim() !== displayName.value);
const backgroundChoice = computed(() => chatBackgrounds.find(preset => preset.css === draft.value?.background)?.id ?? 'custom');
const defaultAgent = computed(() => draft.value?.agentId ?? null);
const defaultAgentChoice = computed(() => defaultAgent.value ? `agent:${defaultAgent.value}` : 'none');
const missingAgent = computed(() => defaultAgent.value && !snapshot.value?.agents?.some(agent => agent.id === defaultAgent.value));
const targetOf = (change: ChatConfigurationChange): Target => change.area === 'helpers' ? change.key : change.area;
const savedMessage = (change: ChatConfigurationChange) => {
  if (change.area === 'preferences') return `${preferenceHeading.value} saved.`;
  if (change.area === 'identity') return 'Display name saved.';
  return `${chatHelpers.find(helper => helper.key === change.key)?.label} saved.`;
};

function setPreferenceDraft(value: ChatPreferences) {
  draft.value = value;
  const settings = visibleSwitches.value;
  const values = Object.fromEntries(settings.map(({ key }) => [key, value[key]]));
  const form = switchForm.value?.element;
  if (form && switchConfiguration.value?.fields.length === settings.length) {
    form.acceptValues(values);
    return;
  }
  switchConfiguration.value = {
    fields: settings.map(setting => ({
      key: setting.key, kind: 'boolean', label: setting.label, helpText: 'help' in setting ? setting.help : undefined,
    })),
    values,
    defaults: values,
  };
}

function changeSwitches({ values }: ConfigurationChangeDetail) {
  if (!draft.value || blocked.value || !snapshot.value?.canSetPreferences) return;
  for (const { key } of visibleSwitches.value) {
    const checked = values[key];
    if (typeof checked === 'boolean') draft.value[key] = checked;
  }
}

function apply(value: ChatConfigurationSnapshot, discard?: Target) {
  const before = snapshot.value;
  const sameOwner = before?.owner === value.owner;
  const preferenceEdits = sameOwner && discard !== 'preferences' && draft.value
    ? chatPreferenceChanges(before.preferences, draft.value) : {};
  const keepInterval = sameOwner && discard !== 'preferences' && interval.value !== String(before.preferences.titleInterval);
  const keepName = sameOwner && discard !== 'identity' && identityDirty.value && before.identity?.id === value.identity?.id;
  snapshot.value = value;
  pending.value = props.repository.pending(value.owner);

  const unconfirmed = sameOwner ? undefined : pending.value;
  const recoveredPreferences = unconfirmed?.area === 'preferences' ? unconfirmed.values : {};
  setPreferenceDraft({ ...value.preferences, ...preferenceEdits, ...recoveredPreferences, titleInterval: value.preferences.titleInterval });
  if (!keepInterval) {
    interval.value = String(recoveredPreferences.titleInterval ?? value.preferences.titleInterval);
    invalidInterval.value = false;
  }
  if (!keepName) {
    name.value = unconfirmed?.area === 'identity' && unconfirmed.value !== null && value.identity?.id === unconfirmed.id
      ? unconfirmed.value : displayName.value;
    invalidName.value = false;
  }
}

async function run(mode: Activity, task: (signal: AbortSignal) => Promise<void>, target?: Target) {
  if (busy.value) return;
  const request = operation = new AbortController();
  operationTarget.value = target;
  activity.value = mode;
  busy.value = true;
  error.value = '';
  notice.value = '';
  try { await task(request.signal); }
  catch (cause) {
    if (request.signal.aborted) return;
    if (cause instanceof ChatConfigurationError && cause.kind === 'session') {
      snapshot.value = undefined;
      draft.value = undefined;
      name.value = '';
      operationTarget.value = undefined;
    }
    if (mode === 'save') conflict.value = cause instanceof ChatConfigurationError && cause.kind === 'conflict';
    if (!snapshot.value) conflict.value = false;
    pending.value = snapshot.value ? props.repository.pending(snapshot.value.owner) : undefined;
    error.value = cause instanceof ChatConfigurationError ? cause.message
      : mode === 'save' ? 'This change could not be saved.' : 'Chat configuration could not be loaded.';
  } finally {
    if (!request.signal.aborted) busy.value = false;
  }
}

function load(target?: Target, reload = false) {
  return run(reload ? 'reload' : 'load', async signal => {
    const next = await props.repository.read(signal);
    signal.throwIfAborted();
    apply(next, reload ? target : undefined);
    conflict.value = false;
  }, target);
}

function save(change: ChatConfigurationChange) {
  const before = snapshot.value;
  if (!before || blocked.value) return;
  const target = targetOf(change);
  const origin = toolsActiveElement();
  const explicit = target === 'preferences' || target === 'identity';
  const focusedEditor = explicit && origin?.closest(`#settings-${target}`);
  saving.value = change;
  return run('save', async signal => {
    const next = await props.repository.save(before, change, signal);
    signal.throwIfAborted();
    apply(next, target);
    notice.value = savedMessage(change);
  }, target).finally(async () => {
    saving.value = undefined;
    if (focusedEditor && (!origin?.isConnected || toolsActiveElement() === document.body)) {
      await restoreFocus(target, origin ?? undefined);
    }
  });
}

function confirm() {
  const before = snapshot.value, change = pending.value;
  if (!before || !change) return;
  return run('check', async signal => {
    const result = await props.repository.confirm(before, signal);
    signal.throwIfAborted();
    apply(result.snapshot, result.saved ? targetOf(change) : undefined);
    if (result.saved) notice.value = savedMessage(change);
    else if (change.area === 'helpers') notice.value = 'The picker shows the current saved choice. Select a model again to make a change.';
    else if (change.area === 'identity' && !identityDirty.value) notice.value = 'The display name is still set to an override. The current saved name is shown.';
    else notice.value = 'The change isn’t in saved settings. Your edits are still here.';
  }, targetOf(change));
}

function feedbackTarget(target?: Target): Target | undefined {
  if (target === 'identity' && !snapshot.value?.identity && snapshot.value?.helpers === 'denied') return undefined;
  if (target && target !== 'identity' && target !== 'preferences' && snapshot.value?.helpers === 'denied') return undefined;
  if (target && target !== 'identity' && target !== 'preferences' && !helperSettings.value) return 'helpers';
  return target;
}

function helperChoiceLabel(value: string | null | undefined) {
  if (value === undefined) return 'Automatic';
  if (value === null) return 'Off';
  return formatModelName(value, helperSettings.value?.models.find(model => model.id === value)?.label);
}

function feedback(target?: Target) {
  const inTarget = feedbackTarget(operationTarget.value) === target;
  const unresolved = pending.value && feedbackTarget(targetOf(pending.value)) === target ? pending.value : undefined;
  const requested = saving.value?.area === 'helpers' ? helperChoiceLabel(saving.value.value) : undefined;
  const isConflict = inTarget && conflict.value && !unresolved;
  const explicit = target === 'preferences' || target === 'identity';
  const isWriteError = inTarget && activity.value === 'save';
  const pendingMessage = unresolved?.area === 'helpers'
    ? `The change to ${helperChoiceLabel(unresolved.value)} couldn’t be confirmed. The picker shows the last confirmed choice.`
    : 'The save could not be confirmed. Check the saved state before editing settings.';
  let status = inTarget ? notice.value : '';
  let message = inTarget ? error.value : '';
  if (inTarget && busy.value) {
    if (activity.value === 'save') {
      const choice = saving.value?.area === 'helpers' && helperSettings.value
        ? helperChoiceLabel(chatHelperValue(helperSettings.value, saving.value.key)) : undefined;
      status = requested && choice ? `Saving ${requested}… Last confirmed selection: ${choice}.` : 'Saving…';
    }
    else if (activity.value === 'check') status = 'Checking saved state…';
    else if (activity.value === 'reload') status = 'Loading current values…';
    else status = target === 'helpers' ? 'Loading helper models…' : target === 'identity' ? 'Loading chat identity…' : 'Loading chat configuration…';
  }
  if (unresolved && (!message || isWriteError)) message = pendingMessage;
  else if (isConflict && isWriteError) {
    message = explicit
      ? 'Saved values changed while you were editing. Reload current values to discard this section’s edits.'
      : 'The saved choice or available models changed. Reload current values before choosing again.';
  } else if (message && isWriteError && snapshot.value) {
    if (target === 'identity' && !identityDirty.value) message += ' The saved display name is still shown.';
    else message += explicit ? ' Your edits are still here.' : ' The saved choice is still shown.';
  }
  return {
    status,
    loading: inTarget && busy.value && (activity.value === 'load' || activity.value === 'reload'),
    quiet: Boolean(status && !busy.value && status.endsWith('saved.')),
    error: message,
    busy: busy.value,
    pending: Boolean(unresolved),
    action: unresolved ? 'Check saved state' : isConflict ? 'Reload current values' : inTarget && !target && message ? 'Retry' : undefined,
  };
}

function focusTarget(target?: Target) {
  if (!target) return document.getElementById(`${id}-preferences-title`);
  if (target === 'preferences') return intervalInput.value ?? document.getElementById(`${id}-preferences-title`);
  if (target === 'identity') return nameInput.value ?? document.getElementById(`${id}-identity-title`);
  const helpersTitle = document.getElementById(`${id}-helper-title`);
  return target === 'helpers' ? helpersTitle : helperTrigger(target) ?? helpersTitle;
}

async function restoreFocus(target?: Target, source?: HTMLElement, recovery?: HTMLElement | null) {
  const request = operation;
  await nextTick();
  const destination = recovery?.isConnected ? recovery : focusTarget(target);
  await settleToolsFocus(destination, true, () => request === operation && !request?.signal.aborted, [source]);
  if (toolsActiveElement() === destination) destination?.scrollIntoView({ block: 'nearest' });
}

async function recover(source: HTMLButtonElement) {
  const change = pending.value;
  const target = change ? targetOf(change) : operationTarget.value;
  if (change) await confirm();
  else await load(target, conflict.value);
  if (!source.isConnected || source.disabled) await restoreFocus(target, source);
}

async function retryRead(target: 'identity' | 'helpers', source: HTMLButtonElement) {
  await load(target);
  if (!source.isConnected) await restoreFocus(target, source);
}

function clearDraft(target: 'preferences' | 'identity') {
  if (!snapshot.value || blocked.value) return;
  if (operationTarget.value === target) {
    notice.value = '';
    error.value = '';
  }
  if (target === 'preferences') {
    setPreferenceDraft({ ...snapshot.value.preferences });
    interval.value = String(snapshot.value.preferences.titleInterval);
    invalidInterval.value = false;
  } else {
    name.value = displayName.value;
    invalidName.value = false;
  }
}

function savePreferences() {
  if (!draft.value || !snapshot.value?.canSetPreferences || blocked.value) return;
  const titleInterval = chatTitleInterval(interval.value);
  invalidInterval.value = titleInterval === null;
  if (titleInterval === null) {
    void nextTick(() => intervalInput.value?.focus());
    return;
  }
  const values = chatPreferenceChanges(snapshot.value.preferences, { ...draft.value, titleInterval });
  if (Object.keys(values).length) void save({ area: 'preferences', values });
  else interval.value = String(titleInterval);
}

function saveIdentity() {
  const identity = snapshot.value?.identity;
  if (!identity || !snapshot.value?.canSetIdentity || blocked.value || !identityDirty.value) return;
  const value = name.value.trim();
  invalidName.value = !value;
  if (!value) {
    void nextTick(() => nameInput.value?.focus());
    return;
  }
  void save({ area: 'identity', id: identity.id, value: value === identity.default_display_name ? null : value });
}

function resetIdentity() {
  const identity = snapshot.value?.identity;
  if (!identity?.override_display_name || !snapshot.value?.canSetIdentity || blocked.value || identityDirty.value) return;
  void save({ area: 'identity', id: identity.id, value: null });
}

function selectValue(event: CustomEvent<SelectChangeRequestDetail>, current: string, change: (value: string) => void) {
  const value = event.detail.value;
  if (blocked.value || !value || value === current) return;
  change(value);
  (event.currentTarget as SelectElement).value = value;
}

function changeBackground(value: string) {
  const preset = chatBackgrounds.find(item => item.id === value);
  if (draft.value && preset) draft.value.background = preset.css;
}

function helperTrigger(key: ChatHelper) {
  return document.getElementById(`${id}-${key}`) as HTMLElement | null;
}

function helperAssignment(key: ChatHelper): string {
  const value = helperSettings.value && chatHelperValue(helperSettings.value, key);
  return value === undefined ? 'automatic' : value === null ? 'off' : `model:${value}`;
}

function selectHelper(key: ChatHelper, choice: string) {
  if (blocked.value || choice === helperAssignment(key)) return;
  const value = choice === 'automatic' ? undefined : choice === 'off' ? null : choice.slice('model:'.length);
  void save({ area: 'helpers', key, value });
}

function helperChoices(key: ChatHelper): ModelChoice[] {
  const assigned = helperAssignment(key);
  const options: ModelChoice[] = [{ value: 'automatic', label: 'Automatic' }, { value: 'off', label: 'Off' }];
  for (const model of helperSettings.value?.models ?? []) {
    const value = `model:${model.id}`;
    if (model.selectable && (key !== 'follow_up_suggestions' || model.json)) {
      options.push({ value, label: model.label, model: model.id, provider: model.provider });
    } else if (value === assigned) {
      options.push({ value, label: model.label, model: model.id, provider: model.provider, disabled: true, disabledReason: 'Unavailable' });
    }
  }
  if (assigned.startsWith('model:') && !options.some(option => option.value === assigned)) {
    const id = assigned.slice('model:'.length);
    options.push({ value: assigned, label: id, model: id, disabled: true, disabledReason: 'Unavailable' });
  }
  return options;
}

const effectiveModels = computed(() => withModelLabels(chatHelpers.map(({ key }) => {
  const model = helperSettings.value?.resolved[key];
  const entry = model ? helperSettings.value?.models.find(entry => entry.id === model) : undefined;
  return { key, model, provider: entry?.provider, label: entry?.label ??
    (model === null ? 'No model available' : model === undefined ? 'Unavailable' : undefined) };
})));

const helperFields = computed(() => chatHelpers.map((helper, index) => {
  const assignment = helperAssignment(helper.key);
  const effective = effectiveModels.value[index];
  return { ...helper, assignment, choices: helperChoices(helper.key), effective };
}));

function refreshOnFocus() {
  if (!blocked.value && !preferencesDirty.value && !identityDirty.value) void load();
}

onMounted(() => { void load(); window.addEventListener('focus', refreshOnFocus); });
onBeforeUnmount(() => { operation?.abort(); window.removeEventListener('focus', refreshOnFocus); });
holdStartupWhile(() => busy.value);
</script>

<template>
  <AcornStack class="chat-configuration settings-field-layout settings-page-column settings-card-stack">
    <ChatConfigurationFeedback :view="!snapshot" v-bind="feedback()" @recover="recover" />
    <template v-if="snapshot && draft">
      <SettingsSection
        id="settings-preferences"
        variant="card"
        :title="preferenceHeading"
        :heading-id="`${id}-preferences-title`"
        :aria-labelledby="`${id}-preferences-title`"
        :heading-tab-index="-1"
      >
        <AcornForm layout="horizontal" control-size="md">
          <form data-acorn-settings-widths :id="`${id}-preferences-form`" novalidate @submit.prevent="savePreferences">
            <AcornStack>
              <fieldset class="chat-settings-fields" :disabled="blocked || !snapshot.canSetPreferences">
                <legend><AcornText size="sm" tone="secondary"><span>{{ preferenceScope }}</span></AcornText></legend>
                <div data-acorn-settings-rows>
                  <AcornConfigurationForm v-if="switchConfiguration" ref="switchForm" :configuration="switchConfiguration" layout="sectioned" mode="edit" @configuration-change="changeSwitches" />
                  <AcornInput>
                    <AcornFormField label="Conversation title refresh interval (required)" width="small" help-text="Refresh the title after this many messages. Titles you rename stay unchanged." :error-message="invalidInterval ? 'Enter a whole number of 1 or greater.' : undefined">
                      <input ref="intervalInput" :value="interval" type="number" inputmode="numeric" min="1" step="1" required :aria-invalid="invalidInterval || undefined" :disabled="blocked || !snapshot.canSetPreferences" @input="interval = ($event.target as HTMLInputElement).value; invalidInterval = false" />
                    </AcornFormField>
                  </AcornInput>
                  <AcornFormField v-if="!tenantPreferences" label="Chat background">
                    <AcornSelect controlled :value="backgroundChoice" @select-change-request="selectValue($event, backgroundChoice, changeBackground)">
                      <select data-acorn-select-control :disabled="blocked || !snapshot.canSetPreferences">
                        <option v-if="backgroundChoice === 'custom'" value="custom" disabled>Custom background</option>
                        <option v-for="preset in chatBackgrounds" :key="preset.id" :value="preset.id">{{ preset.label }}</option>
                      </select>
                    </AcornSelect>
                  </AcornFormField>
                  <AcornFormField label="Default agent" :help-text="tenantPreferences ? 'Starts new chats across this tenant.' : 'Starts your new chats.'">
                    <AcornSelect controlled :value="defaultAgentChoice" @select-change-request="selectValue($event, defaultAgentChoice, value => { if (draft) draft.agentId = value === 'none' ? null : value.slice(6); })">
                      <select data-acorn-select-control :disabled="blocked || !snapshot.canSetPreferences || (!snapshot.agents && !defaultAgent)">
                        <option value="none">No agent selected</option>
                        <option v-if="missingAgent" :value="defaultAgentChoice" disabled>Saved agent unavailable</option>
                        <option v-for="agent in snapshot.agents" :key="agent.id" :value="`agent:${agent.id}`">{{ agent.label }}</option>
                      </select>
                    </AcornSelect>
                  </AcornFormField>
                </div>
              </fieldset>
              <AcornText v-if="!snapshot.agents" size="sm" role="status"><p>Chat agent options are unavailable.</p></AcornText>
              <UnsavedChangesFooter v-if="snapshot.canSetPreferences" :visible="preferencesDirty" :form="`${id}-preferences-form`" :busy="busy && operationTarget === 'preferences' && activity === 'save'" :disabled="blocked" :clear-disabled="blocked" clear-label="Clear edits" :return-focus="intervalInput ?? null" :save-label="tenantPreferences ? 'Save tenant settings' : 'Save personal settings'" @clear="clearDraft('preferences')" />
              <ChatConfigurationFeedback v-bind="feedback('preferences')" @recover="recover" />
            </AcornStack>
          </form>
        </AcornForm>
      </SettingsSection>
      <SettingsSection
        v-if="snapshot.helpers !== 'denied' || snapshot.identity"
        id="settings-identity"
        variant="card"
        title="Chat identity"
        :heading-id="`${id}-identity-title`"
        :aria-labelledby="`${id}-identity-title`"
        :heading-tab-index="-1"
      >
        <AcornStack v-if="snapshot.identity && snapshot.canSetIdentity">
          <AcornForm layout="horizontal" control-size="md">
            <form data-acorn-settings-widths :id="`${id}-identity-form`" novalidate @submit.prevent="saveIdentity">
              <AcornInput><AcornFormField label="Agent display name (required)" :help-text="`Default name: ${snapshot.identity.default_display_name}. Save to update the main agent’s name in Chat for everyone in ${snapshot.tenant}.`" :error-message="invalidName ? 'Enter a display name.' : undefined">
                <input ref="nameInput" v-model="name" type="text" placeholder="e.g. Support assistant" maxlength="255" required :aria-invalid="invalidName || undefined" :disabled="blocked" @input="invalidName = false" />
              </AcornFormField></AcornInput>
            </form>
          </AcornForm>
          <UnsavedChangesFooter :visible="identityDirty" :form="`${id}-identity-form`" :busy="busy && operationTarget === 'identity' && activity === 'save'" :disabled="blocked" :clear-disabled="blocked" clear-label="Clear edits" :return-focus="nameInput ?? null" save-label="Save display name" @clear="clearDraft('identity')" />
          <AcornButton v-if="snapshot.identity.override_display_name" size="sm" variant="secondary"><button type="button" :aria-disabled="blocked || identityDirty || undefined" @click="resetIdentity">Reset display name</button></AcornButton>
          <ChatConfigurationFeedback v-bind="feedback('identity')" @recover="recover" />
        </AcornStack>
        <AcornStack v-else-if="snapshot.identity">
          <AcornText><p>{{ displayName }}</p></AcornText>
          <AcornText size="sm" tone="secondary"><p>A tenant admin can change the name people see in Chat.</p></AcornText>
        </AcornStack>
        <AcornStack v-else>
          <ReadFailureAlert v-if="!feedback('identity').pending" message="The main agent’s display name could not be loaded." :disabled="blocked" @retry="retryRead('identity', $event)" />
          <ChatConfigurationFeedback v-bind="feedback('identity')" @recover="recover" />
        </AcornStack>
      </SettingsSection>
      <SettingsSection
        v-if="snapshot.helpers !== 'denied'"
        variant="card"
        title="Chat helper models"
        :heading-id="`${id}-helper-title`"
        :aria-labelledby="`${id}-helper-title`"
        :heading-tab-index="-1"
      >
        <fieldset v-if="helperSettings" class="chat-settings-fields" :aria-labelledby="`${id}-helper-title`" :aria-describedby="`${id}-helper-scope`">
          <legend :id="`${id}-helper-scope`"><AcornText size="sm" tone="secondary"><span>Selections save immediately for everyone in {{ snapshot.tenant }}, across all workspaces. Automatic lets Chat choose the model.</span></AcornText></legend>
          <div data-acorn-settings-rows>
            <AcornStack v-for="helper in helperFields" :key="helper.key">
              <ModelPickerField
                :control-id="`${id}-${helper.key}`"
                :label="helper.label"
                layout="horizontal"
                :model-value="helper.assignment"
                :choices="helper.choices"
                :disabled="blocked"
                @update:model-value="selectHelper(helper.key, $event)"
              >
                <template v-if="helper.assignment === 'automatic'" #description>
                  <AcornText size="sm" tone="secondary"><p>Effective model:
                    <AcornModelChip v-if="helper.effective.model" :model="helper.effective.model" :label="helper.effective.label" :provider="helper.effective.provider" presentation="inline" />
                    <span v-else>{{ helper.effective.label }}</span>
                  </p></AcornText>
                </template>
              </ModelPickerField>
              <ChatConfigurationFeedback v-bind="feedback(helper.key)" @recover="recover" />
            </AcornStack>
          </div>
        </fieldset>
        <AcornStack v-else>
          <ReadFailureAlert v-if="!feedback('helpers').pending" message="Chat helper models could not be loaded." action-label="Retry loading settings" :disabled="blocked" @retry="retryRead('helpers', $event)" />
          <ChatConfigurationFeedback v-bind="feedback('helpers')" @recover="recover" />
        </AcornStack>
      </SettingsSection>
      <SettingsSection v-if="snapshot.hierarchy" variant="card" title="Hierarchy settings">
        <AcornInformationList v-if="Array.isArray(snapshot.hierarchy) && snapshot.hierarchy.length" density="comfortable">
          <dl>
            <div v-for="setting in snapshot.hierarchy" :key="setting.key">
              <dt>{{ setting.label }}</dt>
              <dd>
                <AcornText><span>{{ setting.value }}</span></AcornText>
                <AcornText size="sm" tone="secondary"><p>{{ setting.inherited ? 'Inherited from' : 'Set in' }} {{ setting.source }}</p></AcornText>
              </dd>
            </div>
          </dl>
        </AcornInformationList>
        <AcornText v-else size="sm"><p>{{ snapshot.hierarchy === 'unavailable' ? 'Hierarchy settings are unavailable.' : 'This workspace has no chat setting overrides.' }}</p></AcornText>
      </SettingsSection>
    </template>
  </AcornStack>
</template>

<style scoped>
.chat-settings-fields { min-inline-size: 0; margin: 0; padding: 0; border: 0; }
.chat-settings-fields > legend { padding: 0; margin-block-end: var(--acorn-space-sm); }
</style>
