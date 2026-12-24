<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import LoadingStatus from "../LoadingStatus.vue";
import { computed, nextTick, ref, useId, watch } from 'vue';
import {
  AcornButton, AcornForm, AcornFormField, AcornInlineAlert,
  AcornInput, AcornSelect, AcornStack, AcornTextArea,
} from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import RecordIcon from '../RecordIcon.vue';
import ItemDetailInformation from '../item-detail/ItemDetailInformation.vue';
import type { ItemDetailRow } from '../item-detail/item-detail';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import ResourceDetailSurface from '../ResourceDetailSurface.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import ArtifactDetailsOverview from './ArtifactDetailsOverview.vue';
import { artifactDisplayMode, artifactSource } from '../../lib/artifacts';
import type { ArtifactDetailsEdit } from '../../lib/artifact-details';
import type { ArtifactsCompanionView } from '../../lib/artifacts';

const props = defineProps<{ view: ArtifactsCompanionView; canEdit?: boolean; edit?: ArtifactDetailsEdit | null; assignment?: { drawerId: string; returnFocus?: HTMLElement | null } }>();
const emit = defineEmits<{ close: []; retry: []; edit: [] }>();
const heading = ref<HTMLElement | null>(null);
const name = ref<HTMLInputElement | null>(null);
const formId = useId();
const savePending = computed(() => Boolean(props.edit?.busy || props.edit?.unconfirmed));

function focusHeading() {
  heading.value?.focus({ preventScroll: true });
}
defineExpose({ focusHeading });
watch(() => Boolean(props.edit), async editing => {
  await nextTick();
  if (editing) name.value?.focus({ preventScroll: true });
  else focusHeading();
});

const locked = computed(() => !props.canEdit || savePending.value);
const informationRows = computed<ItemDetailRow[]>(() => {
  const type = props.view.type;
  if (!type) return [];
  return [
    { key: 'available', label: 'Status', value: type.available ? 'Available' : 'Unavailable' },
    { key: 'source', label: 'Source', value: artifactSource(type) },
    { key: 'display_mode', label: 'Display mode', value: artifactDisplayMode(type), controlId: props.edit ? formId + '-display_mode' : undefined },
  ];
});
const editRows = computed<ItemDetailRow[]>(() => [
  { key: 'label', label: 'Name', value: props.view.title, controlId: formId + '-label' },
  { key: 'description', label: 'Description', value: props.view.type?.description ?? '', maxLines: 3, controlId: formId + '-description' },
  ...informationRows.value,
]);
</script>

<template>
  <ResourceDetailSurface resource="artifacts" :id="assignment?.drawerId" :presentation="assignment ? 'modal' : 'companion'" size="lg"
    :label="assignment ? view.title + ' details' : 'Artifact type details'"
    :body-scroll="edit ? 'content' : 'drawer'" :initial-focus="heading" :return-focus="assignment?.returnFocus"
    :dismiss-label="assignment ? 'Close resource details' : 'Close artifact details'" @close="emit('close')">
    <template #heading="{ nativeSlot }">
      <AcornHeading :slot="nativeSlot" size="sm">
        <h2 ref="heading" data-acorn-drawer-title tabindex="-1"><RecordIcon :record="view.type" fallback="page.artifacts" data-acorn-heading-icon /><span>{{ view.title }}</span></h2>
      </AcornHeading>
    </template>
    <template v-if="canEdit || edit" #actions="{ nativeSlot }">
      <AcornButton :slot="nativeSlot" v-if="canEdit && !edit" variant="secondary" size="sm">
        <button type="button" @click="emit('edit')"><AppIcon name="action.edit" data-acorn-button-icon="start" />Edit artifact</button>
      </AcornButton>
      <AcornButton :slot="nativeSlot" v-else-if="edit && !edit.dirty && !edit.busy && !edit.unconfirmed" variant="secondary" size="sm">
        <button type="button" @click="edit.clear()">Done editing</button>
      </AcornButton>
    </template>

    <slot v-if="!view.type" name="fallback"><DrawerRegion>
      <AcornStack>
        <LoadingStatus v-if="view.state === 'loading'" view message="Loading artifact type…" />
        <AcornInlineAlert v-else tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message><p>Couldn’t load artifact type.</p></div>
          <div data-acorn-inline-alert-actions>
            <AcornButton variant="secondary"><button type="button" @click="emit('retry')">Retry loading artifact type</button></AcornButton>
          </div>
        </AcornInlineAlert>
      </AcornStack>
    </DrawerRegion></slot>

    <DrawerSaveViewport v-else-if="edit" class="artifact-detail-editor">
      <DrawerRegion>
        <AcornStack gap="--acorn-space-md">
          <AcornHeading size="sm"><h3>Details</h3></AcornHeading>
          <AcornInlineAlert v-if="edit.error" :tone="edit.unconfirmed ? 'warning' : 'critical'" announcement="assertive">
            <div data-acorn-inline-alert-message>{{ edit.error }}</div>
            <div v-if="edit.unconfirmed" data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm">
                <button type="button" :disabled="edit.busy" @click="edit.check()">Check saved details</button>
              </AcornButton>
            </div>
          </AcornInlineAlert>
          <AcornForm layout="horizontal" control-size="md">
            <form :id="formId" @submit.prevent="edit.save()">
              <ItemDetailInformation :rows="editRows">
                <template #value-label="{ row }">
                  <AcornInput>
                    <AcornFormField label="Name" label-visibility="visually-hidden" layout="vertical">
                      <input :id="row.controlId" ref="name" :aria-labelledby="row.controlId + '-label'" required
                        :value="edit.draft.label" :disabled="locked" @input="edit.change('label', ($event.target as HTMLInputElement).value)">
                    </AcornFormField>
                  </AcornInput>
                </template>
                <template #value-description="{ row }">
                  <AcornFormField label="Description" label-visibility="visually-hidden" layout="vertical">
                    <AcornTextArea>
                      <textarea :id="row.controlId" :aria-labelledby="row.controlId + '-label'" class="artifact-description-editor"
                        rows="3" :value="edit.draft.description" :disabled="locked"
                        @input="edit.change('description', ($event.target as HTMLTextAreaElement).value)" />
                    </AcornTextArea>
                  </AcornFormField>
                </template>
                <template #value-display_mode="{ row }">
                  <AcornSelect :value="edit.draft.display_mode" controlled
                    @select-change-request="edit.change('display_mode', $event.detail.value === 'inline' ? 'inline' : 'panel')">
                    <select :id="row.controlId" :aria-labelledby="row.controlId + '-label'" :disabled="locked" data-acorn-select-control>
                      <option value="panel">Panel</option>
                      <option value="inline">Inline</option>
                    </select>
                  </AcornSelect>
                </template>
              </ItemDetailInformation>
            </form>
          </AcornForm>
        </AcornStack>
      </DrawerRegion>
      <template #save-bar>
        <UnsavedChangesFooter placement="drawer" :visible="edit.dirty || edit.busy || edit.unconfirmed"
          :form="formId" :busy="edit.busy" :disabled="!edit.canSave" :clear-disabled="edit.busy || edit.unconfirmed"
          :return-focus="focusHeading" :save-reason="edit.draft.label.trim() ? undefined : 'Enter an artifact name.'" clear-label="Clear changes" save-label="Save artifact" @clear="edit.clear()" />
      </template>
    </DrawerSaveViewport>
    <ArtifactDetailsOverview v-else :record="view.type" @dismiss="emit('close')">
      <template #context-details><slot name="context-details" /></template>
    </ArtifactDetailsOverview>
  </ResourceDetailSurface>
</template>

<style scoped>
.artifact-detail-editor { flex: 1; }
.artifact-description-editor {
  max-block-size: calc(3lh + 2 * var(--acorn-form-control-multiline-padding-block) + 2px);
  overflow-y: auto;
  resize: none;
}
</style>
