<script setup lang="ts">
import { ref } from 'vue';
import CreateDrawer from '../CreateDrawer.vue';
import SkillEditorPanel from './SkillEditorPanel.vue';
import type { SkillsEditorView } from '../../lib/skills-draft';

defineProps<{ editor: SkillsEditorView; returnFocus: HTMLElement | null }>();
const drawer = ref<InstanceType<typeof CreateDrawer> | null>(null);
const panel = ref<InstanceType<typeof SkillEditorPanel> | null>(null);
defineExpose({ focusHeading: () => drawer.value?.focusHeading() });
</script>
<template>
  <CreateDrawer ref="drawer" data-skill-import open title="New skill" heading-id="skill-import-heading"
    :form-id="panel?.formId ?? ''" submit-label="Save" close-aria-label="Close import"
    :busy="editor.busy" :submit-disabled="!panel?.canSave" :initial-focus="null" :return-focus="returnFocus"
    @close="!editor.busy && editor.close()">
    <SkillEditorPanel ref="panel" :editor="editor" :heading="null" />
  </CreateDrawer>
</template>
