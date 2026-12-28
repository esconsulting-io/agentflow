<script setup lang="ts">
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import { computed, ref, useId } from 'vue';
import { AcornBox, AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornInput, AcornList, AcornMarkdownEditor, AcornStack, AcornTextArea } from '@es-agentflow/acorn-ui-vue';
import type { AcornMarkdownEditorRef } from '@es-agentflow/acorn-ui-vue';
import type { MarkdownEditorInputDetail } from '@es-agentflow/acorn-ui-elements';
import { AcornHeading, AcornText } from '../AcornTypography';
import SkillFilesEditor from './SkillFilesEditor.vue';
import { skillsDraftDirty, skillsNameValid } from '../../lib/skills-draft';
import type { SkillsEditorView } from '../../lib/skills-draft';
const props = defineProps<{ editor: SkillsEditorView; heading: HTMLElement | null }>();
const formId = useId();
const creating = computed(() => props.editor.mode === 'create');
const dirty = computed(() => skillsDraftDirty(props.editor.draft, props.editor.baseline));
const canSave = computed(() => !props.editor.busy && !props.editor.recovery && (creating.value ? skillsNameValid(props.editor.draft.name) : dirty.value));
const playbook = ref<AcornMarkdownEditorRef | null>(null);
function bodyInput(event: CustomEvent<MarkdownEditorInputDetail>) { props.editor.change({ body: event.detail.value }); }
function clear() {
  if (props.editor.busy || props.editor.recovery) return;
  playbook.value?.element?.replaceDraft(props.editor.baseline.body);
  props.editor.clear();
  props.editor.close();
}
defineExpose({ formId, canSave });
</script>
<template>
  <DrawerSaveViewport class="skill-editor-viewport">
    <AcornBox><AcornStack>
      <AcornInlineAlert v-if="editor.error" :tone="editor.recovery ? 'warning' : 'critical'" announcement="assertive"><div data-acorn-inline-alert-message>{{ editor.error }}</div></AcornInlineAlert>
      <AcornText v-if="editor.status" role="status" size="sm"><p>{{ editor.status }}</p></AcornText>
      <div v-if="editor.recovery" class="skills-editor-actions">
        <AcornButton v-if="editor.recovery.check" variant="secondary" size="sm"><button type="button" :disabled="editor.recovery.pending" @click="editor.recovery.check()">{{editor.recovery.checkLabel || 'Check saved state'}}</button></AcornButton>
        <AcornButton v-if="editor.recovery.reload" variant="secondary" size="sm"><button type="button" :disabled="editor.recovery.pending" @click="editor.recovery.reload()">Reload current values</button></AcornButton>
      </div>
      <AcornForm layout="vertical" control-size="md"><form :id="formId" @submit.prevent="canSave && editor.save?.()">
        <fieldset class="skills-editor-fields" :disabled="editor.busy"><legend class="skills-editor-legend">Skill content</legend><AcornStack>
          <AcornInput><AcornFormField :label="creating ? 'Name (required)' : 'Name'" :help-text="creating ? 'Lowercase letters, numbers, and single hyphens.' : ''"><input dir="ltr" :aria-required="creating ? 'true' : undefined" :value="editor.draft.name" :disabled="!creating || editor.busy" @input="editor.change({ name: ($event.target as HTMLInputElement).value })" /></AcornFormField></AcornInput>
          <AcornFormField label="Description">
            <AcornTextArea>
              <textarea class="skill-description-editor" rows="3" :value="editor.draft.description"
                @input="editor.change({ description: ($event.target as HTMLTextAreaElement).value })" />
            </AcornTextArea>
          </AcornFormField>
          <AcornInput>
            <AcornFormField label="Tags" help-text="Separate tags with commas.">
              <input type="text" :value="editor.draft.tagsText" @input="editor.change({ tagsText: ($event.target as HTMLInputElement).value })">
            </AcornFormField>
          </AcornInput>
          <AcornMarkdownEditor ref="playbook" :value="editor.draft.body" source-label="Playbook" :rows="6" :disabled="editor.busy" @markdown-editor-input="bodyInput" />
          <section v-if="editor.draft.required_tools.length" aria-label="Required tools"><AcornStack><AcornHeading size="sm"><h3>Required tools</h3></AcornHeading><AcornList><ul><li v-for="(tool,index) in editor.draft.required_tools" :key="index">{{ tool }}</li></ul></AcornList></AcornStack></section>
          <SkillFilesEditor :files="editor.draft.files" :disabled="editor.busy" @change="editor.change({ files: $event })" />
        </AcornStack></fieldset>
      </form></AcornForm>
    </AcornStack></AcornBox>
    <template #save-bar>
      <UnsavedChangesFooter v-if="!creating" placement="drawer" clear-label="Clear changes" :visible="dirty || editor.busy || Boolean(editor.recovery)"
        :form="formId" :busy="editor.busy" :disabled="!canSave" :clear-disabled="!canSave" :return-focus="heading" @clear="clear" />
    </template>
  </DrawerSaveViewport>
</template>
<style scoped>
.skill-editor-viewport { flex: 1; }
.skill-description-editor {
  max-block-size: calc(3lh + 2 * var(--acorn-form-control-multiline-padding-block) + 2px);
  overflow-y: auto;
  resize: none;
}
.skills-editor-fields { display: contents; }
.skills-editor-legend { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.skills-editor-actions { display: flex; gap: var(--acorn-space-sm); margin-inline-start: auto; }
</style>
