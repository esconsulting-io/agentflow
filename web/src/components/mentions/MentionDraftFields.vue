<script setup lang="ts">
import {computed,shallowRef,watch,useId} from 'vue';
import {AcornConfigurationForm,AcornFormField,AcornInput,AcornRadio,AcornRadioGroup,AcornResourceReference,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {ConfigurationChangeDetail,ConfigurationFormConfiguration} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import type {AppIconName} from '../../lib/icons';
import {isStaticMentionDraft,mentionColors,mentionDraftErrors,mentionIcons,type MentionDraft} from '../../lib/mentions-draft';
import MentionChoicesEditor from './MentionChoicesEditor.vue';
import {withRequiredLabels} from '../../lib/required-label';
const props=defineProps<{draft:MentionDraft;baseline:MentionDraft;revision:number;creating?:boolean}>();
const emit=defineEmits<{change:[draft:MentionDraft]}>();
const draft=computed(()=>props.draft),baseline=computed(()=>props.baseline),errors=computed(()=>mentionDraftErrors(draft.value)),id=useId();
const configurationKeys = ['label', 'trigger', 'icon', 'iconColor', 'description'] as const;
function configurationFor(value: MentionDraft): ConfigurationFormConfiguration {
  const values = Object.fromEntries(configurationKeys.map(key => [key, value[key]]));
  return withRequiredLabels({ fields: [
    { key: 'label', kind: 'text', label: 'Name', required: true, helpText: 'Shown in the mention picker.' },
    { key: 'trigger', kind: 'select', label: 'Trigger', required: true, options: ['@', '#', '/'].map(value => ({ value, label: value })) },
    { key: 'icon', kind: 'select', label: 'Icon', options: mentionIcons },
    { key: 'iconColor', kind: 'select', label: 'Icon color', options: mentionColors },
    { key: 'description', kind: 'multiline', label: 'Description', helpText: 'Optional context to help people choose the right mention.' },
  ], values, defaults: { ...values } });
}
const configuration = shallowRef(configurationFor(draft.value));
watch(() => props.revision, () => { configuration.value = configurationFor(props.draft); });
const fieldErrors = computed(() => Object.fromEntries(configurationKeys.filter(key => errors.value[key]).map(key => [key, errors.value[key]!])));
function changeConfiguration(detail: ConfigurationChangeDetail) {
  if (configurationKeys.every(key => detail.values[key] === draft.value[key])) return;
  const next = { ...draft.value };
  for (const key of configurationKeys) if (typeof detail.values[key] === 'string') next[key] = detail.values[key] as string;
  emit('change',next);
}
function patch(value: Partial<MentionDraft>) { emit('change',{ ...draft.value, ...value }); }
const customDrawer = computed(() => { const kind = baseline.value.drawerConfig.kind ?? baseline.value.drawerConfig.type; return Boolean(kind && !['none', 'url_template'].includes(String(kind))); });
const preservingDrawer = computed(() => customDrawer.value && !draft.value.drawerEdited);
const appearanceChoice = computed(() => draft.value.choices.find(choice => choice.name.trim())?.name.trim() || 'Add a choice to preview the first option.');
const appearanceIcon = computed(() => `mention.icon.${mentionIcons.some(icon => icon.value === draft.value.icon) ? draft.value.icon : 'keyword-tag'}` as AppIconName);
</script>
<template><AcornStack>
      <AcornConfigurationForm :configuration="configuration" mode="edit" :field-errors="fieldErrors" @configuration-change="changeConfiguration" />
      <AcornInput><AcornFormField :label="creating ? 'Identifier (required)' : 'Identifier'" :help-text="creating ? 'Lowercase letters, numbers, and underscores.' : 'Lowercase letters, numbers, and underscores. This cannot be changed later.'" :error-message="errors.key || ''"><input type="text" name="identifier" :value="draft.key" :disabled="!creating" :aria-required="creating ? 'true' : undefined" @input="patch({key:($event.target as HTMLInputElement).value})" :aria-invalid="Boolean(errors.key)" /></AcornFormField></AcornInput>
      <AcornRadioGroup><fieldset><legend>When someone clicks it</legend>
        <div data-acorn-radio-options>
          <AcornRadio><label><input type="radio" :name="`${id}-click-action`" value="none" :checked="draft.clickAction === 'none'" @click="patch({ clickAction: 'none', drawerEdited: true })" @change="patch({ clickAction: 'none', drawerEdited: true })" />Nothing</label></AcornRadio>
          <AcornRadio><label><input type="radio" :name="`${id}-click-action`" value="url_template" :checked="draft.clickAction === 'url_template'" @click="patch({ clickAction: 'url_template', drawerEdited: true })" @change="patch({ clickAction: 'url_template', drawerEdited: true })" />Open a link</label></AcornRadio>
        </div>
      </fieldset></AcornRadioGroup>
      <AcornText v-if="preservingDrawer" size="sm" tone="secondary"><p>The saved click action is preserved until you choose a replacement.</p></AcornText>
      <AcornInput v-if="draft.clickAction === 'url_template'"><AcornFormField label="Link (required)" help-text="Must start with https:// or /. {id} and {name} use the clicked mention’s values." :error-message="errors.link || ''"><input type="text" name="link" aria-required="true" :value="draft.clickUrlTemplate" :aria-invalid="Boolean(errors.link)" @input="patch({ clickUrlTemplate: ($event.target as HTMLInputElement).value, drawerEdited: true })" /></AcornFormField></AcornInput>
      <MentionChoicesEditor v-if="isStaticMentionDraft(draft)" :choices="draft.choices" :trigger="draft.trigger" @change="patch({ choices: $event })" />
      <AcornText v-if="errors.choices" size="sm" role="alert"><p>{{ errors.choices }}</p></AcornText>
      <section aria-label="Appearance"><AcornStack>
        <AcornHeading size="sm"><h3>Appearance</h3></AcornHeading>
        <AcornResourceReference intent="preview"><span><AppIcon :name="appearanceIcon" data-acorn-button-icon="start" /><span data-acorn-resource-reference-label>{{ draft.label.trim() || 'New mention' }}</span></span></AcornResourceReference>
        <AcornText size="sm" tone="secondary"><p>{{ appearanceChoice }}</p></AcornText>
      </AcornStack></section>
</AcornStack></template>
