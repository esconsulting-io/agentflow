<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue';
import { AcornButton, AcornCheckbox, AcornSelect, AcornForm, AcornFormField, AcornInput, AcornStack, AcornTextArea } from '@esconsulting-io/acorn-ui-vue';
import { settingsRequest, type Settings, type Field } from '../../lib/extension-settings';
import type { WorkspaceSession } from '../../lib/core-session';
import { contextLabel, type WorkspaceContext } from '../../lib/workspace-scope';
import { AgentFlowError } from '../../lib/responses/errors';
import { AcornText } from '../AcornTypography';
import SettingsPage from './SettingsPage.vue';
import SettingsSection from './SettingsSection.vue';

const props = defineProps<{ session: WorkspaceSession; context: WorkspaceContext; settings: Settings }>();
const emit = defineEmits<{loaded: [Settings]}>();
const controller = new AbortController();
onUnmounted(() => controller.abort());
const selected = ref(props.settings.sections[0]?.name);
const section = computed(() => props.settings.sections.find(item => item.name === selected.value) ?? props.settings.sections[0]!);
const changes = ref<Record<string,unknown>>({});
const busy = ref(false);
const status = ref('');
const errors = ref<Record<string,string>>({});
const dirty = computed(() => Object.keys(changes.value).length > 0);
function inherited(field:Field) {
  return section.value.inherited[field.name] ?? field.default;
}
function value(field: Field) {
  if (field.kind === 'secret') return changes.value[field.name] ?? '';
  const local = Object.hasOwn(changes.value,field.name) ? changes.value[field.name] : section.value.values[field.name];
  return local ?? inherited(field) ?? '';
}
function help(field:Field) {
  const current = section.value;
  if (field.kind === 'secret') {
    if (current.secret_set[field.name] && changes.value[field.name] !== null) return 'Set. Leave blank to keep.';
    return current.inherited_secret_set.includes(field.name) ? 'Set at a higher level.' : 'Not set.';
  }
  if (current.errors[field.name]) return '';
  if (props.context.path && inherited(field) != null && !(field.name in current.values) && !(field.name in changes.value)) return 'Inherited';
  return '';
}
function resetLabel(field:Field) {
  if (changes.value[field.name] === null) return 'Will clear on save';
  return field.kind === 'secret' ? 'Clear secret' : 'Reset';
}
function change(key:string, next:unknown) {
  changes.value[key] = next;
  delete errors.value[key];
  status.value = '';
}
function checked(field:Field, option:string) {
  const current = value(field);
  return Array.isArray(current) && current.includes(option);
}
function toggle(field:Field, option:string, enabled:boolean) {
  change(field.name, field.options.filter(item => item === option ? enabled : checked(field,item)));
}
function problem(key:string) {
  return errors.value[key] ?? (Object.hasOwn(changes.value,key) ? '' : section.value.errors[key] ?? '');
}
async function submit(save:boolean) {
  if (busy.value) return;
  busy.value = true;
  try {
    const next = await settingsRequest(props.session,props.context,controller.signal,save ? {
      section:section.value.name, version:props.settings.version, changes:changes.value,
    } : undefined);
    if (controller.signal.aborted) return;
    changes.value = {};
    errors.value = {};
    emit('loaded',next);
    status.value = save ? 'Settings saved.' : 'Settings reloaded.';
  } catch (error) {
    const failure = error instanceof AgentFlowError ? error : null;
    errors.value = (failure?.body as {details?:{fields?:Record<string,string>}})?.details?.fields ?? {};
    status.value = failure?.status_code === 409 ? 'Someone else saved changes. Reload before saving again.' :
      Object.keys(errors.value).length ? 'Check the highlighted fields.' : 'Could not confirm the settings. Reload and try again.';
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <SettingsPage>
    <AcornFormField v-if="settings.sections.length > 1" label="Section">
      <AcornSelect controlled :value="section.name" @select-change-request="selected = $event.detail.value ?? section.name; status = ''; errors = {}">
        <select data-acorn-select-control :disabled="busy || dirty">
          <option v-for="item of settings.sections" :key="item.name" :value="item.name">{{ item.title }}</option>
        </select>
      </AcornSelect>
    </AcornFormField>
    <SettingsSection :title="section.title">
      <AcornForm layout="vertical">
        <form @submit.prevent="submit(true)">
          <fieldset :disabled="busy" :key="section.name + settings.version">
            <legend>{{ contextLabel(context) }}</legend>
            <AcornStack>
              <AcornText v-if="context.path"><p>Reset a field to use the inherited value.</p></AcornText>
              <AcornStack v-for="field in section.fields" :key="field.name">
                <AcornTextArea v-if="field.kind === 'long_text'">
                  <AcornFormField :label="field.label" :help-text="help(field)" :error-message="problem(field.name)">
                    <textarea :value="String(value(field))" @input="change(field.name, ($event.target as HTMLTextAreaElement).value)" />
                  </AcornFormField>
                </AcornTextArea>
                <fieldset v-else-if="field.kind === 'multiple'">
                  <legend>{{ field.label }}</legend>
                  <AcornCheckbox v-for="option in field.options" :key="option">
                    <label><input type="checkbox" :checked="checked(field,option)"
                      @change="toggle(field,option,($event.target as HTMLInputElement).checked)" />{{ option }}</label>
                  </AcornCheckbox>
                  <AcornText v-if="help(field)" size="sm" tone="secondary"><p>{{ help(field) }}</p></AcornText>
                  <span v-if="problem(field.name)" role="alert">{{ problem(field.name) }}</span>
                </fieldset>
                <AcornFormField v-else-if="field.kind === 'choice' || field.kind === 'boolean'" :label="field.label" :help-text="help(field)" :error-message="problem(field.name)">
                  <AcornSelect controlled :value="String(value(field)) || null"
                    @select-change-request="change(field.name, field.kind === 'boolean' ? $event.detail.value === 'true' : $event.detail.value)">
                    <select data-acorn-select-control :aria-invalid="!!problem(field.name)">
                      <option disabled value="">Choose an option</option>
                      <option v-for="option of field.kind === 'boolean' ? ['true','false'] : field.options" :key="option" :value="option">
                        {{ field.kind === 'boolean' ? option === 'true' ? 'Yes' : 'No' : option }}
                      </option>
                    </select>
                  </AcornSelect>
                </AcornFormField>
                <AcornInput v-else>
                  <AcornFormField :label="field.label" :help-text="help(field)" :error-message="problem(field.name)">
                    <input :type="field.kind === 'secret' ? 'password' : field.kind === 'number' ? 'number' : 'text'"
                      autocomplete="new-password" step="any" :value="value(field)"
                      @input="change(field.name, field.kind === 'number' ? ($event.target as HTMLInputElement).valueAsNumber : ($event.target as HTMLInputElement).value)" />
                  </AcornFormField>
                </AcornInput>
                <AcornText v-if="field.kind !== 'secret' && section.errors[field.name]" size="sm" tone="secondary">
                  <p>Saved value {{ JSON.stringify(section.values[field.name]) }}</p>
                </AcornText>
                <AcornButton v-if="field.name in section.values || section.secret_set[field.name] || section.errors[field.name]" variant="secondary" size="sm">
                  <button type="button" :aria-label="resetLabel(field) + ' ' + field.label" :disabled="changes[field.name] === null" @click="change(field.name,null)">
                    {{ resetLabel(field) }}
                  </button>
                </AcornButton>
              </AcornStack>
              <div v-for="key in section.removed" :key="key">
                <AcornText size="sm"><p>{{ key }} is no longer declared.</p></AcornText>
                <AcornButton variant="secondary"><button type="button" :disabled="changes[key] === null" :aria-label="'Remove ' + key" @click="change(key,null)">{{ changes[key] === null ? 'Will remove on save' : 'Remove' }}</button></AcornButton>
              </div>
              <AcornText v-if="status"><p role="status">{{ status }}</p></AcornText>
              <AcornStack direction="inline">
                <AcornButton variant="secondary"><button type="button" @click="submit(false)">Reload</button></AcornButton>
                <AcornButton variant="primary"><button type="submit" :disabled="!dirty">Save changes</button></AcornButton>
              </AcornStack>
            </AcornStack>
          </fieldset>
        </form>
      </AcornForm>
    </SettingsSection>
  </SettingsPage>
</template>

<style scoped>
fieldset { margin: 0; padding: 0; border: none; min-width: 0; }
legend { margin-bottom: var(--acorn-space-lg); }
</style>
