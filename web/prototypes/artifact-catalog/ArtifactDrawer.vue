<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue';
import { AcornBadge, AcornButton, AcornInformationList, AcornMarkdown, AcornStack, AcornTabs } from '@esconsulting-io/acorn-ui-vue';
import type { ArtifactTypeUpdateRequest as ArtifactTypeUpdateOptions } from '@es-agentflow/sdk';
import { AcornHeading, AcornText } from '../../src/components/AcornTypography';
import AppIcon from '../../src/components/AppIcon.vue';
import DrawerCompanionPanel from '../../src/components/DrawerCompanionPanel.vue';
import DrawerRegion from '../../src/components/DrawerRegion.vue';
import CollectionDetailDrawer from '../../src/components/CollectionDetailDrawer.vue';
import ArtifactLeaveDialog from '../../src/components/artifacts/ArtifactLeaveDialog.vue';
import { toolsActiveElement } from '../../src/lib/tools-focus';
import ArtifactEditForm from './ArtifactEditForm.vue';
import ArtifactDrawerPreview from '../../src/components/artifacts/ArtifactDrawerPreview.vue';
import { artifactDisplayMode, artifactLabel, artifactSource, type ArtifactTypeRecord } from '../../src/lib/artifacts';

const props = defineProps<{ record: ArtifactTypeRecord; returnFocus: HTMLElement | null; editing: boolean }>();
const emit = defineEmits<{ close: []; done: []; edit: []; save: [changes: ArtifactTypeUpdateOptions] }>();

const heading = ref<HTMLElement | null>(null);
const previewId = useId();
const previewOpen = ref(false);
const previewButton = ref<HTMLButtonElement | null>(null);
const editor = ref<InstanceType<typeof ArtifactEditForm> | null>(null);
const editButton = ref<HTMLButtonElement | null>(null);
const discardReturn = ref<HTMLElement | null>(null);
const pendingClose = ref<'details' | 'drawer'>();
let closeFromHeader = false;
const available = computed(() => props.record.available);
const information = computed(() => [
  { label: 'Source', value: artifactSource(props.record) },
  { label: 'Display mode', value: artifactDisplayMode(props.record) },
  { label: 'Technical ID', value: props.record.name },
  { label: 'Supports streaming', value: props.record.supports_streaming ? 'Yes' : 'No' },
]);

function focusHeading() {
  heading.value?.focus({ preventScroll: true });
}

async function openEdit() {
  previewOpen.value = false;
  emit('edit');
  await nextTick();
  focusHeading();
}

async function finishEdit(destination: 'details' | 'drawer') {
  if (destination === 'drawer') {
    emit('close');
    return;
  }
  emit('done');
  await nextTick();
  editButton.value?.focus({ preventScroll: true });
}

function requestEditClose(destination: 'details' | 'drawer', origin = toolsActiveElement()) {
  if (pendingClose.value) return;
  if (!editor.value?.hasChanges()) {
    void finishEdit(destination);
    return;
  }
  discardReturn.value = origin ?? heading.value;
  pendingClose.value = destination;
}

async function discard() {
  const destination = pendingClose.value;
  pendingClose.value = undefined;
  await nextTick();
  if (destination) void finishEdit(destination);
}

function saveEdit(changes: ArtifactTypeUpdateOptions) {
  emit('save', changes);
  void finishEdit('details');
}

function trackHeaderClose(event: MouseEvent) {
  closeFromHeader = event.target instanceof Element && Boolean(event.target.closest('[data-acorn-drawer-close]'));
}

function requestDrawerClose(origin?: HTMLElement) {
  const fromHeader = closeFromHeader;
  closeFromHeader = false;
  if (props.editing) requestEditClose(fromHeader ? 'drawer' : 'details', origin);
  else emit('close');
}
</script>

<template>
  <CollectionDetailDrawer :label="artifactLabel(record)" dismiss-label="Close artifact details" size="lg" body-scroll="content"
    :companion-open="previewOpen" companion-label="Artifact preview" @close-companion="previewOpen = false"
    :return-focus="returnFocus" :initial-focus="heading" @click.capture="trackHeaderClose" @close="requestDrawerClose">
    <template #heading>
      <AcornHeading size="sm">
        <h2 ref="heading" tabindex="-1" data-acorn-drawer-title>
          <AppIcon name="page.artifacts" data-acorn-heading-icon /><span>{{ editing ? 'Edit ' + artifactLabel(record) : artifactLabel(record) }}</span>
        </h2>
      </AcornHeading>
    </template>
    <template #actions>
      <AcornButton v-if="editing" variant="secondary" size="sm">
        <button type="button" @click="requestEditClose('details')">Done editing</button>
      </AcornButton>
      <AcornButton v-else-if="!record.archived" variant="secondary" size="sm">
        <button ref="editButton" type="button" @click="openEdit">
          <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit artifact
        </button>
      </AcornButton>
      <AcornButton v-if="!editing" variant="secondary" size="sm">
        <button ref="previewButton" type="button" :aria-expanded="previewOpen" :aria-controls="previewId"
          @click="previewOpen = true">Preview artifact</button>
      </AcornButton>
    </template>
    <ArtifactEditForm v-if="editing" ref="editor" :record="record" :return-focus="focusHeading" @save="saveEdit" />
    <AcornTabs v-show="!editing" class="artifact-drawer-tabset surface-tabs surface-tabs-fill" label="Artifact type sections" value="details">
      <div data-acorn-tabs-list="underline" class="artifact-drawer-tabs">
        <button type="button" data-acorn-tabs-tab="details">Details</button>
        <button type="button" data-acorn-tabs-tab="instructions">Agent instructions</button>
      </div>
      <div data-acorn-tabs-panels>
        <section data-acorn-tabs-panel="details">
          <DrawerRegion>
            <AcornStack gap="--acorn-space-lg">
              <AcornText size="md"><p>{{ record.description?.trim() || 'No description provided.' }}</p></AcornText>
              <AcornStack gap="--acorn-space-md">
                <AcornHeading size="sm"><h3>Artifact details</h3></AcornHeading>
                <AcornInformationList layout="stacked" separators="none" value-width="full">
                  <dl>
                    <div>
                      <dt><AcornText size="sm" tone="secondary"><span>Availability</span></AcornText></dt>
                      <dd><AcornBadge size="sm" :tone="available ? 'success' : 'neutral'">
                        {{ available ? 'Available' : 'Unavailable' }}
                      </AcornBadge></dd>
                    </div>
                    <div v-for="field in information" :key="field.label">
                      <dt><AcornText size="sm" tone="secondary"><span>{{ field.label }}</span></AcornText></dt>
                      <dd><AcornText size="md"><span>{{ field.value }}</span></AcornText></dd>
                    </div>
                  </dl>
                </AcornInformationList>
              </AcornStack>
            </AcornStack>
          </DrawerRegion>
        </section>
        <section data-acorn-tabs-panel="instructions">
          <DrawerRegion>
            <AcornMarkdown v-if="record.body?.trim()" :content="record.body.trim()" />
            <AcornText v-else size="sm"><p>No agent instructions are registered for this artifact.</p></AcornText>
          </DrawerRegion>
        </section>
      </div>
    </AcornTabs>
    <template #companion="{ compact }">
      <DrawerCompanionPanel :id="previewId" :open="previewOpen" :compact="compact" title="Artifact preview"
        close-label="Close example panel" :return-focus="() => previewButton" @close="previewOpen = false">
        <DrawerRegion fill class="artifact-preview-region">
          <ArtifactDrawerPreview :key="record.id" :record="record" @dismiss="previewOpen = false" />
        </DrawerRegion>
      </DrawerCompanionPanel>
    </template>
  </CollectionDetailDrawer>
  <ArtifactLeaveDialog :open="Boolean(pendingClose)" :return-target="discardReturn" :artifact-name="artifactLabel(record)"
    @keep="pendingClose = undefined" @discard="discard" />
</template>

<style scoped>
.artifact-drawer-tabset { --acorn-tabs-selected-background: transparent; }
.artifact-drawer-tabset > .artifact-drawer-tabs {
  padding-inline: var(--acorn-space-md);
  padding-block-end: 0;
  border-block-end: 1px solid var(--acorn-app-border-color);
}
.artifact-drawer-tabs > [aria-selected="true"]::after {
  content: '';
  position: absolute;
  inset-inline: 0;
  inset-block-end: 0;
  border-block-end: 2px solid var(--acorn-app-accent-color);
  pointer-events: none;
}
.artifact-preview-region { display: flex; }
</style>
