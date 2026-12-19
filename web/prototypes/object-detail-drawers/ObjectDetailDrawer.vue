<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, useId } from 'vue';
import { AcornButton, AcornContentPreview, AcornContentSection, AcornHeading, AcornMarkdown } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../../src/components/AppIcon.vue';
import CollectionDetailDrawer from '../../src/components/CollectionDetailDrawer.vue';
import ArtifactTypePreview from '../../src/components/artifacts/ArtifactTypePreview.vue';
import DrawerSaveViewport from '../../src/components/settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../../src/components/settings/UnsavedChangesFooter.vue';
import SkillsFileTree from '../../src/components/skills/SkillsFileTree.vue';
import { skillsFileLanguage } from '../../src/lib/skills-preview';
import { fieldsFor } from './detail-edits';
import type { DetailEdits } from './detail-edits';
import type { Catalog, DetailRecord } from './records';
import ObjectDetailContent from './ObjectDetailContent.vue';
import DrawerRegion from '../../src/components/DrawerRegion.vue';
import DrawerCompanionPanel from '../../src/components/DrawerCompanionPanel.vue';

const props = defineProps<{ record: DetailRecord; icon: Catalog['icon']; returnFocus: HTMLElement | null; saveLabel: string }>();
const emit = defineEmits<{ close: []; save: [edits: DetailEdits] }>();
const draft = defineModel<DetailEdits>('draft');

const heading = ref<HTMLHeadingElement | null>(null);
const editButton = ref<HTMLButtonElement | null>(null);
const content = ref<InstanceType<typeof ObjectDetailContent> | null>(null);
const formId = useId();
const filesHeadingId = useId();
const previewId = useId();
const previewOpen = ref(false);
const previewButton = ref<HTMLButtonElement | null>(null);
const files = computed<Readonly<Record<string, string>>>(() => props.record.files ?? {});
const filePaths = computed(() => Object.keys(files.value));
const selectedFile = ref(filePaths.value[0] ?? '');
const fileLanguage = computed(() => skillsFileLanguage(selectedFile.value));
const artifact = computed(() => props.record.preview);
const single = computed(() => !filePaths.value.length && !artifact.value);

const saved = computed(() => fieldsFor(props.record));
const editing = ref(Boolean(draft.value));
const skillDisplay = computed(() => !editing.value && filePaths.value.length > 0 && !artifact.value);
const initialValues = shallowRef({ ...(draft.value ?? saved.value) });
const nameError = ref('');
const detail = computed(() => ({
  record: props.record,
  editing: editing.value,
  values: draft.value ?? saved.value,
  settingsValues: editing.value ? initialValues.value : saved.value,
  nameError: nameError.value,
  formId,
  single: single.value,
  skillDisplay: skillDisplay.value,
}));
const saveBar = computed(() => ({
  form: formId,
  visible: editing.value && Boolean(draft.value),
  busy: false,
  disabled: false,
  clearDisabled: false,
  returnFocus: restoreEditorFocus,
  saveLabel: props.saveLabel,
  clearLabel: 'Clear changes',
}));

function restoreEditorFocus() {
  if (editing.value) content.value?.focusName();
  else editButton.value?.focus({ preventScroll: true });
}

async function beginEditing() {
  initialValues.value = { ...(draft.value ?? saved.value) };
  editing.value = true;
  await nextTick();
  restoreEditorFocus();
}

function change(values: Partial<DetailEdits>) {
  if (!editing.value) return;
  const next = { ...(draft.value ?? saved.value), ...values };
  if (next.name.trim()) nameError.value = '';
  draft.value = Object.entries(saved.value).some(([field, value]) => next[field as keyof DetailEdits] !== value)
    ? next : undefined;
}

async function finishEditing() {
  editing.value = false;
  nameError.value = '';
  draft.value = undefined;
  await nextTick();
  restoreEditorFocus();
}

function save() {
  if (!editing.value || !draft.value) return;
  if (!draft.value.name.trim()) {
    nameError.value = 'Enter a name.';
    content.value?.focusName();
    return;
  }
  emit('save', draft.value);
  void finishEditing();
}
</script>

<template>
  <CollectionDetailDrawer
    class="object-detail-drawer"
    :label="record.name" dismiss-label="Close details" :size="single ? 'md' : 'lg'"
    :companion-open="previewOpen" :companion-label="artifact ? 'Artifact preview' : 'File preview'"
    @close-companion="previewOpen = false"
    :initial-focus="heading" :return-focus="returnFocus" body-scroll="content" @close="emit('close')"
  >
    <template #heading>
      <AcornHeading size="sm">
        <h2 ref="heading" data-acorn-drawer-title tabindex="-1">
          <AppIcon :name="icon" data-acorn-heading-icon /><span>{{ record.name }}</span>
        </h2>
      </AcornHeading>
    </template>
    <template #actions>
      <AcornButton v-if="!single && !editing" variant="secondary" size="sm"><button ref="previewButton" type="button"
        :aria-expanded="previewOpen" :aria-controls="previewId" @click="previewOpen = true">{{ artifact ? 'Preview artifact' : 'Preview file' }}</button></AcornButton>
      <AcornButton v-if="(!editing || !draft) && !previewOpen" variant="secondary" size="sm">
        <button ref="editButton" type="button" @click="editing ? finishEditing() : beginEditing()">
          <AppIcon v-if="!editing" name="action.edit" data-acorn-button-icon="start" />
          {{ editing ? 'Done editing' : 'Edit details' }}
        </button>
      </AcornButton>
    </template>

    <DrawerSaveViewport label="Details and preview">
      <DrawerRegion>
        <ObjectDetailContent ref="content" v-bind="detail" @change="change" @save="save">
          <section v-if="selectedFile && !editing" :aria-labelledby="filesHeadingId">
            <AcornContentSection layout="stacked" body-surface="plain">
              <AcornHeading slot="heading" size="md"><h3 :id="filesHeadingId">Files</h3></AcornHeading>
              <SkillsFileTree :paths="filePaths" :selected="selectedFile" @select="selectedFile = $event" />
            </AcornContentSection>
          </section>
        </ObjectDetailContent>
      </DrawerRegion>
      <template #save-bar>
        <UnsavedChangesFooter placement="drawer" v-bind="saveBar" @clear="finishEditing" />
      </template>
    </DrawerSaveViewport>
    <template v-if="!single" #companion="{ compact }">
      <DrawerCompanionPanel :id="previewId" :open="previewOpen" :compact="compact"
        :title="artifact ? 'Artifact preview' : 'File preview'" :return-focus="() => previewButton" @close="previewOpen = false">
        <DrawerRegion>
          <ArtifactTypePreview v-if="artifact" :type="artifact" />
          <AcornContentPreview v-else-if="selectedFile" :key="selectedFile" class="object-skill-preview"
            variant="header" :label="selectedFile.split('/').at(-1) ?? selectedFile"
            :source="files[selectedFile]" :source-language="fileLanguage" expansion="host" expanded>
            <div v-if="fileLanguage === 'markdown'" data-acorn-content-preview-rendered>
              <AcornMarkdown :content="files[selectedFile]" :heading-level="3" />
            </div>
          </AcornContentPreview>
        </DrawerRegion>
      </DrawerCompanionPanel>
    </template>
  </CollectionDetailDrawer>
</template>

<style scoped>
.object-skill-preview {
  --acorn-content-preview-background: var(--acorn-app-subtle-background);
  --acorn-content-preview-foreground: var(--acorn-app-foreground);
}

.object-skill-preview :deep([data-acorn-content-preview-expand-wrap]) {
  display: none;
}

.object-skill-preview :deep([data-acorn-content-preview-frame]:has([data-acorn-content-preview-copy][title='Copied']) > [role='status']) {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  padding: 0;
  border: 0;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
</style>
