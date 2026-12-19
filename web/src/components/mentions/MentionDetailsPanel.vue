<script setup lang="ts">
import DrawerCompanionPanel from "../DrawerCompanionPanel.vue";
import DrawerPaneLayout from "../DrawerPaneLayout.vue";
import DrawerRegion from "../DrawerRegion.vue";
import LoadingStatus from "../LoadingStatus.vue";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue';
import { AcornBadge, AcornButton, AcornDisclosure, AcornInformationList, AcornInlineAlert, AcornPanel, AcornStack, AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import RecordIcon from '../RecordIcon.vue';
import MentionEditor from './MentionEditor.vue';
import MentionInlinePreview from './MentionInlinePreview.vue';
import MentionSearchTest from './MentionSearchTest.vue';
import type { MentionsCompanionView } from '../../lib/mentions-repository';
import { mentionProviderLabel } from '../../lib/mentions-repository';
import { mentionSource, mentionSearchMode, mentionDisplaySummary, mentionDrawerSummary, mentionHydrationSummary, mentionSchemaFields, mentionPreview } from '../../lib/mentions-preview';
import { toolsActiveElement } from '../../lib/tools-focus';

const props = defineProps<{ view: MentionsCompanionView }>();
const emit = defineEmits<{ close: [restoreFocus?: boolean]; retry: [] }>();
const heading = ref<HTMLHeadingElement | null>(null);
const editor = ref<InstanceType<typeof MentionEditor> | null>(null), editButton = ref<HTMLButtonElement | null>(null);
const editState = computed(() => props.view.mutations?.view ?? null);
function focusHeading() { if (editState.value) editor.value?.focusHeading(); else heading.value?.focus({ preventScroll: true }); }
const testing = ref(false);
const testButton = ref<HTMLButtonElement | null>(null);
const testPanel = ref<InstanceType<typeof DrawerCompanionPanel> | null>(null);
const testId = useId();
defineExpose({ focusHeading });
const record = computed(() => props.view.state === 'ready' && props.view.detail?.id === props.view.id && props.view.detail.key === props.view.key ? props.view.detail : null);
const provider = computed(() => props.view.providers.find(item => item.key === record.value?.providerKey));
const providerLabel = computed(() => record.value ? mentionProviderLabel(record.value, props.view.providers) : '—');
const fields = computed(() => record.value ? mentionSchemaFields(record.value, provider.value) : []);
const preview = computed(() => record.value ? mentionPreview(record.value) : null);
function retry() { focusHeading(); emit('retry'); }
watch(editState, async (next, previous) => {
  const recover = !next && previous && ['checking','different'].includes(previous.phase) && document.activeElement instanceof HTMLElement && Boolean(document.activeElement.closest('acorn-panel[label="Mention type editor"]'));
  if (recover) { await nextTick(); heading.value?.focus({ preventScroll: true }); }
}, { flush: 'pre' });
async function cancelEdit() {
  if (!props.view.mutations?.cancel()) return;
  await nextTick();
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const panel = heading.value?.closest('[data-collection-detail="Mention type details"]');
    const active = toolsActiveElement();
    if (panel && (active === document.body || panel.contains(active))) editButton.value?.focus({ preventScroll: true });
  }));
}
const canEdit = computed(() => props.view.canManageTenant === true && record.value && !record.value.locked && !props.view.availability?.lockedId(record.value.id));
const availabilityState = computed(() => record.value ? props.view.availability?.entry(record.value) : undefined);
watch(() => props.view.id, () => { testing.value = false; });
watch(() => props.view.search?.available, available => { if (!available) testing.value = false; });
function closeTest() {
  props.view.search?.reset();
  testing.value = false;
}
function closeOnOutsidePointer(event: PointerEvent) {
  if (event.composedPath().some(target => target instanceof Element && (
    target.matches('[data-mention-details-overlay], .agents-resource-drawer-backdrop, [data-acorn-source-card], [data-acorn-confirmation-dialog-content], [data-acorn-dialog-content], [data-acorn-drawer-content]') ||
    Boolean(target.closest('[popover]:popover-open'))
  ))) return;
  emit('close');
}
function closeOnEscape(event: KeyboardEvent) {
  if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || testing.value ||
    document.querySelector('[data-acorn-source-card]:popover-open, [data-acorn-confirmation-dialog-content], [data-acorn-dialog-content], [popover]:popover-open')) return;
  emit('close');
}
onMounted(() => {
  document.addEventListener('pointerdown', closeOnOutsidePointer, true);
  document.addEventListener('keydown', closeOnEscape);
});
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', closeOnOutsidePointer, true);
  document.removeEventListener('keydown', closeOnEscape);
});
function startEdit() { if (canEdit.value && record.value?.sourceConfigAvailable) props.view.mutations?.open(record.value); }
function reloadSource() { focusHeading(); props.view.reloadSourceConfig?.(); }
function recoverAvailability(action: 'check'|'retry') { if(record.value){focusHeading();void props.view.availability?.[action](record.value);} }
</script>

<template>
  <div class="mention-details-overlay" data-mention-details-overlay>
  <div class="mention-details-surface" :class="{ 'agents-workspace-companion': !(editState && view.mutations) }"
    :data-collection-detail="editState && view.mutations ? undefined : 'Mention type details'" data-workspace-drawer-entry>
  <MentionEditor v-if="editState && view.mutations" ref="editor" :key="`${view.contextKey}:${view.id}`" :state="editState" :controller="view.mutations" :deletion="view.deletion" @cancel="cancelEdit" />
  <DrawerPaneLayout v-else :open="testing" label="Mention type details" companion-label="Mention test"
    @close="closeTest" @close-drawer="emit('close', true)">
    <AcornPanel label="Mention type details"
      dismiss-action="close" dismiss-label="Close mention details" @panel-dismiss-request="emit('close', true)">
    <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1"><RecordIcon :record="record" fallback="page.mentions" data-acorn-heading-icon /><span>{{ view.title }}</span></h2></AcornHeading>
    <div slot="actions">
    <AcornButton v-if="view.search?.available && record" variant="secondary" size="sm">
      <button ref="testButton" type="button" :aria-expanded="testing" :aria-controls="testing ? testId : undefined"
        @click="testing ? testPanel?.focusHeading() : testing = true">Open mention search test</button>
    </AcornButton>
    <AcornTooltip v-if="canEdit && !testing">
      <AcornButton variant="secondary" size="sm"><button ref="editButton" type="button" :aria-disabled="!record?.sourceConfigAvailable ? 'true' : undefined" @click="startEdit">
        <AppIcon name="action.edit" data-acorn-button-icon="start" />Edit
      </button></AcornButton>
      <template #content><span>{{ !record?.sourceConfigAvailable ? 'The complete saved configuration is unavailable. Reload details before editing.' : '' }}</span></template>
    </AcornTooltip>
    </div>
    <DrawerRegion rail-label="Mention details">
      <LoadingStatus v-if="view.state === 'loading'" message="Loading mention details…" />
      <div v-else-if="view.state === 'error'">
        <AcornInlineAlert tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message><p>Couldn’t load mention details. Your saved definition is unchanged.</p></div>
          <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="retry">Try again</button></AcornButton></div>
        </AcornInlineAlert>
      </div>
      <section v-else-if="record && preview" class="mention-preview-region" aria-label="Mention preview"><AcornStack>
        <AcornHeading size="sm"><h3>Preview</h3></AcornHeading>
        <MentionInlinePreview :preview="preview" :hover="preview.hover" />
      </AcornStack></section>
    <template v-if="record && preview" #rail>
      <AcornStack>
        <section aria-label="Definition"><AcornStack>
          <AcornHeading size="sm"><h3>Definition</h3></AcornHeading>
          <AcornInformationList layout="stacked" separators="none" value-width="full"><dl>
            <div><dt>Description</dt><dd>{{ record.description.trim() || 'No description provided.' }}</dd></div>
            <div><dt>Trigger</dt><dd><code>{{ record.trigger }}</code></dd></div>
            <div><dt>Status</dt><dd><AcornBadge :tone="record.enabled ? 'success' : 'neutral'" size="sm">{{ record.enabled ? 'Enabled' : 'Disabled' }}</AcornBadge></dd></div>
            <div><dt>Source</dt><dd><AcornBadge :tone="mentionSource(record) === 'User' ? 'info' : 'neutral'" size="sm">{{ mentionSource(record) }}</AcornBadge></dd></div>
          </dl></AcornInformationList>
        </AcornStack></section>
        <section v-if="availabilityState" aria-label="Availability recovery"><AcornStack>
          <AcornText size="sm" :role="['pending','checking'].includes(availabilityState.phase)?'status':'alert'"><p>{{ availabilityState.message }}</p></AcornText>
          <AcornButton v-if="availabilityState.phase==='error'" variant="secondary" size="sm"><button type="button" @click="recoverAvailability('retry')">Retry availability change</button></AcornButton>
          <AcornButton v-if="availabilityState.phase==='unconfirmed'" variant="secondary" size="sm"><button type="button" @click="recoverAvailability('check')">Check saved state</button></AcornButton>
        </AcornStack></section>
        <section aria-label="Search and display"><AcornStack>
          <AcornHeading size="sm"><h3>Search and display</h3></AcornHeading>
          <AcornInformationList layout="stacked" separators="none" value-width="full"><dl>
            <div><dt>Provider</dt><dd>{{ providerLabel }}</dd></div>
            <div><dt>Search</dt><dd>{{ mentionSearchMode(record, provider) }}</dd></div>
            <div><dt>Display</dt><dd>{{ mentionDisplaySummary(record) }}</dd></div>
            <div><dt>Drawer action</dt><dd>{{ mentionDrawerSummary(record) }}</dd></div>
            <div><dt>Hydration</dt><dd>{{ mentionHydrationSummary(record, providerLabel, provider) }}</dd></div>
          </dl></AcornInformationList>
        </AcornStack></section>
        <AcornDisclosure v-if="fields.length" :key="view.id" label="Provider configuration" content-gap="--acorn-space-sm">
          <AcornInformationList><dl><div v-for="field in fields" :key="field.key">
            <dt>{{ field.label }}</dt><dd><AcornStack>
              <code class="mention-schema-value">{{ field.value }}</code>
              <AcornText size="md" tone="secondary"><p>{{ field.type }}{{ field.required ? ' · required' : '' }}</p></AcornText>
              <AcornText v-if="field.description" size="md" tone="secondary"><p>{{ field.description }}</p></AcornText>
            </AcornStack></dd>
          </div></dl></AcornInformationList>
        </AcornDisclosure>
        <AcornText v-if="view.canManageTenant!==true || record.locked" size="sm" tone="secondary"><p>{{ view.canManageTenant===null ? 'Checking management permission.' : view.canManageTenant!==true ? 'Management permission is required to edit this definition.' : 'This definition is locked. Its settings cannot be edited.' }}</p></AcornText>
        <template v-if="canEdit && !record.sourceConfigAvailable">
          <AcornText size="sm"><p>The complete saved configuration is unavailable.</p></AcornText>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="reloadSource">Reload complete mention details</button></AcornButton>
        </template>
      </AcornStack>
    </template>
    </DrawerRegion>
    </AcornPanel>
  <template #companion="{ compact }">
    <DrawerCompanionPanel ref="testPanel" :id="testId" :open="testing" :compact="compact"
      title="Mention test" :return-focus="() => testButton" @close="closeTest">
      <DrawerRegion v-if="view.search?.available && record">
        <MentionSearchTest :key="`${view.contextKey}:${record.id}`" :controller="view.search" />
      </DrawerRegion>
    </DrawerCompanionPanel>
  </template>
  </DrawerPaneLayout>
  </div>
  </div>
</template>

<style scoped>
.mention-preview-region { min-inline-size: 0; }
.mention-schema-value { display: block; max-inline-size: 100%; overflow: auto; white-space: pre; }
.mention-details-overlay { position: fixed; inset: 0; z-index: 1000; overflow: clip; pointer-events: none; }
.mention-details-surface {
  position: absolute; inset-block: 0; inset-inline-end: 0;
  inline-size: min(var(--acorn-drawer-width-lg), 100vw); block-size: 100%; pointer-events: auto;
}
.mention-details-surface > :deep(.drawer-pane-layout) { inline-size:100%; block-size:100%; }
</style>
