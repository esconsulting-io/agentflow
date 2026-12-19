<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useId } from 'vue';
import {
  AcornBadge, AcornBox, AcornButton, AcornCard, AcornConfirmationDialog, AcornContentPreview, AcornContentSection,
  AcornDisclosure, AcornFileUpload, AcornForm, AcornFormField, AcornHeading, AcornInformationList, AcornInlineAlert, AcornInput, AcornList, AcornMarkdown,
  AcornMarkdownEditor, AcornMenu, AcornMenuItem, AcornSplitLayout, AcornStack, AcornTabs, AcornText, AcornTextArea, AcornTooltip,
} from '@esconsulting-io/acorn-ui-vue';
import type { MenuSelectDetail } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../../src/components/AppIcon.vue';
import DrawerRegion from '../../src/components/DrawerRegion.vue';
import CollectionDetailDrawer from '../../src/components/CollectionDetailDrawer.vue';
import DrawerSaveViewport from '../../src/components/settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../../src/components/settings/UnsavedChangesFooter.vue';
import SkillLeaveFlow from '../../src/components/skills/SkillLeaveFlow.vue';
import SkillsFileTree from '../../src/components/skills/SkillsFileTree.vue';
import { skillsDraftDirty, skillsDraftTags } from '../../src/lib/skills-draft';
import type { SkillsDraft } from '../../src/lib/skills-draft';
import { skillsFileLanguage } from '../../src/lib/skills-preview';
import { toolsActiveElement } from '../../src/lib/tools-focus';
import { primaryPath, skill } from './sample-skill';
import { readSupportFiles, supportFilePathError } from '../../src/lib/skills-support-files';

defineProps<{ returnFocus: HTMLElement | null }>();
const emit = defineEmits<{ close: [] }>();
const skillRecord = defineModel<SkillsDraft>('saved', { required: true });

const heading = ref<HTMLHeadingElement | null>(null);
const editButton = ref<HTMLButtonElement | null>(null);
const descriptionField = ref<HTMLTextAreaElement | null>(null);
const tagField = ref<HTMLInputElement | null>(null);
const editorHeading = ref<HTMLHeadingElement | null>(null);
const addFileButton = ref<HTMLButtonElement | null>(null);
const filePathField = ref<HTMLInputElement | null>(null);
const uploadHeading = ref<HTMLHeadingElement | null>(null);
const removalTrigger = ref<HTMLButtonElement | null>(null);
const detailsHeading = useId();
const tab = ref('overview');
const selected = ref(primaryPath);
const draft = shallowRef<SkillsDraft | null>(null);
const newTag = ref('');
const tagError = ref('');
const fileEntry = ref<'create' | 'upload' | null>(null);
const upload = shallowRef<AbortController | null>(null);
const uploadError = ref('');
const newPath = ref('');
const pathError = ref('');
const removalPath = ref('');
const leave = shallowRef<{ origin: HTMLElement | null } | null>(null);
const editing = computed(() => draft.value !== null);
const dirty = computed(() => draft.value !== null && skillsDraftDirty(draft.value, skillRecord.value));
const fillBody = computed(() => editing.value || tab.value === 'files');
const current = computed(() => draft.value ?? skillRecord.value);
const adding = computed(() => fileEntry.value !== null);
const tags = computed(() => skillsDraftTags(current.value));
const pendingTag = computed(() => newTag.value.trim());
const saveReason = computed(() => {
  if (adding.value) return 'Finish or cancel adding files before saving.';
  if (pendingTag.value) return 'Add or clear the new tag in Overview before saving.';
  return undefined;
});
const paths = computed(() => [primaryPath, ...Object.keys(current.value.files)]);
const isPlaybook = computed(() => selected.value === primaryPath);
const selectedContent = computed(() => isPlaybook.value ? current.value.body : current.value.files[selected.value] ?? '');
const language = computed(() => skillsFileLanguage(selected.value));
const information = computed(() => [
  ...skill.information,
  { label: 'Tags', value: tags.value },
  { label: 'Version', value: skill.version },
]);
const fileTreeWidth = 240;
const filePaneBounds = { primaryMin: 192, companionMin: 448 };

function focusEditor() {
  const fileField = fileEntry.value === 'create' ? filePathField.value : uploadHeading.value;
  const field = tab.value === 'overview' ? descriptionField.value : adding.value ? fileField : editorHeading.value;
  field?.focus();
}

function revealFileControl(event: FocusEvent) {
  const control = event.composedPath()[0];
  if (!editing.value || !(control instanceof HTMLElement)) return;
  requestAnimationFrame(() => {
    if (toolsActiveElement() === control) control.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
}

async function beginEditing() {
  draft.value = skillRecord.value;
  await nextTick();
  focusEditor();
}

function change(patch: Partial<SkillsDraft>) {
  if (draft.value) draft.value = { ...draft.value, ...patch };
}

function resetTagEntry() {
  newTag.value = '';
  tagError.value = '';
}

function addTag() {
  const tag = pendingTag.value;
  if (!draft.value || !tag) return;
  if (tag.includes(',')) tagError.value = 'Enter one tag without commas.';
  else if (tags.value.includes(tag)) tagError.value = 'This tag already exists. Enter a different tag.';
  else {
    change({ tagsText: [...tags.value, tag].join(', ') });
    resetTagEntry();
  }
  tagField.value?.focus();
}

async function removeTag(index: number) {
  change({ tagsText: tags.value.filter((_tag, position) => position !== index).join(', ') });
  tagError.value = '';
  await nextTick();
  tagField.value?.focus();
}

function resetFileEntry() {
  upload.value?.abort();
  upload.value = null;
  uploadError.value = '';
  fileEntry.value = null;
  newPath.value = '';
  pathError.value = '';
}
onBeforeUnmount(() => upload.value?.abort());

async function clearChanges() {
  draft.value = skillRecord.value;
  resetTagEntry();
  resetFileEntry();
  if (!paths.value.includes(selected.value)) selected.value = primaryPath;
  await nextTick();
  focusEditor();
}

async function finishEditing() {
  draft.value = null;
  resetTagEntry();
  resetFileEntry();
  await nextTick();
  editButton.value?.focus({ preventScroll: true });
}

function save() {
  if (!draft.value || !dirty.value || saveReason.value) return;
  skillRecord.value = draft.value;
  void finishEditing();
}

function requestClose(origin?: HTMLElement) {
  if (dirty.value || pendingTag.value || newPath.value.trim() || upload.value) leave.value = { origin: origin ?? heading.value };
  else emit('close');
}

function decideLeave(discard: boolean) {
  leave.value = null;
  if (discard) emit('close');
}

function changeFile(value: string) {
  if (isPlaybook.value) change({ body: value });
  else change({ files: { ...current.value.files, [selected.value]: value } });
}

async function beginFileEntry(event: CustomEvent<MenuSelectDetail>) {
  const action = event.detail.value;
  if (!draft.value || adding.value || (action !== 'create' && action !== 'upload')) return;
  fileEntry.value = action;
  await nextTick();
  focusEditor();
}

async function cancelFileEntry() {
  resetFileEntry();
  await nextTick();
  addFileButton.value?.focus();
}

async function createFile() {
  const path = newPath.value.trim();
  pathError.value = supportFilePathError(path, paths.value, primaryPath);
  if (pathError.value) {
    filePathField.value?.focus();
    return;
  }
  await stageSupportFiles({ [path]: '' });
}

async function stageSupportFiles(files: Record<string, string>) {
  change({ files: { ...current.value.files, ...files } });
  selected.value = Object.keys(files)[0] ?? primaryPath;
  resetFileEntry();
  await nextTick();
  focusEditor();
}

async function uploadFiles(files: readonly File[]) {
  if (!draft.value || fileEntry.value !== 'upload' || upload.value || !files.length) return;
  const operation = new AbortController();
  upload.value = operation;
  uploadError.value = '';
  try {
    const contents = await readSupportFiles(files, paths.value, primaryPath, operation.signal);
    if (!operation.signal.aborted) await stageSupportFiles(contents);
  } catch (error) {
    if (!operation.signal.aborted) uploadError.value = error instanceof Error ? error.message : 'Couldn’t read the selected files.';
  } finally {
    if (upload.value === operation) upload.value = null;
  }
}

function requestRemoval(path: string, event: CustomEvent<MenuSelectDetail>) {
  if (!draft.value || path === primaryPath || !Object.hasOwn(draft.value.files, path) || event.detail.value !== 'remove') return;
  const menu = event.currentTarget;
  if (!(menu instanceof HTMLElement)) return;
  removalTrigger.value = menu.querySelector<HTMLButtonElement>('button[data-acorn-menu-trigger]');
  removalPath.value = path;
}

async function confirmRemoval(confirmed: boolean) {
  const path = removalPath.value;
  removalPath.value = '';
  if (!confirmed || !path || path === primaryPath || !Object.hasOwn(current.value.files, path)) return;
  const remaining = { ...current.value.files };
  delete remaining[path];
  change({ files: remaining });
  if (selected.value === path) selected.value = primaryPath;
  await nextTick();
  focusEditor();
}
</script>

<template>
  <CollectionDetailDrawer
    :label="skillRecord.name" dismiss-label="Close skill details" size="lg"
    :body-scroll="fillBody ? 'content' : 'drawer'"
    :initial-focus="heading" :return-focus="returnFocus" @close="requestClose"
  >
    <template #heading>
      <AcornHeading size="sm">
        <h2 ref="heading" data-acorn-drawer-title tabindex="-1">
          <AppIcon name="page.skills" data-acorn-heading-icon /><span>{{ skillRecord.name }}</span>
        </h2>
      </AcornHeading>
    </template>
    <template #actions>
      <AcornButton v-if="!editing" variant="secondary" size="sm">
        <button ref="editButton" type="button" @click="beginEditing">
          <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit skill
        </button>
      </AcornButton>
      <AcornButton v-else-if="!dirty && !saveReason" variant="secondary" size="sm">
        <button type="button" @click="finishEditing">Done editing</button>
      </AcornButton>
    </template>

    <DrawerSaveViewport class="skill-drawer-viewport" :class="{ 'skill-drawer-viewport-fill': fillBody }"
      :floating="editing" label="Skill editor">
      <AcornTabs :value="tab" class="surface-tabs" :class="{ 'surface-tabs-fill': tab === 'files' }" label="Skill sections"
        @tabs-change-request="tab = $event.detail.value ?? 'overview'">
        <div data-acorn-tabs-list="underline" class="skill-tab-list">
          <button type="button" data-acorn-tabs-tab="overview">Overview</button>
          <button type="button" data-acorn-tabs-tab="files">Files · {{ paths.length }}</button>
        </div>
        <div data-acorn-tabs-panels class="skill-tab-panels">
          <section data-acorn-tabs-panel="overview">
            <DrawerRegion rail-label="Skill details">
                <AcornForm v-if="draft" layout="vertical" control-size="md">
                  <form aria-label="Skill metadata" @submit.prevent>
                    <AcornFormField label="Description">
                      <AcornTextArea>
                        <textarea ref="descriptionField" rows="3" :value="draft.description"
                          @input="change({ description: ($event.target as HTMLTextAreaElement).value })" />
                      </AcornTextArea>
                    </AcornFormField>
                  </form>
                </AcornForm>
                <section v-else aria-label="Skill playbook">
                  <AcornContentSection body-surface="framed">
                    <AcornDisclosure :label="primaryPath" variant="surface" summary-width="full" content-gap="--acorn-space-md">
                      <AppIcon slot="leading" name="page.files" />
                      <AcornText v-if="skillRecord.description" slot="description" size="sm" tone="secondary"><span>{{ skillRecord.description }}</span></AcornText>
                      <AcornMarkdown typography="ui" :content="skillRecord.body" :heading-level="3" />
                    </AcornDisclosure>
                  </AcornContentSection>
                </section>

                            <div v-if="editing" class="skill-tags">
                              <AcornList v-if="(draft?.tags ?? []).length" direction="inline">
                                <ul class="skill-tag-list" role="list" aria-label="Skill tags">
                                  <li v-for="(tag, index) in (draft?.tags ?? [])" :key="index + ':' + tag">
                                    <AcornBadge size="sm">
                                      <span v-if="editing" data-acorn-badge-primary><span data-acorn-badge-label>{{ tag }}</span></span>
                                      <span v-else>{{ tag }}</span>
                                      <button v-if="editing" type="button" data-acorn-badge-action :aria-label="`Remove tag ${tag}`" @click="removeTag(index)">
                                        <AppIcon name="action.close" />
                                      </button>
                                    </AcornBadge>
                                  </li>
                                </ul>
                              </AcornList>
                              <AcornText v-else-if="!editing" size="md"><span>None</span></AcornText>
                              <AcornForm v-if="editing" layout="vertical" control-size="sm">
                                <form class="skill-tag-entry" aria-label="Add a tag" @submit.prevent="addTag">
                                  <AcornInput>
                                    <AcornFormField label="Tag name" label-visibility="visually-hidden" :error-message="tagError">
                                      <input :ref="element => tagField = element as HTMLInputElement | null" v-model="newTag" type="text"
                                        placeholder="Add a tag" :aria-invalid="tagError ? 'true' : undefined" @input="tagError = ''" />
                                    </AcornFormField>
                                  </AcornInput>
                                  <AcornButton class="skill-add-tag" variant="secondary" size="sm" icon-only>
                                    <button type="submit" aria-label="Add tag" :disabled="!pendingTag">
                                      <AppIcon name="action.add" data-acorn-button-icon="start" />
                                    </button>
                                  </AcornButton>
                                </form>
                              </AcornForm>
                            </div>
                <template v-if="!editing" #rail>
                  <AcornStack gap="--acorn-space-md">
                    <AcornHeading size="sm"><h3 :id="detailsHeading">Skill details</h3></AcornHeading>
                    <AcornInformationList layout="stacked" separators="none" value-width="full">
                      <dl>
                        <div v-for="field in information" :key="field.label">
                          <dt><AcornText size="sm" tone="secondary"><span>{{ field.label }}</span></AcornText></dt>
                          <dd>
                            <AcornText size="md"><span>{{ Array.isArray(field.value) ? field.value.join(', ') || 'None' : field.value }}</span></AcornText>
                          </dd>
                        </div>
                      </dl>
                    </AcornInformationList>
                  </AcornStack>
                </template>
            </DrawerRegion>
          </section>

          <section data-acorn-tabs-panel="files" class="skill-files-panel">
            <DrawerRegion fill class="skill-files-inset">
              <AcornCard body-inset="flush" class="skill-files-frame">
                <AcornSplitLayout view="split" :primary-size="fileTreeWidth" :bounds="filePaneBounds" :resizable="false"
                  primary-label="File tree" :companion-label="editing ? 'File editor' : 'File preview'">
                  <template #primary>
                    <div class="skill-file-navigation" @focusin="revealFileControl">
                      <AcornStack gap="--acorn-space-sm">
                        <AcornMenu v-if="editing" label="Add file" placement="bottom-start" @menu-select="beginFileEntry">
                          <AcornTooltip>
                            <AcornButton variant="secondary" size="sm">
                              <button ref="addFileButton" type="button" data-acorn-menu-trigger :aria-disabled="adding ? 'true' : undefined">
                                Add file<AppIcon name="action.dropdown" data-acorn-button-icon="end" />
                              </button>
                            </AcornButton>
                            <template #content><span>{{ adding ? 'Finish or cancel adding files first.' : '' }}</span></template>
                          </AcornTooltip>
                          <div data-acorn-menu-content hidden>
                            <AcornMenuItem value="upload"><AppIcon name="action.upload" /><span>Upload files</span></AcornMenuItem>
                            <AcornMenuItem value="create"><AppIcon name="page.files" /><span>Create blank file</span></AcornMenuItem>
                          </div>
                        </AcornMenu>
                        <SkillsFileTree :paths="paths" :primary-path="primaryPath" :selected="selected" :inert="adding"
                          label="Skill files" @select="selected = $event">
                          <template v-if="editing" #file-actions="{ path }">
                            <AcornMenu v-if="path !== primaryPath" :label="`Actions for ${path}`" placement="bottom-end" @menu-select="requestRemoval(path, $event)">
                              <AcornButton variant="ghost" size="icon-sm">
                                <button type="button" data-acorn-menu-trigger :aria-label="`More actions for ${path}`">
                                  <AppIcon name="action.more" data-acorn-button-icon="start" />
                                </button>
                              </AcornButton>
                              <div data-acorn-menu-content hidden>
                                <AcornMenuItem value="remove" destructive>
                                  <AppIcon name="action.remove" /><span>Remove file</span>
                                </AcornMenuItem>
                              </div>
                            </AcornMenu>
                          </template>
                        </SkillsFileTree>
                      </AcornStack>
                    </div>
                  </template>
                  <template #companion>
                    <div v-if="editing" class="skill-file-editor" @focusin="revealFileControl">
                      <AcornForm v-if="fileEntry === 'create'" layout="vertical" control-size="md">
                        <form aria-label="New support file" @submit.prevent="createFile">
                          <AcornStack>
                            <AcornHeading size="sm"><h3>New support file</h3></AcornHeading>
                            <AcornInput>
                              <AcornFormField label="File path" help-text="Use a relative path such as references/example.md." :error-message="pathError">
                                <input ref="filePathField" v-model="newPath" type="text" dir="ltr" :aria-invalid="pathError ? 'true' : undefined" @input="pathError = ''" />
                              </AcornFormField>
                            </AcornInput>
                            <div class="skill-file-actions">
                              <AcornButton variant="secondary" size="sm"><button type="button" @click="cancelFileEntry">Cancel</button></AcornButton>
                              <AcornButton variant="primary" size="sm"><button type="submit">Create file</button></AcornButton>
                            </div>
                          </AcornStack>
                        </form>
                      </AcornForm>
                      <AcornStack v-else-if="fileEntry === 'upload'">
                        <AcornHeading size="sm"><h3 ref="uploadHeading" tabindex="-1">Upload support files</h3></AcornHeading>
                        <AcornInlineAlert v-if="uploadError" tone="critical" announcement="assertive">
                          <div data-acorn-inline-alert-message>{{ uploadError }}</div>
                        </AcornInlineAlert>
                        <AcornFileUpload variant="area" label="Choose files" description="Drop UTF-8 text files here."
                          @file-upload-select-request="uploadFiles($event.detail.files)">
                          <input type="file" data-acorn-file-upload-input aria-label="Choose files" multiple :disabled="Boolean(upload)" />
                        </AcornFileUpload>
                        <AcornText v-if="upload" role="status" size="sm"><p>Reading files…</p></AcornText>
                        <div class="skill-file-actions">
                          <AcornButton variant="secondary" size="sm"><button type="button" @click="cancelFileEntry">Cancel</button></AcornButton>
                        </div>
                      </AcornStack>
                      <AcornStack v-else class="skill-file-document">
                        <AcornHeading size="sm"><h3 ref="editorHeading" class="skill-file-heading" tabindex="-1">{{ selected }}</h3></AcornHeading>
                        <div class="skill-file-document-field">
                          <AcornMarkdownEditor v-if="language === 'markdown'" :key="selected" :value="selectedContent"
                            source-label="Contents" @markdown-editor-input="changeFile($event.detail.value)" />
                          <AcornFormField v-else label="File contents">
                            <AcornTextArea>
                              <textarea dir="ltr" spellcheck="false" :value="selectedContent"
                                @input="changeFile(($event.target as HTMLTextAreaElement).value)" />
                            </AcornTextArea>
                          </AcornFormField>
                        </div>
                      </AcornStack>
                    </div>
                    <div v-else class="skill-file-reader">
                      <AcornContentPreview :key="selected" class="skill-file-preview" variant="header" :label="selected"
                        :source="selectedContent" :source-language="language" expansion="host" expanded>
                        <div v-if="language === 'markdown'" data-acorn-content-preview-rendered>
                          <AcornMarkdown typography="ui" :content="selectedContent" :heading-level="3" />
                        </div>
                      </AcornContentPreview>
                    </div>
                  </template>
                </AcornSplitLayout>
              </AcornCard>
            </DrawerRegion>
          </section>
        </div>
      </AcornTabs>
      <template #save-bar>
        <UnsavedChangesFooter :visible="dirty" :busy="false" :disabled="Boolean(saveReason)" :clear-disabled="false"
          :save-reason="saveReason"
          :return-focus="focusEditor" placement="drawer" save-label="Save changes" clear-label="Reset draft"
          @save="save" @clear="clearChanges" />
      </template>
    </DrawerSaveViewport>
  </CollectionDetailDrawer>

  <SkillLeaveFlow v-if="leave" :name="skillRecord.name" :return-target="leave.origin" @decide="decideLeave" />
  <Teleport to="body">
    <AcornConfirmationDialog :open="Boolean(removalPath)" :final-focus-element="removalTrigger"
      @confirmation-action="confirmRemoval($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove file?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Remove {{ removalPath }} from this draft? Save the skill to apply the change.</p></AcornText></AcornBox>
        </div>
        <footer class="skill-file-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>

<style scoped>
.skill-tab-list { margin-inline: var(--acorn-space-md); }

.skill-drawer-viewport-fill { block-size: 100%; }

.skill-drawer-viewport-fill:not(.drawer-save-viewport) > :deep(.drawer-save-scroller) { block-size: 100%; }

.skill-tab-panels { container-type: inline-size; }


.skill-tags {
  display: grid;
  gap: var(--acorn-space-xs);
}

.skill-tag-list { gap: var(--acorn-space-xs); }

.skill-tag-entry {
  --acorn-form-field-row-gap: var(--acorn-space-xs);

  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: var(--acorn-space-xs);
}

.skill-add-tag { margin-block-start: var(--acorn-form-field-row-gap); }

.skill-files-panel, .skill-files-inset, .skill-files-frame { block-size: 100%; }

.skill-files-inset { box-sizing: border-box; }

.skill-files-frame {
  display: grid;
  grid-template-rows: minmax(0, 1fr);
  overflow: clip;
}

.skill-file-reader {
  min-inline-size: 0;
  padding-inline: var(--acorn-space-md);
}
.skill-file-navigation {
  padding: var(--acorn-space-sm);
  overflow: auto;
  overscroll-behavior: contain;
}

.skill-file-editor {
  min-inline-size: 0;
  padding: var(--acorn-space-md);
  overflow: auto;
  overscroll-behavior: contain;
}

.skill-file-document { block-size: 100%; }

.skill-file-document-field {
  --skill-file-label-space: calc(var(--acorn-form-field-line-height, var(--acorn-text-sm-line-height)) + var(--acorn-form-field-row-gap));

  container-type: size;
  flex: 1;
  min-block-size: calc(var(--acorn-form-control-md-min-block-size) + var(--skill-file-label-space));
}

.skill-file-document-field :deep(textarea) {
  block-size: calc(100cqh - var(--skill-file-label-space));
  overscroll-behavior: contain;
  resize: none;
}

.skill-file-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--acorn-space-sm);
}

.skill-file-heading { overflow-wrap: anywhere; }

.skill-file-preview {
  --acorn-content-preview-background: var(--acorn-app-surface-background);
  --acorn-content-preview-foreground: var(--acorn-app-foreground);
}

.skill-file-preview :deep([data-acorn-content-preview-expand-wrap]) { display: none; }

@container (min-width: 41rem) {

}

@media (max-height: 22rem) {
  .skill-drawer-viewport.drawer-save-viewport {
    display: block;
    overflow: auto;
  }

  .skill-drawer-viewport.drawer-save-viewport > :deep(.drawer-save-scroller) {
    overflow: visible;
    padding-block-end: 0;
    scroll-padding-block-end: 0;
  }

  .skill-drawer-viewport.drawer-save-viewport > :deep(.drawer-save-overlay) {
    position: static;
    margin-inline: var(--acorn-space-md);
    margin-block-end: var(--acorn-space-md);
  }

  .skill-drawer-viewport.drawer-save-viewport .surface-tabs-fill { block-size: auto; }
  .skill-drawer-viewport.drawer-save-viewport .skill-files-panel { block-size: 26rem; }
}
</style>
