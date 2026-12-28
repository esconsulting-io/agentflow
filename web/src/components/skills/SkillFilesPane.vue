<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import {
  AcornBox, AcornButton, AcornCard, AcornConfirmationDialog, AcornFileBrowser, AcornFileUpload, AcornForm, AcornFormField,
  AcornHeading, AcornInlineAlert, AcornInput, AcornMarkdownEditor, AcornMenu, AcornMenuItem,
  AcornStack, AcornText, AcornTextArea, AcornTooltip,
} from '@es-agentflow/acorn-ui-vue';
import type { AcornFileBrowserRef, MenuSelectDetail } from '@es-agentflow/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import LoadingStatus from '../LoadingStatus.vue';
import SkillFilename from './SkillFilename.vue';
import FileContentPreview from '../FileContentPreview.vue';
import SkillsFileTree from './SkillsFileTree.vue';
import { skillsFileLanguage } from '../../lib/skills-preview';
import { readSupportFiles, supportFilePathError } from '../../lib/skills-support-files';
import { toolsActiveElement } from '../../lib/tools-focus';
import type { SkillsCompanionView } from '../../lib/skills';

type FileSource = { view: SkillsCompanionView; draft?: never } | { view?: never; draft: { body: string; files: Record<string, string> } };
const props = defineProps<FileSource & { paths: readonly string[]; primaryPath: string; playbookRendered?: string; playbookHeadingLevel?: number }>();
const emit = defineEmits<{ 'pending-change': [pending: boolean]; 'entry-change': [open: boolean] }>();
const fileBrowser = ref<AcornFileBrowserRef | null>(null);
const editorHeading = ref<HTMLHeadingElement | null>(null);
const addFileButton = ref<HTMLButtonElement | null>(null);
const filePathField = ref<HTMLInputElement | null>(null);
const uploadHeading = ref<HTMLHeadingElement | null>(null);
const removalTrigger = ref<HTMLButtonElement | null>(null);
const selected = ref(props.primaryPath);
const fileEntry = ref<'create' | 'upload' | null>(null);
const upload = shallowRef<AbortController | null>(null);
const uploadError = ref('');
const newPath = ref('');
const pathError = ref('');
const removalPath = ref('');
const markdownKey = ref(0);

const editor = computed(() => props.view?.editor);
const disabled = computed(() => Boolean(editor.value?.busy));
const adding = computed(() => fileEntry.value !== null);
const isPlaybook = computed(() => selected.value === props.primaryPath);
const language = computed(() => skillsFileLanguage(selected.value));
const pendingInput = computed(() => Boolean(newPath.value.trim() || upload.value));

const fileState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle');
const fileContent = ref('');
const selectedContent = computed(() => {
  if (isPlaybook.value) return editor.value?.draft.body ?? props.draft?.body ?? props.view?.detail?.body ?? '';
  const local = editor.value?.draft ?? props.draft;
  return local ? local.files[selected.value] : fileContent.value;
});
let request: AbortController | null = null;

async function readFile() {
  request?.abort();
  request = null;
  const path = selected.value;
  if (!props.view || editor.value || isPlaybook.value || !props.paths.includes(path)) {
    fileState.value = 'idle';
    return;
  }

  const current = request = new AbortController();
  fileState.value = 'loading';
  try {
    const content = await props.view.readFile(path, current.signal);
    if (current.signal.aborted) return;
    fileContent.value = content;
    fileState.value = 'ready';
  } catch {
    if (!current.signal.aborted) fileState.value = 'error';
  }
}

watch([selected, () => editor.value?.token, () => props.view?.detail?.revision], readFile);
watch(() => props.paths, paths => {
  if (!paths.includes(selected.value)) selected.value = props.primaryPath;
});
watch(() => editor.value?.token, () => {
  resetFileEntry();
  removalPath.value = '';
});
watch(pendingInput, pending => emit('pending-change', pending), { flush: 'sync' });
watch(adding, open => emit('entry-change', open), { flush: 'sync' });

onBeforeUnmount(() => {
  request?.abort();
  upload.value?.abort();
});

function focusEditor() {
  fileBrowser.value?.element?.showPreview();
  const target = fileEntry.value === 'create' ? filePathField.value : fileEntry.value === 'upload' ? uploadHeading.value : editorHeading.value;
  target?.focus({ preventScroll: true });
}

function revealFileControl(event: FocusEvent) {
  const control = event.composedPath()[0];
  if (!editor.value || !(control instanceof HTMLElement)) return;
  requestAnimationFrame(() => {
    if (toolsActiveElement() === control) control.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
}

function selectFile(path: string) {
  if (selected.value === path && fileState.value === 'error') void readFile();
  else selected.value = path;
  fileBrowser.value?.element?.showPreview();
}

function changeFile(value: string) {
  const active = editor.value;
  if (!active) return;
  if (isPlaybook.value) active.change({ body: value });
  else active.change({ files: { ...active.draft.files, [selected.value]: value } });
}

function resetFileEntry() {
  upload.value?.abort();
  upload.value = null;
  uploadError.value = '';
  fileEntry.value = null;
  newPath.value = '';
  pathError.value = '';
}

function reset() {
  resetFileEntry();
  markdownKey.value++;
}

async function beginFileEntry(event: CustomEvent<MenuSelectDetail>) {
  const action = event.detail.value;
  if (disabled.value || adding.value || (action !== 'create' && action !== 'upload')) return;
  fileEntry.value = action;
  await nextTick();
  focusEditor();
}

async function cancelFileEntry() {
  resetFileEntry();
  await nextTick();
  fileBrowser.value?.element?.focusFiles();
  addFileButton.value?.focus();
}

async function createFile() {
  if (disabled.value) return;
  const path = newPath.value.trim();
  pathError.value = supportFilePathError(path, props.paths, props.primaryPath);
  if (pathError.value) {
    filePathField.value?.focus();
    return;
  }
  await stageSupportFiles({ [path]: '' });
}

async function stageSupportFiles(files: Record<string, string>) {
  const active = editor.value;
  if (!active || active.busy) return;
  active.change({ files: { ...active.draft.files, ...files } });
  selected.value = Object.keys(files)[0] ?? props.primaryPath;
  resetFileEntry();
  await nextTick();
  focusEditor();
}

async function uploadFiles(files: readonly File[]) {
  const owner = editor.value;
  if (!owner || owner.busy || fileEntry.value !== 'upload' || upload.value || !files.length) return;
  const operation = new AbortController();
  upload.value = operation;
  uploadError.value = '';
  try {
    const contents = await readSupportFiles(files, props.paths, props.primaryPath, operation.signal);
    if (!operation.signal.aborted && editor.value?.token === owner.token) await stageSupportFiles(contents);
  } catch (error) {
    if (!operation.signal.aborted) uploadError.value = error instanceof Error ? error.message : 'Couldn’t read the selected files.';
  } finally {
    if (upload.value === operation) upload.value = null;
  }
}

function requestRemoval(path: string, event: CustomEvent<MenuSelectDetail>) {
  const active = editor.value;
  if (!active || active.busy || path === props.primaryPath || !Object.hasOwn(active.draft.files, path) || event.detail.value !== 'remove') return;
  const menu = event.currentTarget;
  if (!(menu instanceof HTMLElement)) return;
  removalTrigger.value = menu.querySelector<HTMLButtonElement>('button[data-acorn-menu-trigger]');
  removalPath.value = path;
}

async function confirmRemoval(confirmed: boolean) {
  const path = removalPath.value;
  removalPath.value = '';
  const active = editor.value;
  if (!confirmed || !active || active.busy || !Object.hasOwn(active.draft.files, path)) return;
  const remaining = { ...active.draft.files };
  delete remaining[path];
  active.change({ files: remaining });
  await nextTick();
  focusEditor();
}

defineExpose({ reset, focusEditor });
</script>

<template>
  <DrawerRegion fill :flush="!!draft" class="skill-files-inset">
    <slot name="notice" />
    <AcornCard body-inset="flush" class="skill-files-frame">
      <AcornFileBrowser ref="fileBrowser" :preview-locked="adding">
        <template #files>
          <div class="skill-file-navigation" @focusin="revealFileControl">
            <AcornStack>
              <AcornMenu v-if="editor" label="Add file" placement="bottom-start" @menu-select="beginFileEntry">
                <AcornTooltip>
                  <AcornButton variant="secondary" size="sm">
                    <button ref="addFileButton" type="button" data-acorn-menu-trigger :disabled="disabled" :aria-disabled="adding ? 'true' : undefined">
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
                label="Skill files" @select="selectFile">
                <template v-if="editor" #file-actions="{ path }">
                  <AcornMenu v-if="path !== primaryPath" :label="`Actions for ${path}`" placement="bottom-end" @menu-select="requestRemoval(path, $event)">
                    <AcornButton variant="ghost" size="icon-sm">
                      <button type="button" data-acorn-menu-trigger :disabled="disabled" :aria-label="`More actions for ${path}`">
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
        <template #preview>
          <div v-if="editor" class="skill-file-editor" @focusin="revealFileControl">
            <AcornForm v-if="fileEntry === 'create'" layout="vertical" control-size="md">
              <form aria-label="New support file" @submit.prevent="createFile">
                <AcornStack>
                  <AcornHeading size="sm"><h3>New support file</h3></AcornHeading>
                  <AcornInput>
                    <AcornFormField label="File path (required)" help-text="Use a relative path such as references/example.md." :error-message="pathError">
                      <input ref="filePathField" v-model="newPath" type="text" dir="ltr" aria-required="true" :aria-invalid="pathError ? 'true' : undefined" @input="pathError = ''" />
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
              <AcornHeading size="sm">
                <h3 ref="editorHeading" tabindex="-1" :aria-label="selected"><SkillFilename :name="selected" /></h3>
              </AcornHeading>
                <div class="skill-file-document-field">
                <AcornMarkdownEditor v-if="language === 'markdown'" :key="selected + markdownKey" :value="selectedContent"
                  :source-label="isPlaybook ? 'Playbook' : 'File contents'" :disabled="disabled" @markdown-editor-input="changeFile($event.detail.value)" />
                <AcornFormField v-else label="File contents">
                  <AcornTextArea>
                    <textarea dir="ltr" spellcheck="false" :value="selectedContent" :disabled="disabled"
                      @input="changeFile(($event.target as HTMLTextAreaElement).value)" />
                  </AcornTextArea>
                </AcornFormField>
              </div>
            </AcornStack>
          </div>
          <div v-else class="skill-file-reader" :aria-busy="fileState === 'loading' || undefined">
            <LoadingStatus v-if="fileState === 'loading'" message="Loading file…" />
          <AcornInlineAlert v-else-if="fileState === 'error'" tone="critical" announcement="assertive">
            <div data-acorn-inline-alert-message><p>Couldn’t load {{ selected }}.</p></div>
            <div data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm"><button type="button" @click="readFile">Retry loading file</button></AcornButton>
            </div>
          </AcornInlineAlert>
          <FileContentPreview v-else :key="selected" :title="selected" :content="selectedContent" :language="language"
            :rendered-markdown="isPlaybook ? playbookRendered : undefined"
            :heading-level="isPlaybook ? playbookHeadingLevel ?? 3 : 3" markdown-typography="ui" />
          </div>
        </template>
      </AcornFileBrowser>
    </AcornCard>
  </DrawerRegion>

  <Teleport to="body">
    <AcornConfirmationDialog :open="Boolean(removalPath)" :final-focus-element="removalTrigger"
      @confirmation-action="confirmRemoval($event.detail.action === 'confirm')">
      <section data-acorn-confirmation-dialog-content>
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove file?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body>
          <AcornBox>
            <AcornText size="sm"><p data-acorn-confirmation-dialog-message>Remove {{ removalPath }} from the draft. Saving your changes deletes the file from the skill.</p></AcornText>
          </AcornBox>
        </div>
        <footer class="skill-file-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove file</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </Teleport>
</template>

<style scoped>
.skill-files-inset {
  display: flex;
  flex-direction: column;
  gap: var(--acorn-space-md);
}

.skill-files-frame {
  flex: 1;
  min-block-size: 0;
  display: grid;
  grid-template-rows: minmax(0, 1fr);
  overflow: clip;
}

.skill-file-reader {
  display: flex;
  flex-direction: column;
  min-inline-size: 0;
  min-block-size: 0;
  padding-inline: var(--acorn-space-md);
  overflow: auto;
  overscroll-behavior: contain;
}
.skill-file-navigation {
  max-block-size: 100%;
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
  --skill-file-label-space: calc(var(--acorn-text-sm-line-height) + var(--acorn-form-field-row-gap));

  container-type: size;
  flex: 1;
  min-block-size: calc(var(--acorn-form-control-md-min-block-size) + var(--skill-file-label-space));
}

.skill-file-document-field > * {
  /* stylelint-disable-next-line acorn/theme-scale -- Both file editors use the remaining pane height below their label. The minimum depends on this container's height. */
  --acorn-form-control-md-min-block-size: calc(100cqh - var(--skill-file-label-space));
}

.skill-file-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--acorn-space-sm);
}

</style>
