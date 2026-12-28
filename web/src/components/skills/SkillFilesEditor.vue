<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from 'vue';
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornEmptyState, AcornFormField, AcornInput, AcornStack, AcornTextArea } from '@es-agentflow/acorn-ui-vue';
import type { ConfirmationDialogActionDetail } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import SkillsFileTree from './SkillsFileTree.vue';
import { skillsFilePathError } from '../../lib/skills-files';
const props = defineProps<{ files: Record<string,string>; disabled?: boolean }>();
const emit = defineEmits<{ change: [files: Record<string,string>] }>();
const paths = shallowRef(Object.keys(props.files)), selected = ref<string | null>(paths.value[0] ?? null);
const adding = ref(false), path = ref(''), error = ref(''), removalOpen = ref(false), removalPath = ref<string | null>(null);
const pathInput = ref<HTMLInputElement | null>(null), contentInput = ref<HTMLTextAreaElement | null>(null), addButton = ref<HTMLButtonElement | null>(null), removeButton = ref<HTMLButtonElement | null>(null);
watch(() => props.files, files => {
  const keys = Object.keys(files);
  if (JSON.stringify(keys) !== JSON.stringify(paths.value)) paths.value = keys;
  if (!selected.value || !Object.hasOwn(files, selected.value)) selected.value = keys[0] ?? null;
});
const content = computed(() => selected.value ? props.files[selected.value] ?? '' : '');
async function openAdd() { if (props.disabled) return;adding.value = true;path.value = '';error.value = '';await nextTick();pathInput.value?.focus({ preventScroll: true }); }
async function cancelAdd() { adding.value = false;path.value = '';error.value = '';await nextTick();addButton.value?.focus({ preventScroll: true }); }
async function createFile() {
  if (props.disabled) return;
  error.value = skillsFilePathError(path.value, props.files);
  if (error.value) { await nextTick();pathInput.value?.focus({ preventScroll: true });return; }
  const value = path.value.trim();selected.value = value;adding.value = false;path.value = '';error.value = '';
  emit('change', { ...props.files, [value]: '' });await nextTick();contentInput.value?.focus({ preventScroll: true });
}
function changeContent(event: Event) {
  if (props.disabled || !selected.value) return;
  emit('change', { ...props.files, [selected.value]: (event.target as HTMLTextAreaElement).value });
}
function openRemoval() { if (props.disabled || !selected.value) return;removalPath.value = selected.value;removalOpen.value = true; }
async function removalAction(event: CustomEvent<ConfirmationDialogActionDetail>) {
  const target = removalPath.value;
  removalOpen.value = false;await nextTick();
  if (event.detail.action !== 'confirm' || props.disabled || !target || !Object.hasOwn(props.files, target)) return;
  const next = { ...props.files };delete next[target];emit('change', next);await nextTick();
  (contentInput.value ?? addButton.value)?.focus({ preventScroll: true });
}
</script>
<template>
  <section aria-label="Support files"><AcornStack>
    <AcornHeading size="sm"><h3>Support files</h3></AcornHeading>
    <SkillsFileTree v-if="paths.length" :paths="paths" :selected="selected" @select="!disabled && (selected = $event)" />
    <AcornEmptyState v-else :value="{ heading: 'No files yet', headingLevel: 4, description: 'Add a file to start editing this bundle.' }" />
    <AcornButton v-if="!adding" variant="secondary" size="sm"><button ref="addButton" type="button" :disabled="disabled" @click="openAdd">Add file</button></AcornButton>
    <div v-else role="group" aria-label="New file"><AcornStack>
      <AcornInput><AcornFormField label="New file path (required)" :error-message="error"><input ref="pathInput" dir="ltr" aria-required="true" :value="path" :disabled="disabled" :aria-invalid="error ? 'true' : undefined" placeholder="path/to/file.txt" @input="path = ($event.target as HTMLInputElement).value;error = ''" @keydown.enter.prevent="createFile" /></AcornFormField></AcornInput>
      <div class="skills-file-actions">
        <AcornButton variant="secondary" size="sm"><button type="button" :disabled="disabled" @click="cancelAdd">Cancel</button></AcornButton>
        <AcornButton variant="primary" size="sm"><button type="button" :disabled="disabled" @click="createFile">Create</button></AcornButton>
      </div>
    </AcornStack></div>
    <template v-if="selected">
      <AcornTextArea><AcornFormField :label="`Contents of ${selected}`"><textarea ref="contentInput" dir="ltr" :value="content" :disabled="disabled" rows="10" spellcheck="false" @input="changeContent" /></AcornFormField></AcornTextArea>
      <AcornButton variant="destructive" size="sm"><button ref="removeButton" type="button" :disabled="disabled" @click="openRemoval">Remove file</button></AcornButton>
    </template>
  </AcornStack></section>
  <Teleport to="body"><AcornConfirmationDialog :open="removalOpen" :final-focus-element="removeButton" @confirmation-action="removalAction">
    <section data-acorn-confirmation-dialog-content>
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove file?</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Remove {{ removalPath }} from this draft? Save the skill to apply the change.</p></AcornText></AcornBox></div>
      <footer class="skills-file-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove</button></AcornButton></footer>
    </section>
  </AcornConfirmationDialog></Teleport>
</template>
<style scoped>
.skills-file-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: var(--acorn-space-sm); }
</style>
