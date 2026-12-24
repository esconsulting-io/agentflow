<script setup lang="ts">
import { computed, nextTick, onScopeDispose, ref, shallowRef, useId, watch } from 'vue';
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornFileUpload, AcornForm, AcornFormField, AcornInput, AcornStack } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import CollectionDetailDrawer from '../CollectionDetailDrawer.vue';
import DiscardChangesDialog from '../DiscardChangesDialog.vue';
import DrawerCompanionPanel from '../DrawerCompanionPanel.vue';
import TableRowActions from '../tables/TableRowActions.vue';
import TenantIconCollection from './TenantIconCollection.vue';
import { iconFileError, type IconLibrary, type TenantIcon, type TenantIcons } from '../../lib/tenant-icons';

const props = defineProps<{
  returnFocus: HTMLElement | null;
  service: TenantIcons;
  library: IconLibrary;
  thumbnails: Record<string, string>;
  selectedId: string;
  disabled: boolean;
}>();
const emit = defineEmits<{ changed: [deletedId?: string]; busy: [value: boolean]; reload: []; close: [] }>();
const id = useId();
const heading = ref<HTMLElement | null>(null);
const opener = ref<HTMLElement | null>(null);
const deleteSource = ref<HTMLElement | null>(null);
const editButton = ref<HTMLButtonElement | null>(null);
const nameInput = ref<HTMLInputElement | null>(null);
const editing = ref(false);
const pane = ref('');
const uploading = computed(() => pane.value === 'upload');
const selected = computed(() => props.library.icons.find(icon => icon.id === pane.value));
const title = computed(() => uploading.value ? 'Upload icon' : editing.value ? 'Edit icon' : 'Icon details');
const full = computed(() => props.library.icons.length >= props.library.max_icons);
const name = ref('');
const file = shallowRef<File>();
const error = ref('');
const notice = ref('');
const confirmingDelete = ref(false);
const discard = shallowRef<(() => void) | null>(null);
const pending = ref('');
const controller = new AbortController();
const items = computed(() => file.value ? [{ id, file: file.value, actions: ['remove' as const] }] : []);
const dirty = computed(() => editing.value ? name.value.trim() !== selected.value?.name
  : uploading.value && (!!file.value || !!name.value.trim()));
const canSubmit = computed(() => !props.disabled && !pending.value && !!name.value.trim() &&
  (uploading.value ? !full.value && !!file.value : editing.value && !!selected.value && dirty.value));
onScopeDispose(() => {
  controller.abort();
  if (pending.value) emit('busy', false);
});

function showPane(next: string, source: HTMLElement | null) {
  editing.value = false;
  pane.value = next;
  opener.value = source;
  name.value = '';
  file.value = undefined;
  error.value = '';
  notice.value = '';
}
function navigate(next: string, source: HTMLElement | null = null) {
  if (next === pane.value || (next && props.disabled)) return;
  leaveForm(() => next === 'close' ? emit('close') : showPane(next, source ?? opener.value));
}
function leaveForm(proceed: () => void) {
  if (pending.value || confirmingDelete.value || discard.value) return;
  if (dirty.value) discard.value = proceed;
  else proceed();
}
function returnToList() {
  return opener.value?.isConnected && !opener.value.matches(':disabled') ? opener.value : heading.value;
}
function editIcon() {
  if (props.disabled || !selected.value || editing.value) return;
  name.value = selected.value.name;
  error.value = '';
  notice.value = '';
  editing.value = true;
  void nextTick(() => nameInput.value?.focus());
}
function finishEdit() {
  editing.value = false;
  name.value = '';
  error.value = '';
  void nextTick(() => editButton.value?.focus({ preventScroll: true }));
}
function openAction(action: string, source: HTMLElement) {
  if (props.disabled || !selected.value) return;
  if (action === 'rename') editIcon();
  if (action === 'delete') {
    deleteSource.value = source;
    confirmingDelete.value = true;
  }
}
function decideDiscard(confirmed: boolean) {
  const proceed = discard.value;
  discard.value = null;
  if (confirmed) proceed?.();
}
watch(selected, (icon, previous) => {
  if (previous && !icon && pane.value === previous.id) {
    confirmingDelete.value = false;
    discard.value = null;
    showPane('', heading.value);
  }
});
function choose(files: readonly File[]) {
  if (props.disabled) return;
  notice.value = '';
  error.value = files.length === 1 ? iconFileError(files[0], props.library.max_upload_bytes) : 'Choose one PNG or SVG file.';
  file.value = error.value ? undefined : files[0];
}
async function mutate(action: 'upload' | 'rename' | 'delete', target?: TenantIcon) {
  if (pending.value || props.disabled || !props.library.can_manage) return;
  const { signal } = controller;
  pending.value = action;
  error.value = '';
  notice.value = '';
  emit('busy', true);
  try {
    if (action === 'upload' && file.value) {
      await props.service.upload(name.value.trim(), file.value, signal);
      showPane('', opener.value);
      notice.value = 'Icon uploaded.';
    } else if (action === 'rename' && target) {
      await props.service.rename(target.id, name.value.trim(), signal);
      finishEdit();
      notice.value = 'Icon renamed.';
    } else if (action === 'delete' && target) {
      await props.service.remove(target.id, signal);
      showPane('', heading.value);
      notice.value = 'Icon deleted.';
    }
  } catch (cause) {
    const status = (cause as { status_code?: number })?.status_code;
    if (status === 403) error.value = 'You no longer have permission to manage tenant icons.';
    else if (action === 'delete') error.value = 'Couldn’t delete this icon. Icons used by saved items or history must be kept.';
    else if (action === 'upload') error.value = 'Couldn’t upload the icon. Check the name and file. SVGs must use basic shapes.';
    else error.value = 'Couldn’t rename the icon. Check the name and try again.';
    if (!signal.aborted && (status === 401 || status === 403 || status === 404)) emit('reload');
    return;
  } finally {
    pending.value = '';
    if (!signal.aborted) emit('busy', false);
  }
  if (!signal.aborted) emit('changed', action === 'delete' ? target?.id : undefined);
}
function decideDelete(event: CustomEvent<{ action: string }>) {
  if (!confirmingDelete.value) return;
  confirmingDelete.value = false;
  if (event.detail.action === 'confirm' && selected.value) void mutate('delete', selected.value);
}
</script>

<template>
  <CollectionDetailDrawer label="Manage tenant icons" dismiss-label="Close drawer" size="md"
    :initial-focus="heading" :return-focus="returnFocus" :companion-open="!!pane" :companion-label="title"
    :dismiss-disabled="!!pending || confirmingDelete || !!discard" @close="navigate('close')" @close-companion="navigate('')">
    <template #heading>
      <AcornHeading size="sm"><h2 ref="heading" tabindex="-1" data-acorn-drawer-title>Manage tenant icons</h2></AcornHeading>
    </template>
    <template v-if="!full" #actions>
      <AcornButton variant="primary" size="sm">
        <button type="button" :disabled="disabled || uploading" @click="navigate('upload', $event.currentTarget as HTMLElement)">
          <AppIcon name="action.upload" data-acorn-button-icon="start" />Upload icon
        </button>
      </AcornButton>
    </template>
    <AcornBox inset="md">
      <AcornStack>
        <AcornText size="sm" tone="secondary">
          <p data-acorn-drawer-description>{{ library.icons.length }} of {{ library.max_icons }} icons. Changes apply immediately across this tenant.</p>
        </AcornText>
        <AcornText v-if="full" size="sm"><p>The library has reached its limit. Delete an unused icon to upload another.</p></AcornText>
        <AcornText v-if="notice && !pane" size="sm" role="status"><p>{{ notice }}</p></AcornText>
        <AcornText v-if="error && !pane" size="sm" role="alert"><p>{{ error }}</p></AcornText>
        <TenantIconCollection :icons="library.icons" :thumbnails="thumbnails" :active-id="pane"
          :disabled="disabled" @inspect="navigate" />
      </AcornStack>
    </AcornBox>
    <template #companion="{ compact }">
      <DrawerCompanionPanel :id="id + '-panel'" :open="!!pane" :compact="compact" :title="title" :focus-key="pane"
        return-label="Back to icons" :return-focus="returnToList" :fallback-focus="heading" @close="navigate('')">
        <div v-if="selected && !editing" slot="actions">
          <TableRowActions :name="selected.name" :actions="[
            { id: 'rename', label: 'Rename', icon: 'action.edit', disabled },
            { id: 'delete', label: 'Delete', icon: 'action.remove', destructive: true, disabled },
          ]" @select="openAction" />
        </div>
        <AcornBox inset="md">
          <AcornStack>
            <AcornStack v-if="selected" class="icon-details">
              <img v-if="thumbnails[selected.id]" class="icon-preview" :src="thumbnails[selected.id]" alt="">
              <AcornText v-else tone="secondary" size="sm"><p>Preview unavailable</p></AcornText>
              <AcornHeading v-if="!editing" size="sm"><h3>{{ selected.name }}</h3></AcornHeading>
            </AcornStack>
            <AcornForm v-if="uploading || editing" layout="vertical" control-size="md">
              <form :id="id + '-form'" :aria-label="title" novalidate @submit.prevent="canSubmit && mutate(uploading ? 'upload' : 'rename', selected)">
                <AcornStack>
                  <AcornInput><AcornFormField label="Icon name (required)">
                    <input ref="nameInput" v-model="name" placeholder="e.g. Customer support" maxlength="100" required :disabled="disabled">
                  </AcornFormField></AcornInput>
                  <AcornText v-if="editing" size="sm" tone="secondary"><p>This name appears in the icon picker for everyone in this tenant.</p></AcornText>
                  <AcornText v-else size="sm" tone="secondary"><p>SVG or PNG, up to {{ library.max_upload_bytes / 1048576 }} MiB. SVGs must use basic shapes.</p></AcornText>
                  <AcornFileUpload v-if="uploading" variant="area" label="Choose icon" description="Or drop a file here" :items="items" presentation="list"
                    @file-upload-select-request="choose($event.detail.files)" @file-upload-action-request="file = undefined">
                    <input type="file" data-acorn-file-upload-input aria-label="Choose icon" accept="image/svg+xml,image/png" :disabled="disabled">
                  </AcornFileUpload>
                </AcornStack>
              </form>
            </AcornForm>
            <AcornText v-if="notice && pane" size="sm" role="status"><p>{{ notice }}</p></AcornText>
            <AcornText v-if="error && !confirmingDelete && pane" size="sm" role="alert"><p>{{ error }}</p></AcornText>
          </AcornStack>
        </AcornBox>
        <AcornButton v-if="editing" slot="footer" variant="secondary" size="sm">
          <button type="button" :disabled="disabled" @click="leaveForm(finishEdit)">Cancel</button>
        </AcornButton>
        <AcornButton v-if="uploading || editing" slot="footer" variant="primary" size="sm" :loading="!!pending">
          <button type="submit" :form="id + '-form'" :disabled="!canSubmit">{{ uploading ? 'Upload' : 'Save' }}</button>
        </AcornButton>
        <AcornButton v-else-if="selected" slot="footer" variant="primary" size="sm">
          <button ref="editButton" type="button" :disabled="disabled" @click="editIcon">
            <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit icon
          </button>
        </AcornButton>
      </DrawerCompanionPanel>
    </template>
  </CollectionDetailDrawer>

  <Teleport to="body">
    <AcornConfirmationDialog :open="confirmingDelete" :final-focus-element="deleteSource" @confirmation-action="decideDelete">
      <section data-acorn-confirmation-dialog-content class="agents-dialog">
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete icon?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox>
          <AcornText size="sm"><p data-acorn-confirmation-dialog-message>Delete “{{ selected?.name }}” from the tenant{{ selected?.id === selectedId ? ' and clear this selection' : '' }}? Icons used by saved items or history can’t be deleted.</p></AcornText>
        </AcornBox></div>
        <footer class="agents-dialog-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete icon</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
    <DiscardChangesDialog :open="!!discard" :return-focus="nameInput"
      title="Discard changes?" :message="editing ? 'Discard the new icon name?' : 'Discard this upload and the icon name?'"
      @decide="decideDiscard" />
  </Teleport>
</template>

<style scoped>
.icon-details { text-align: center; overflow-wrap: anywhere; }
.icon-preview { inline-size: 6rem; block-size: 6rem; object-fit: contain; margin-inline: auto; }
</style>
