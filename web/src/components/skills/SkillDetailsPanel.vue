<script setup lang="ts">
import { vDrawerScrollFade } from '../../composables/drawer-scroll-fade';
import DrawerRegion from "../DrawerRegion.vue";
import { computed, nextTick, ref, shallowRef, watch } from 'vue';
import {
  AcornBox, AcornButton, AcornDisclosure, AcornForm, AcornFormField, AcornInlineAlert,
  AcornItem, AcornStack, AcornTabs, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import ResourceDetailSurface from '../ResourceDetailSurface.vue';
import FileContentPreview from '../FileContentPreview.vue';
import LoadingStatus from '../LoadingStatus.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import SkillFilesPane from './SkillFilesPane.vue';
import SkillDetailsNotice from './SkillDetailsNotice.vue';
import SkillDetailsInformation from './SkillDetailsInformation.vue';
import SkillTagsField from './SkillTagsField.vue';
import { skillsDraftDirty, skillsDraftTags } from '../../lib/skills-draft';
import { instructionsBody, instructionsLift } from '../../lib/skills-preview';
import type { SkillsCompanionView } from '../../lib/skills';

const props = defineProps<{ view: SkillsCompanionView; scoped?: boolean; assignment?: { drawerId: string; returnFocus?: HTMLElement | null } }>();
const emit = defineEmits<{ close: []; retry: [] }>();

const heading = ref<HTMLElement | null>(null);
const playbook = 'SKILL.md';
const tab = ref('overview');
const tagsInput = ref('');
const tagsField = shallowRef<InstanceType<typeof SkillTagsField> | null>(null);
const filesPane = ref<InstanceType<typeof SkillFilesPane> | null>(null);
const fileEntryOpen = ref(false);
const fileInputPending = ref(false);

const editor = computed(() => props.view.editor);
const editing = computed(() => editor.value?.mode === 'edit');
const dirty = computed(() => {
  const current = editor.value;
  return Boolean(current && skillsDraftDirty(current.draft, current.baseline));
});
const editorLocked = computed(() => Boolean(editor.value?.busy || editor.value?.recovery));
const pendingInput = computed(() => Boolean(tagsInput.value.trim() || fileInputPending.value));
const saveReason = computed(() => {
  if (fileEntryOpen.value) return 'Finish or cancel adding files before saving.';
  if (tagsInput.value.trim()) return 'Add or clear the new tag in Overview before saving.';
  return undefined;
});
const isClean = computed(() => !dirty.value && !editorLocked.value && !saveReason.value);
const filePaths = computed<string[]>((previous) => {
  const paths = editor.value ? Object.keys(editor.value.draft.files) : props.view.detail?.files.map(file => file.path) ?? [];
  const next = paths.includes(playbook) ? paths : [playbook, ...paths];
  return previous?.length === next.length && next.every((path, index) => path === previous[index]) ? previous : next;
});
const tags = computed(() => editor.value ? skillsDraftTags(editor.value.draft) : props.view.detail?.tags ?? []);
const information = computed(() => {
  const detail = props.view.detail;
  if (!detail) return [];
  return [
    { label: 'Status', value: detail.available ? 'Available' : 'Unavailable' },
    { label: 'Source', value: detail.source },
    ...(props.scoped ? [{ label: 'Scope', value: detail.scopeLabel || 'Tenant default' }] : []),
    { label: 'Tags', value: null },
    ...(detail.required_tools?.length ? [{ label: 'Required tools', value: detail.required_tools.join(', ') }] : []),
    { label: 'Version', value: `v${detail.revision}` },
  ];
});
const playbookBody = computed(() => {
  const detail = props.view.detail;
  return detail ? instructionsBody(detail.body, detail.name) : '';
});
const playbookHeadingLevel = computed(() => {
  const detail = props.view.detail;
  return detail ? 3 - instructionsLift(detail.body, detail.name) : 3;
});
const notice = computed(() => Boolean(editor.value
  ? editor.value.error || editor.value.status || editor.value.recovery
  : props.view.edit?.error || props.view.readOnlyReason));

watch(pendingInput, pending => editor.value?.setPendingInput?.(pending), { flush: 'sync' });
watch([() => props.view.id, () => props.view.contextKey], () => {
  tab.value = 'overview';
  fileEntryOpen.value = false;
  fileInputPending.value = false;
});
watch(() => editor.value?.token, async token => {
  tagsField.value?.reset();
  const active = document.activeElement;
  const owned = (element: Element | null) => element === document.body ||
    Boolean(element?.closest('acorn-panel[label="Skill details"],acorn-panel[label="Skill editor"],[data-skills-leave-dialog]'));
  if (!owned(active)) return;
  await nextTick();
  if (editor.value?.token === token && (document.activeElement === active || owned(document.activeElement))) focusHeading();
});

function focusHeading() {
  heading.value?.focus({ preventScroll: true });
}

function clearChanges() {
  if (!editor.value || editorLocked.value) return;
  tagsField.value?.reset();
  filesPane.value?.reset();
  editor.value.clear();
}

function saveChanges() {
  if (!dirty.value || editorLocked.value || saveReason.value) return;
  editor.value?.save?.();
}

defineExpose({ focusHeading });
</script>

<template>
  <ResourceDetailSurface resource="skills" :id="assignment?.drawerId" :presentation="assignment ? 'modal' : 'companion'" size="lg"
    :label="assignment ? view.title + ' details' : editing ? 'Skill editor' : 'Skill details'"
    :dismiss-label="assignment ? 'Close resource details' : editing ? 'Close skill editor' : 'Close skill details'"
    :dismiss-disabled="editor?.busy" :body-scroll="view.detail ? 'content' : 'drawer'"
    :initial-focus="heading" :return-focus="assignment?.returnFocus" @close="editor ? editor.close() : emit('close')">
    <template #heading="{ nativeSlot }">
      <AcornHeading :slot="nativeSlot" size="sm">
        <h2 ref="heading" data-acorn-drawer-title tabindex="-1">
          <AppIcon name="page.skills" data-acorn-heading-icon />
          <span>{{ editing ? 'Edit ' + view.title : view.title }}</span>
        </h2>
      </AcornHeading>
    </template>
    <template v-if="view.edit || editor" #actions="{ nativeSlot }">
      <AcornButton :slot="nativeSlot" v-if="!editing && view.edit" variant="secondary" size="sm">
        <button type="button" :disabled="view.edit.pending" :aria-busy="view.edit.pending || undefined" @click="view.edit.start()">
          <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit
        </button>
      </AcornButton>
      <AcornButton :slot="nativeSlot" v-else-if="isClean && editor" variant="secondary" size="sm">
        <button type="button" @click="editor.close()">Done editing</button>
      </AcornButton>
      <DrawerDeleteMenu :slot="nativeSlot" v-if="editor?.remove" label="Delete skill"
        :disabled-reason="editor.busy ? 'Wait for the current operation to finish.' : editor.recovery ? 'Resolve the saved state before deleting this skill.' : undefined"
        @select="editor.remove($event)" />
    </template>
    <DrawerSaveViewport v-if="view.detail" data-resource-detail="skills" class="skill-detail-viewport" :floating="editing" label="Skill editor">
      <div class="skill-detail-body">
        <AcornTabs :value="tab" class="surface-tabs surface-tabs-fill" controlled label="Skill sections"
          @tabs-change-request="tab = $event.detail.value ?? 'overview'">
          <div data-acorn-tabs-list="underline" class="skill-tab-list">
            <button type="button" data-acorn-tabs-tab="overview">Overview</button>
            <button type="button" data-acorn-tabs-tab="files">Files · {{ filePaths.length }}</button>
          </div>
          <div v-drawer-scroll-fade data-acorn-tabs-panels>
            <section data-acorn-tabs-panel="overview">
              <DrawerRegion rail-label="Skill details">
                <AcornStack gap="--acorn-space-md">
                  <SkillDetailsNotice v-if="notice" :view="view" :editing="editing" />
                  <template v-if="editor"><AcornForm layout="vertical" control-size="md">
                    <form aria-label="Skill description" @submit.prevent>
                      <AcornFormField label="Description">
                        <AcornTextArea>
                          <textarea rows="3" :value="editor.draft.description" :disabled="editor.busy"
                            @input="editor.change({ description: ($event.target as HTMLTextAreaElement).value })" />
                        </AcornTextArea>
                      </AcornFormField>
                    </form>
                  </AcornForm>
                  <SkillTagsField v-if="editor" ref="tagsField" v-model:input="tagsInput"
                    :tags="tags" :editing="editing" :disabled="editor.busy" @change="editor.change({ tags: $event })" /></template>
                  <section v-else aria-label="Skill playbook">
                    <AcornItem>
                      <AcornDisclosure :label="playbook" variant="section" summary-width="full">
                        <AppIcon slot="leading" name="page.files" />
                        <AcornText slot="description" size="sm" tone="secondary"><span>{{ view.detail.description.trim() || 'No description provided.' }}</span></AcornText>
                        <FileContentPreview v-if="playbookBody.trim()" :title="playbook" :content="view.detail.body"
                          :rendered-markdown="playbookBody" language="markdown" :heading-level="playbookHeadingLevel"
                          markdown-typography="ui" hide-title />
                        <AcornText v-else size="sm"><p>No playbook content.</p></AcornText>
                      </AcornDisclosure>
                    </AcornItem>
                  </section>

                </AcornStack>
                  <template v-if="!editing" #rail>
                    <SkillDetailsInformation :fields="information" :tags="tags" />
                  </template>
              </DrawerRegion>
            </section>
            <section data-acorn-tabs-panel="files" class="skill-files-panel">
              <SkillFilesPane :key="JSON.stringify([view.contextKey, view.id])" ref="filesPane"
                :playbook-rendered="playbookBody" :playbook-heading-level="playbookHeadingLevel" :view="view" :paths="filePaths" :primary-path="playbook"
                @pending-change="fileInputPending = $event" @entry-change="fileEntryOpen = $event">
                <template v-if="notice" #notice><SkillDetailsNotice :view="view" :editing="editing" /></template>
              </SkillFilesPane>
            </section>
          </div>
        </AcornTabs>
      </div>
      <template #save-bar>
        <UnsavedChangesFooter v-if="editor" placement="drawer" save-label="Save changes" clear-label="Clear changes"
          :visible="dirty || pendingInput || editorLocked" :busy="editor.busy" :disabled="!dirty || editorLocked || Boolean(saveReason)"
          :clear-disabled="editorLocked" :save-reason="saveReason" :return-focus="focusHeading"
          @save="saveChanges" @clear="clearChanges" />
      </template>
    </DrawerSaveViewport>
    <slot v-else name="fallback"><AcornBox inset="md">
      <LoadingStatus v-if="view.state === 'loading'" message="Loading skill…" />
      <AcornInlineAlert v-else tone="critical" announcement="assertive">
        <div data-acorn-inline-alert-message><p>Couldn’t load skill details.</p></div>
        <div data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry loading skill</button></AcornButton>
        </div>
      </AcornInlineAlert>
    </AcornBox></slot>
  </ResourceDetailSurface>
</template>

<style scoped>
.skill-detail-viewport, .skill-detail-body, .skill-files-panel { block-size: 100%; }

.skill-detail-viewport:not(.drawer-save-viewport) > :deep(.drawer-save-scroller) { block-size: 100%; }

.skill-detail-body { display: flex; flex-direction: column; }

.skill-tab-list { margin-inline: var(--acorn-space-md); }

@media (max-height: 22rem) {
  .skill-detail-viewport.drawer-save-viewport {
    display: block;
    overflow: auto;
  }

  .skill-detail-viewport.drawer-save-viewport > :deep(.drawer-save-scroller) {
    overflow: visible;
    padding-block-end: 0;
    scroll-padding-block-end: 0;
  }

  .skill-detail-viewport.drawer-save-viewport > :deep(.drawer-save-overlay) {
    position: static;
    margin-inline: var(--acorn-space-md);
    margin-block-end: var(--acorn-space-md);
  }

  .skill-detail-viewport.drawer-save-viewport .skill-detail-body,
  .skill-detail-viewport.drawer-save-viewport .surface-tabs-fill { block-size: auto; }

  .skill-detail-viewport.drawer-save-viewport .skill-files-panel { block-size: 26rem; }
}
</style>
