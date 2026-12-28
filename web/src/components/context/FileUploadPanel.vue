<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,ref,shallowReactive,watch} from 'vue';
import {AcornButton,AcornFileUpload,AcornInlineAlert,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {FileUploadEntry,FileUploadItem,FileUploadActionDetail} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import CreateDrawer from '../CreateDrawer.vue';
import LoadingStatus from '../LoadingStatus.vue';
import {workspaceFileTypes,workspaceFileSize} from '../../lib/workspace-files';
import {localFileThumbnail} from '../../lib/local-file-thumbnails';
import type {WorkspaceFileMutations} from '../../lib/workspace-file-mutations';
const props=defineProps<{mutations:WorkspaceFileMutations;revision:number;returnFocus:HTMLElement|null;canSignOut:boolean}>();
const emit=defineEmits<{close:[];start:[];refresh:[];'sign-out':[]}>();
const panel=ref<InstanceType<typeof CreateDrawer>|null>(null);
const view=computed(()=>{void props.revision;const state=props.mutations.state;return{...state,items:state.items.map(item=>({...item})),busy:props.mutations.busy,uncertain:props.mutations.uncertain};});
const previewRequests = new Map<string, AbortController>();
const previews = shallowReactive(new Map<string, string>());

function releasePreview(id: string) {
  previewRequests.get(id)?.abort();
  previewRequests.delete(id);
  const source = previews.get(id);
  if (source) URL.revokeObjectURL(source);
  previews.delete(id);
}

watch(() => view.value.items, items => {
  const previewable = items.filter(item => item.phase !== 'invalid');
  const ids = new Set(previewable.map(item => item.id));
  for (const id of previewRequests.keys()) {
    if (!ids.has(id)) releasePreview(id);
  }
  for (const { id, file } of previewable) {
    if (previewRequests.has(id)) continue;
    const request = new AbortController();
    previewRequests.set(id, request);
    void localFileThumbnail(file, id, request.signal).then(blob => {
      if (blob && !request.signal.aborted) previews.set(id, URL.createObjectURL(blob));
    }).catch(() => undefined);
  }
}, { immediate: true });
onBeforeUnmount(() => {
  for (const id of previewRequests.keys()) releasePreview(id);
});

const entries = computed<FileUploadEntry[]>(() => view.value.items.map(item => {
  const preview = previews.get(item.id);
  if (item.phase === 'saved' && item.saved) {
    return { id: item.id, name: item.saved.name, size: item.saved.size, preview, status: 'success', message: item.message, actions: [] };
  }
  const actions: NonNullable<FileUploadItem['actions']> = view.value.busy || item.phase === 'uncertain' || item.phase === 'saved'
    ? [] : item.phase === 'rejected' ? ['retry', 'remove'] : ['remove'];
  const status: FileUploadItem['status'] = ['uploading', 'checking'].includes(item.phase) ? 'uploading'
    : item.phase === 'saved' ? 'success' : ['invalid', 'rejected', 'uncertain'].includes(item.phase) ? 'error' : 'selected';
  return { id: item.id, file: item.file, preview, status, message: item.message, actions };
}));
function select(files:readonly File[]){void props.mutations.select(files);}
function action(event:CustomEvent<FileUploadActionDetail>){if(event.detail.action==='remove')props.mutations.removeLocal(event.detail.id);else if(event.detail.action==='retry')void props.mutations.retry(event.detail.id);}
async function check(id:string){await props.mutations.checkUpload(id);await nextTick();if(!props.mutations.state.retired&&document.activeElement===document.body)panel.value?.focusHeading();}
defineExpose({focusHeading:()=>panel.value?.focusHeading()});
</script>
<template>
 <CreateDrawer ref="panel" open title="Upload files" heading-id="files-upload-heading" form-id="files-upload-form"
   submit-label="Upload selected files" close-aria-label="Close file upload" :initial-focus="null" :return-focus="returnFocus"
   :submit-visible="Boolean(view.policy) && !view.retired" :submit-disabled="view.busy || view.uncertain || view.policyLoading || !view.items.some(item => item.phase === 'selected')"
   @close="emit('close')">
  <form id="files-upload-form" @submit.prevent="emit('start')">
  <AcornStack>
   <LoadingStatus v-if="view.policyLoading" message="Loading upload limits…" />
   <AcornInlineAlert v-if="view.policyError" tone="critical" announcement="assertive">
    <div data-acorn-inline-alert-message><p>{{ view.policyError }}</p></div>
    <div data-acorn-inline-alert-actions>
     <AcornButton variant="secondary"><button type="button" @click="mutations.loadPolicy">Retry loading upload limits</button></AcornButton>
    </div>
   </AcornInlineAlert>
   <AcornText v-if="view.message" role="status"><p>{{view.message}}</p></AcornText>
   <AcornButton v-if="view.uncertain" variant="secondary">
    <button type="button" :disabled="view.busy" @click="emit('refresh')">Refresh files</button>
   </AcornButton>
   <AcornButton v-if="canSignOut && (view.busy || view.uncertain)" variant="secondary">
    <button type="button" @click="emit('sign-out')">Sign out</button>
   </AcornButton>
   <template v-if="view.policy&&!view.retired">
    <AcornFileUpload :entries="entries" variant="area" label="Choose files"
     :description="`Drop files here. Up to ${view.policy.maxFiles} files per queue, ${workspaceFileSize(view.policy.maxBytes)} each.`"
     @file-upload-select-request="select($event.detail.files)" @file-upload-action-request="action">
     <input id="workspace-upload-files" type="file" multiple data-acorn-file-upload-input aria-label="Choose files"
      :accept="workspaceFileTypes.join(',')" :disabled="view.busy||view.uncertain||view.policyLoading" />
    </AcornFileUpload>
    <LoadingStatus v-if="view.selecting" message="Checking selected files…" />
    <template v-for="item in view.items" :key="item.id"><AcornButton v-if="item.phase==='uncertain'&&item.saved" variant="secondary"><button type="button" :disabled="view.busy" :aria-label="`Check saved state for ${item.file.name}`" @click="check(item.id)">Check saved state</button></AcornButton></template>
   </template>
  </AcornStack>
  </form>
 </CreateDrawer>
</template>
