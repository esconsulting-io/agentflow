<script setup lang="ts">
import KnowledgeBaseDetailsDrawer from './KnowledgeBaseDetailsDrawer.vue';
import LoadingStatus from "../LoadingStatus.vue";
import ReadFailureAlert from "../ReadFailureAlert.vue";
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue';
import { AcornButton, AcornInlineAlert, AcornStack } from '@es-agentflow/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import DrawerCompanionPanel from '../DrawerCompanionPanel.vue';
import DrawerRegion from '../DrawerRegion.vue';
import KnowledgeBaseSearch from './KnowledgeBaseSearch.vue';
import type {KnowledgeBaseSearch as KnowledgeBaseSearchState,KnowledgeBaseSearchOptions} from '../../lib/knowledge-base-search';
import KnowledgeBaseContent from './KnowledgeBaseContent.vue';
import KnowledgeBaseDocumentPreview from './KnowledgeBaseDocumentPreview.vue';
import type {KnowledgeBaseDocumentPreviewState} from '../../lib/knowledge-base-document-preview';
import KnowledgeBaseFiles from './KnowledgeBaseFiles.vue';
import type { KnowledgeBaseFile, KnowledgeBaseContentPage } from "../../lib/responses/knowledge-bases.ts";
import type { KnowledgeBaseFileOperation,KnowledgeBaseFileRow } from '../../lib/knowledge-base-files';
import type { KnowledgeBaseDetailState, KnowledgeBaseDetailTab, KnowledgeBaseRecord } from '../../lib/knowledge-bases';
const props = defineProps<{ title:string; returnTarget?:HTMLElement|null; record:KnowledgeBaseRecord|null; state:KnowledgeBaseDetailState; tab:KnowledgeBaseDetailTab; files:readonly KnowledgeBaseFile[];fileOperations:readonly KnowledgeBaseFileOperation[];fileMutationBlocked?:boolean;configurationManaged?:boolean;canUpload:boolean;canDeleteDocument:boolean;canPreview:boolean;preview:KnowledgeBaseDocumentPreviewState|null;content:KnowledgeBaseContentPage|null;searchState:KnowledgeBaseSearchState;searchPreviewOpen:boolean;searchPreviewSource:HTMLButtonElement|null;canSearch:boolean;error:string|null }>();
const emit=defineEmits<{ close:[]; retry:[]; tab:[tab:KnowledgeBaseDetailTab];upload:[files:readonly File[]];remove:[file:KnowledgeBaseFileRow];preview:[file:KnowledgeBaseFileRow,source:HTMLElement|null];closePreview:[];openSearchPreview:[source:HTMLButtonElement|null];closeSearchPreview:[];retrySearch:[];search:[options:KnowledgeBaseSearchOptions] }>();
const drawer = ref<InstanceType<typeof KnowledgeBaseDetailsDrawer> | null>(null);
const heading = computed(() => drawer.value?.heading ?? null);
const previewSplit = ref<InstanceType<typeof DrawerCompanionPanel> | null>(null);
const previewButton = ref<HTMLButtonElement | null>(null);
const previewId = useId(), indexId = useId();
let returnToIndex = false;
const documentOpen = computed(() => props.tab === 'files' && props.state === 'ready' && Boolean(props.preview));
const processing = computed(() => ['submitted','queued','processing'].includes(props.record?.status.toLowerCase() ?? ''));
const indexNeedsRefresh = computed(() => Boolean(props.record?.requires_refresh || props.record?.requiresReindex));
function openSearchPreview() {
  if (props.searchPreviewOpen) previewSplit.value?.focusHeading();
  else {
    if (props.preview) emit('closePreview');
    emit('openSearchPreview', previewButton.value);
  }
}
function openIndexReadiness() {
  returnToIndex = true;
  emit('closeSearchPreview');
  emit('tab', 'overview');
}
function dismissPreviewOnEscape(event: KeyboardEvent) {
  if (event.key !== 'Escape' || (!props.searchPreviewOpen && !documentOpen.value) || event.defaultPrevented ||
    event.isComposing || event.repeat || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const drawer = heading.value?.closest('[data-acorn-drawer-content]');
  if (!drawer) return;
  const path = event.composedPath();
  const boundary = path.indexOf(drawer);
  if (boundary === -1) return;
  const nested = path.slice(0, boundary).some(node => node instanceof Element && (
    node.matches('dialog[open], [role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], [popover]:popover-open') ||
    node.getAttribute('aria-expanded') === 'true' && ['true', 'menu', 'listbox', 'tree', 'grid', 'dialog'].includes(node.getAttribute('aria-haspopup') ?? '')
  ));
  if (nested) return;
  event.preventDefault();
  event.stopPropagation();
  if (documentOpen.value) emit('closePreview');
  else emit('closeSearchPreview');
}
onMounted(() => window.addEventListener('keydown', dismissPreviewOnEscape, true));
onBeforeUnmount(() => window.removeEventListener('keydown', dismissPreviewOnEscape, true));
function returnFocus() {
  if (returnToIndex) {
    returnToIndex = false;
    const index = document.getElementById(indexId)?.querySelector<HTMLElement>('h3');
    if (index) return index;
  }
  const source = props.searchPreviewSource;
  if (source?.isConnected && !source.disabled && source.getClientRects().length && !source.closest('[hidden],[inert]')) return source;
  return previewButton.value ?? heading.value;
}
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true})});
</script>
<template>
 <KnowledgeBaseDetailsDrawer ref="drawer" :title="title" :record="record" :tab="tab"
   :show-tabs="state !== 'loading' && state !== 'retrieve-error'" :hide-overview="state === 'content-error'"
   :configuration-managed="configurationManaged"
   :companion-open="documentOpen || searchPreviewOpen" :companion-label="documentOpen ? 'Document preview' : 'Search preview'"
   :return-focus="returnTarget" @close="emit('close')" @close-companion="documentOpen ? emit('closePreview') : emit('closeSearchPreview')"
   @tab="$event !== 'search' && emit('tab', $event)">
  <template v-if="record" #actions><AcornButton variant="secondary" size="sm"><button ref="previewButton" type="button" :aria-expanded="searchPreviewOpen" :aria-controls="searchPreviewOpen ? previewId : undefined" @click="openSearchPreview">Preview</button></AcornButton></template>
  <template #fallback>
    <DrawerRegion><AcornStack>
      <LoadingStatus v-if="state==='loading'" message="Loading knowledge base details…" />
      <template v-else-if="state==='retrieve-error'"><AcornText size="sm" role="alert"><p>Couldn’t load knowledge base details.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry</button></AcornButton></template>
    </AcornStack></DrawerRegion>
  </template>
  <template #panel-status="{ tab: panel }">
    <AcornText v-if="panel===tab&&state==='pending'" size="sm" role="status"><p>Creation accepted. Saved details and indexed content are not available yet.</p></AcornText>
    <AcornText v-if="panel===tab&&processing" size="sm"><p>This knowledge base is processing.</p></AcornText>
    <AcornText v-if="panel===tab&&indexNeedsRefresh" size="sm"><p>The saved settings require an index refresh.</p></AcornText>
  </template>
  <template #availability><slot name="availability" /></template>
  <template #configuration>
    <AcornInlineAlert v-if="record?.pdfImagesSkipped" tone="warning" announcement="polite">
      <div data-acorn-inline-alert-message>PDF images were skipped. Search includes embedded text only for those PDFs. If the images matter, use a searchable copy or choose a vision model when creating the knowledge base.</div>
    </AcornInlineAlert>
    <AcornInlineAlert v-if="record?.unreadableFiles?.length" tone="warning" announcement="polite">
      <div data-acorn-inline-alert-message>No searchable text was found in {{ record.unreadableFiles.join(', ') }}. Upload a text version or use a vision model for scanned PDFs.</div>
    </AcornInlineAlert>
    <slot name="configuration" />
  </template>
  <template v-if="$slots.indexRecovery" #overview-end><div :id="indexId"><slot name="indexRecovery" /></div></template>
  <template #tab-content="{ tab: panel }">
    <template v-if="state==='content-error'">
      <AcornText v-if="panel===tab&&!searchPreviewOpen" size="sm" role="alert"><p>{{ error??'Couldn’t load knowledge base content.' }}</p></AcornText>
    </template>
    <AcornText v-else-if="state==='pending'" size="sm"><p>Indexed content has not been confirmed.</p></AcornText>
    <AcornStack v-else-if="panel==='files'&&tab==='files'&&record">
      <slot name="fileOperations" />
      <KnowledgeBaseFiles :record="record" :files="files" :loading="state==='content-loading'" :can-upload="canUpload" :can-delete="canDeleteDocument" :can-preview="canPreview" :operations="fileOperations" :mutation-blocked="fileMutationBlocked" @upload="emit('upload',$event)" @remove="emit('remove',$event)" @preview="(file,source)=>{ if (searchPreviewOpen) emit('closeSearchPreview'); emit('preview',file,source); }" />
      <slot name="replacement" />
    </AcornStack>
    <KnowledgeBaseContent v-else-if="panel==='content'&&tab==='content'" :page="content" :loading="state==='content-loading'" />
  </template>
  <template #companion="{ compact }">
    <KnowledgeBaseDocumentPreview v-if="documentOpen && preview" :preview="preview" :compact="compact" @close="emit('closePreview')" />
    <DrawerCompanionPanel v-else ref="previewSplit" :id="previewId" :open="searchPreviewOpen" :compact="compact"
      title="Search preview" close-label="Close preview" :subject="record?.name ?? title"
      :return-focus="returnFocus" :fallback-focus="previewButton" @close="emit('closeSearchPreview')">
    <DrawerRegion><AcornStack>
      <AcornText v-if="state==='pending'" size="sm" role="status"><p>Indexed content has not been confirmed.</p></AcornText>
      <AcornInlineAlert v-if="processing || indexNeedsRefresh" tone="warning" announcement="polite">
        <div data-acorn-inline-alert-message><AcornText size="sm"><p>Search may use previously indexed content while the index is being updated or needs a refresh.</p></AcornText></div>
        <div v-if="$slots.indexRecovery && state!=='content-error'" data-acorn-inline-alert-actions>
          <AcornButton variant="secondary" size="sm"><button type="button" @click="openIndexReadiness">View index readiness</button></AcornButton>
        </div>
      </AcornInlineAlert>
      <ReadFailureAlert v-if="state==='content-error'" :message="error??'Couldn’t load knowledge base content.'" @retry="emit('retry')" />
      <LoadingStatus v-else-if="state==='content-loading' || state==='loading'" message="Loading retrieval preview…" />
      <AcornText v-else-if="state==='retrieve-error'" size="sm" role="alert"><p>Couldn’t load knowledge base details.</p></AcornText>
      <KnowledgeBaseSearch v-show="state==='ready' || state==='pending'" :key="searchState.resetRevision.value" :state="searchState" :available="canSearch" @run="emit('search',$event)" @retry="emit('retrySearch')" />
    </AcornStack></DrawerRegion>
    </DrawerCompanionPanel>
  </template>
 </KnowledgeBaseDetailsDrawer>
</template>
