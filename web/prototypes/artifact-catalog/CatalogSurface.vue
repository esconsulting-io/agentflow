<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue';
import {
  AcornAppLayout, AcornBadge, AcornBox, AcornButton, AcornConfirmationDialog, AcornForm, AcornFormField, AcornInput,
  AcornMainContent, AcornNavigation, AcornSelect, AcornSplitLayout, AcornStack,
  AcornTabs, AcornText, AcornTextArea,
} from '@esconsulting-io/acorn-ui-vue';
import type { TabsChangeRequestDetail, TabsElement } from '@esconsulting-io/acorn-ui-vue';
import type { ArtifactTypeUpdateRequest as ArtifactTypeUpdateOptions } from '@es-agentflow/sdk';
import { AcornHeading } from '../../src/components/AcornTypography';
import AppIcon from '../../src/components/AppIcon.vue';
import CreateDialog from '../../src/components/CreateDialog.vue';
import WorkspaceSectionLayout from '../../src/components/WorkspaceSectionLayout.vue';
import ArtifactTypeDetails from '../../src/components/artifacts/ArtifactTypeDetails.vue';
import mark from '../../src/assets/acorn-ai-mark.svg';
import { agentConfigurationShell, workspaceAreas } from '../../src/lib/workspace-navigation';
import { artifactLabel, type ArtifactDetailTab, type ArtifactTypeRecord } from '../../src/lib/artifacts';
import ArtifactCatalog from './ArtifactCatalog.vue';
import ArtifactDrawer from './ArtifactDrawer.vue';
import { sampleRecords } from './fixtures';

const props = defineProps<{ layout: 'matched' | 'split' | 'grouped' }>();
const records = ref(sampleRecords());
const groupTabs = [
  { id: 'all', label: 'All' },
  { id: 'inline', label: 'Inline' },
  { id: 'panel', label: 'Panel' },
] as const;
type Group = typeof groupTabs[number]['id'];
const activeGroup = ref<Group>('all');
const narrow = window.matchMedia('(max-width: 900px)');
const compact = ref(narrow.matches);
function measure() { compact.value = narrow.matches; }
onMounted(() => narrow.addEventListener('change', measure));
onUnmounted(() => narrow.removeEventListener('change', measure));

const launchArtifact = new URLSearchParams(location.search).get('artifact');
const launchRecord = records.value.find((type) => type.name === launchArtifact);
const selected = ref(launchRecord?.id ?? (props.layout === 'split' && !narrow.matches ? records.value[0].id : undefined));
const catalogHeading = ref<HTMLElement | null>(null);
const returnTarget = ref<HTMLElement | null>(null);
const detail = ref<InstanceType<typeof ArtifactTypeDetails> | null>(null);
const detailTab = ref<ArtifactDetailTab>('overview');
const editOrigin = ref<'drawer' | 'split'>();
const record = computed(() => records.value.find((type) => type.id === selected.value));
const detailView = computed(() => record.value
  ? { type: record.value, title: artifactLabel(record.value), state: 'ready' as const, tab: detailTab.value }
  : null);
const useSplit = computed(() => props.layout === 'split' && !compact.value && editOrigin.value !== 'drawer');
const drawerRecord = computed(() => !useSplit.value || editOrigin.value ? record.value : undefined);
const splitView = computed(() => record.value && useSplit.value ? 'split' : 'primary');

async function openDetails(type: ArtifactTypeRecord, source: HTMLElement) {
  returnTarget.value = source;
  selected.value = type.id;
  detailTab.value = 'overview';
  await nextTick();
  detail.value?.focusHeading();
}
async function closeDetails() {
  const opener = returnTarget.value;
  editOrigin.value = undefined;
  selected.value = undefined;
  returnTarget.value = null;
  const url = new URL(location.href);
  if (url.searchParams.has('artifact')) {
    url.searchParams.delete('artifact');
    history.replaceState(null, '', url);
  }
  await nextTick();
  focusCatalog(opener);
}
function focusCatalog(opener: HTMLElement | null) {
  const target = opener?.isConnected && opener.getClientRects().length ? opener : catalogHeading.value;
  target?.focus({ preventScroll: true });
}
async function finishEdit() {
  editOrigin.value = undefined;
  await nextTick();
  detail.value?.focusHeading();
}
function saveDetails(changes: ArtifactTypeUpdateOptions) {
  const id = selected.value;
  records.value = records.value.map(record => record.id === id ? { ...record, ...changes } : record);
}
function setGroup(event: CustomEvent<TabsChangeRequestDetail>) {
  const group = groupTabs.find((item) => item.id === event.detail.value);
  if (!group) return;
  (event.currentTarget as TabsElement).value = group.id;
  activeGroup.value = group.id;
}

const liveContext = 'tenant=standalone_dev_b&provider=standalone&scopeType=tenant';
const routedLink = (path: string) => path === '/configuration/artifacts'
  ? location.pathname + location.search
  : 'https://standalone-dev.useagentflow.co' + path + '?' + liveContext;
const menuOpen = ref(false);
const navReturn = ref<HTMLElement | null>(null);
function openNavigation(button: HTMLButtonElement) {
  navReturn.value = button;
  menuOpen.value = true;
}

const confirmation = ref<ArtifactTypeRecord | null>(null);
const availabilityTarget = ref<HTMLInputElement | null>(null);
const availabilityLabel = computed(() => confirmation.value?.available ? 'Make unavailable' : 'Make available');
function requestAvailability(type: ArtifactTypeRecord, input: HTMLInputElement) {
  availabilityTarget.value = input;
  confirmation.value = type;
}
function decideAvailability(action: 'confirm' | 'cancel') {
  const type = confirmation.value;
  const opener = availabilityTarget.value;
  if (type && action === 'confirm') {
    records.value = records.value.map((record) => record.id === type.id ? { ...record, available: !type.available } : record);
  }
  confirmation.value = null;
  void nextTick(() => focusCatalog(opener));
}

const createOpen = ref(false);
const createTarget = ref<HTMLButtonElement | null>(null);
const newName = ref('');
const newDescription = ref('');
const newMode = ref<'inline' | 'panel'>('panel');
function openCreate(event: MouseEvent) {
  createTarget.value = event.currentTarget as HTMLButtonElement;
  newName.value = '';
  newDescription.value = '';
  newMode.value = activeGroup.value === 'inline' ? 'inline' : 'panel';
  createOpen.value = true;
}
function createArtifact() {
  if (!newName.value.trim() || !newDescription.value.trim()) return;
  const description = newDescription.value.trim();
  const id = crypto.randomUUID();
  const type: ArtifactTypeRecord = {
    ...records.value[0],
    id: 'prototype-draft-' + id,
    name: 'custom_artifact_' + id.replaceAll('-', '_'),
    label: newName.value.trim(),
    description,
    body: description,
    source: 'custom',
    editable: true,
    display_mode: newMode.value,
    available: false,
  };
  records.value = [...records.value, type];
  createOpen.value = false;
}
</script>

<template>
  <div class="agents-app artifact-prototype" :data-layout="layout">
    <AcornAppLayout class="agents-layout">
      <template #application-navigation>
        <AcornNavigation collapsed>
          <nav aria-label="Product areas">
            <div data-acorn-navigation-header>
              <a :href="routedLink('/configuration/agents')" aria-label="AgentFlow">
                <img :src="mark" data-acorn-navigation-logo width="28" height="28" alt="">
                <span data-acorn-navigation-label>AgentFlow</span>
              </a>
            </div>
            <div data-acorn-navigation-primary>
              <ul>
                <li v-for="area in workspaceAreas" :key="area.id">
                  <a :href="routedLink(area.pages[0].path)" :aria-current="area.id === 'configuration' ? 'page' : undefined">
                    <span data-acorn-navigation-icon><AppIcon :name="area.icon" /></span>
                    <span data-acorn-navigation-label>{{ area.label }}</span>
                  </a>
                </li>
              </ul>
            </div>
          </nav>
        </AcornNavigation>
      </template>
      <AcornSplitLayout class="prototype-split" :view="splitView" :bounds="{ primaryMin: 380, companionMin: 380 }"
        :resizable="false" primary-label="Artifact catalog" companion-label="Artifact details" @split-dismiss-request="closeDetails">
        <template #primary>
          <WorkspaceSectionLayout :shell="agentConfigurationShell" :view="{ label: 'Artifacts', icon: 'page.artifacts' }"
            active-page="artifacts" :link="routedLink" :compact="compact || splitView === 'split'" :menu-open="menuOpen"
            @open-navigation="openNavigation">
            <template #view-actions><AcornBadge tone="neutral" size="sm">Sample tenant</AcornBadge></template>
            <template #main-content>
              <AcornMainContent variant="constrained" role="main" aria-labelledby="prototype-artifacts-heading">
                <AcornStack class="catalog-content">
                  <div class="catalog-heading">
                    <AcornHeading size="xl"><h1 id="prototype-artifacts-heading" ref="catalogHeading" tabindex="-1">Artifacts</h1></AcornHeading>
                    <AcornButton variant="primary"><button type="button" @click="openCreate">New artifact</button></AcornButton>
                  </div>
                  <AcornTabs v-if="layout === 'grouped'" label="Artifact display modes" :value="activeGroup" controlled
                    @tabs-change-request="setGroup">
                    <div data-acorn-tabs-list>
                      <button v-for="tab in groupTabs" :key="tab.id" type="button" :data-acorn-tabs-tab="tab.id">{{ tab.label }}</button>
                    </div>
                    <div data-acorn-tabs-panels>
                      <section v-for="tab in groupTabs" :key="tab.id" class="catalog-tab-panel" :data-acorn-tabs-panel="tab.id">
                        <ArtifactCatalog v-if="activeGroup === tab.id" :records="records" :group="tab.id" grouped :selected="selected"
                          @select="openDetails" @availability="requestAvailability" />
                      </section>
                    </div>
                  </AcornTabs>
                  <ArtifactCatalog v-else :records="records" group="all" :grouped="false" :selected="selected"
                    @select="openDetails" @availability="requestAvailability" />
                </AcornStack>
              </AcornMainContent>
            </template>
          </WorkspaceSectionLayout>
        </template>
        <template #companion>
          <ArtifactTypeDetails v-if="detailView && splitView === 'split'" ref="detail" :view="detailView"
            :can-edit="!record?.archived" @close="closeDetails" @tab="detailTab = $event" @edit="editOrigin = 'split'" />
        </template>
      </AcornSplitLayout>
    </AcornAppLayout>
    <ArtifactDrawer v-if="drawerRecord" :key="drawerRecord.id" :record="drawerRecord" :return-focus="returnTarget"
      :editing="Boolean(editOrigin)" @close="closeDetails" @done="finishEdit" @edit="editOrigin = 'drawer'" @save="saveDetails" />
    <CreateDialog :open="menuOpen" title="Agent Configuration" show-header-close :initial-focus="null" :return-focus="navReturn"
      @close="menuOpen = false">
      <nav id="agents-mobile-navigation" aria-label="Area pages">
        <AcornStack>
          <AcornButton v-for="page in agentConfigurationShell.pages" :key="page.id" variant="ghost">
            <a :href="routedLink(page.path)" :aria-current="page.id === 'artifacts' ? 'page' : undefined"
              @click="page.id === 'artifacts' && ($event.preventDefault(), menuOpen = false)">
              <AppIcon :name="page.icon" data-acorn-button-icon="start" />{{ page.label }}
            </a>
          </AcornButton>
        </AcornStack>
      </nav>
    </CreateDialog>
    <CreateDialog :open="createOpen" title="New artifact" form-id="prototype-create" submit-label="Add sample artifact" show-header-close
      :submit-disabled="!newName.trim() || !newDescription.trim()" :initial-focus="null" :return-focus="createTarget" @close="createOpen = false">
      <AcornForm layout="vertical"><form id="prototype-create" @submit.prevent="createArtifact">
        <AcornStack>
          <AcornInput><AcornFormField label="Name"><input v-model="newName" required></AcornFormField></AcornInput>
          <AcornTextArea><AcornFormField label="Description"><textarea v-model="newDescription" required rows="3" /></AcornFormField></AcornTextArea>
          <AcornFormField label="Display mode"><AcornSelect><select v-model="newMode" data-acorn-select-control><option value="inline">Inline</option><option value="panel">Panel</option></select></AcornSelect></AcornFormField>
        </AcornStack>
      </form></AcornForm>
    </CreateDialog>
    <Teleport to="body">
      <AcornConfirmationDialog v-if="confirmation" :open="true" :final-focus-element="availabilityTarget"
        @confirmation-action="decideAvailability($event.detail.action)">
        <section data-acorn-confirmation-dialog-content>
          <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>
            Make {{ artifactLabel(confirmation) }} {{ confirmation.available ? 'unavailable' : 'available' }}
          </h2></AcornHeading></header>
          <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm">
            <p data-acorn-confirmation-dialog-message>This updates availability for agents in the sample tenant.</p>
          </AcornText></AcornBox></div>
          <footer><AcornStack direction="inline">
            <AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
            <AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>{{ availabilityLabel }}</button></AcornButton>
          </AcornStack></footer>
        </section>
      </AcornConfirmationDialog>
    </Teleport>
  </div>
</template>

<style>
html, body, #stage { block-size: 100%; }
body { margin: 0; }
.prototype-split { block-size: 100%; min-inline-size: 0; }
.catalog-heading { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--acorn-space-sm); }
.catalog-tab-panel { padding-block-start: var(--acorn-space-md); }
.catalog-content { padding-block-end: var(--acorn-space-2xl); }
</style>
