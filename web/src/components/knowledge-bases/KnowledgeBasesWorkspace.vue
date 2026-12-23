<script setup lang="ts">
import { AcornText } from '../AcornTypography';
import { createVisibilityAwarePoller } from "../../lib/query-cache";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue';
import {createKnowledgeBaseSearch} from '../../lib/knowledge-base-search';
import type {KnowledgeBaseSearchOptions} from '../../lib/knowledge-base-search';
import {mapKnowledgeBaseDocument} from '../../lib/knowledge-base-document-preview';
import type {KnowledgeBaseDocumentPreviewState} from '../../lib/knowledge-base-document-preview';
import KnowledgeBaseList from './KnowledgeBaseList.vue';
import KnowledgeBaseCreate from './KnowledgeBaseCreate.vue';
import type { KnowledgeBaseSort, KnowledgeBaseSortField, KnowledgeBaseSummary, KnowledgeBasesRepository, KnowledgeBaseRecord, KnowledgeBaseDetailState, KnowledgeBaseDetailTab } from '../../lib/knowledge-bases';
import type { KnowledgeBaseFile, KnowledgeBaseContentPage } from "../../lib/responses/knowledge-bases.ts";
import type { FileUploadItem } from '@es-agentflow/acorn-ui-vue';
import { defaultKnowledgeBaseDraft,validateKnowledgeBaseAdvanced,validateKnowledgeBaseCommon,validateKnowledgeBaseFiles } from '../../lib/knowledge-base-create';
import type { KnowledgeBaseFileOperations,KnowledgeBaseFileRow } from '../../lib/knowledge-base-files';
import type { KnowledgeBaseRowOperations } from '../../lib/knowledge-base-row-operations';
import type { KnowledgeBaseCreation,KnowledgeBaseCreationStore } from '../../lib/knowledge-base-creation';
import type { KnowledgeBaseCreateDraft } from '../../lib/knowledge-base-create';

import type { ModelAccessRepository } from '../../lib/model-access-repository';
import { KbAvailabilitySessionError, type KbAvailabilityRepository } from '../../lib/kb-availability';
import type { KbAvailabilityActivity } from '../../lib/kb-availability-activity';
const props = defineProps<{ availabilityRepository?:KbAvailabilityRepository;availabilityActivity?:KbAvailabilityActivity;modelAccess:ModelAccessRepository|null; repository: KnowledgeBasesRepository; creationStore:KnowledgeBaseCreationStore; rowOperations:KnowledgeBaseRowOperations; fileOperations:KnowledgeBaseFileOperations; contextKey:string; targetLabel:string; recoveryAvailable?:boolean;blockedKbIds?:ReadonlySet<string> }>();
const records = shallowRef<KnowledgeBaseSummary[]>([]);
const verifying=ref(false), availabilityError=ref('');
let verification:AbortController|undefined;
async function changeAvailability(row:KnowledgeBaseSummary,value:boolean|null){
 const repo=props.availabilityRepository,activity=props.availabilityActivity,key=props.contextKey;
 if(!repo||!activity||verifying.value||!row.availability?.editable||value===null||activity.blocked(key,row.id))return;
 const check=verification=new AbortController();
 verifying.value=true;
 availabilityError.value='';
 try{
  const before=await repo.read(row.id,check.signal);
  if(check.signal.aborted||repo!==props.availabilityRepository||key!==props.contextKey||!activity.observe(before.owner))return;
  if(!before.canChange||row.availability.enabled!==before.available){
   availabilityError.value='Availability or access changed. Review the current setting before trying again.';
  }else await activity.run(key,props.targetLabel,repo,before,value);
  if(!check.signal.aborted&&key===props.contextKey)await loadList();
 }catch(error){
  if(error instanceof KbAvailabilitySessionError)activity.retire();
  else if(!check.signal.aborted)availabilityError.value='Couldn’t verify availability. No change was sent.';
 }finally{if(verification===check)verifying.value=false;}
}
onBeforeUnmount(()=>verification?.abort());
const state = ref<'loading' | 'ready' | 'error'>('loading');
const query = ref('');
const groups = ref<readonly string[]>([]);
const sort = ref<KnowledgeBaseSort>(null);
const recoveryOpen=ref(false),recoverySource=shallowRef<HTMLElement|null>(null),detailSource=shallowRef<HTMLButtonElement|null>(null);
function openRecovery(source:HTMLElement){clearDocumentPreview();resetSearchPreview();generation++;detailRequest?.abort();detailRequest=null;detailId.value=null;detailSource.value=null;record.value=null;files.value=[];content.value=null;createOpen.value=false;recoverySource.value=source;recoveryOpen.value=true;}
async function closeRecovery(){const source=recoverySource.value;recoveryOpen.value=false;recoverySource.value=null;await nextTick();if(source?.isConnected)source.focus({preventScroll:true});}
const detailId=ref<string|null>(null), detailTitle=ref('Knowledge base');
const record=shallowRef<KnowledgeBaseRecord|null>(null), files=shallowRef<KnowledgeBaseFile[]>([]), content=shallowRef<KnowledgeBaseContentPage|null>(null);
const detailState=ref<KnowledgeBaseDetailState>('loading'), detailTab=ref<KnowledgeBaseDetailTab>('overview');
const searchState=createKnowledgeBaseSearch();
const searchPreviewOpen=ref(false);
const searchPreviewSource=shallowRef<HTMLButtonElement|null>(null);
function openSearchPreview(source:HTMLButtonElement|null){
 if(!detailId.value||!record.value||searchPreviewOpen.value)return;
 searchPreviewSource.value=source;
 searchPreviewOpen.value=true;
}
function closeSearchPreview(){searchPreviewOpen.value=false;searchState.cancel();}
function resetSearchPreview(){searchPreviewOpen.value=false;searchPreviewSource.value=null;searchState.reset();}
function retrySearch(){if(searchPreviewOpen.value&&detailId.value&&['ready','pending'].includes(detailState.value))void searchState.retry(props.repository,detailId.value);}
function runSearch(options:KnowledgeBaseSearchOptions){if(searchPreviewOpen.value&&detailId.value&&['ready','pending'].includes(detailState.value))void searchState.run(props.repository,detailId.value,options);}
function rerunSearch(options:KnowledgeBaseSearchOptions,source:HTMLButtonElement|null){openSearchPreview(source);runSearch(options);}
const documentPreview=shallowRef<KnowledgeBaseDocumentPreviewState|null>(null),detailError=ref<string|null>(null);
const documentCache=new Map<string,ReturnType<typeof mapKnowledgeBaseDocument>>();
let previewRequest:AbortController|null=null,previewSource:HTMLElement|null=null,previewSerial=0;
function clearDocumentPreview(){previewRequest?.abort();previewRequest=null;documentPreview.value=null;previewSource=null;}
async function closeDocumentPreview() {
 const source = previewSource, current = detailId.value;
 clearDocumentPreview();
 await nextTick();
 requestAnimationFrame(() => requestAnimationFrame(() => {
  if (detailId.value !== current || searchPreviewOpen.value || documentPreview.value) return;
  const target = source?.isConnected && source.getClientRects().length ? source
   : document.querySelector<HTMLButtonElement>('acorn-drawer[open] [data-acorn-tabs-tab="files"]');
  target?.focus({ preventScroll: true });
 }));
}
async function openDocument(row:KnowledgeBaseFileRow,source:HTMLElement|null){
 const id=detailId.value,repository=props.repository;if(!id||!repository.document||!row.documentId&&!row.path||detailState.value!=='ready')return;
 previewRequest?.abort();const key=String(++previewSerial);previewSource=source;
 const cacheKey=JSON.stringify([props.contextKey,id,record.value?.updatedAt??'',row.documentId??'',row.path??'',row.generation??'',row.source.last_modified??'']);
 const cached=documentCache.get(cacheKey);
 if(cached){
  documentCache.delete(cacheKey);documentCache.set(cacheKey,cached);
  documentPreview.value={status:'ready',row,key,document:cached};
  return;
 }
 const current=previewRequest=new AbortController();documentPreview.value={status:'loading',row,key};
 try{const result=await repository.document(id,{documentId:row.documentId,filePath:row.path},current.signal);if(current!==previewRequest||current.signal.aborted||id!==detailId.value||repository!==props.repository)return;const mapped=mapKnowledgeBaseDocument(row,result);documentCache.delete(cacheKey);documentCache.set(cacheKey,mapped);while(documentCache.size>30){const oldest=documentCache.keys().next().value;if(oldest===undefined)break;documentCache.delete(oldest);}documentPreview.value={status:'ready',row,key,document:mapped};}
 catch{if(current===previewRequest&&!current.signal.aborted&&id===detailId.value){documentPreview.value=null;detailError.value='Couldn’t preview the file.';detailState.value='content-error';}}
 finally{if(current===previewRequest)previewRequest=null;}
}

const createOpen=ref(false),createDraft=ref(defaultKnowledgeBaseDraft()),createItems=shallowRef<readonly FileUploadItem[]>([]),createErrors=ref<Record<string,string>>({}),createError=ref<string|null>(null);
const creationEntryId=ref<string|null>(null);
const creationEntry=computed(()=>props.creationStore.entries.value.find(entry=>entry.submissionId===creationEntryId.value));
const createBusy=computed(()=>Boolean(creationEntry.value&&['preparing','submitting'].includes(creationEntry.value.phase)));
const createBlocked=computed(()=>Boolean(creationEntry.value&&['uncertain','accepted'].includes(creationEntry.value.phase)));
const pending=computed(()=>props.creationStore.pending(props.contextKey));
const visibleRecords=computed(()=>[...records.value,...pending.value.filter(row=>!records.value.some(saved=>saved.id===row.id))]);
const rowStates=computed(()=>Object.fromEntries(props.rowOperations.entries.value.filter(entry=>entry.contextKey===props.contextKey).map(entry=>[entry.id,entry])));
const fileStates=computed(()=>props.fileOperations.entries.value.filter(entry=>entry.contextKey===props.contextKey&&entry.kbId===detailId.value));
let lastFileRead=Math.max(0,...props.fileOperations.entries.value.map(entry=>entry.readVersion));
function clearDocumentCacheFor(kbId?: string | null) {
 if (!kbId) { documentCache.clear(); return; }
 const prefix = JSON.stringify([props.contextKey, kbId]).slice(0, -1) + ',';
 for (const key of documentCache.keys()) {
  if (key.startsWith(prefix)) documentCache.delete(key);
 }
}
watch(()=>props.fileOperations.entries.value,entries=>{
  const current=entries.filter(entry=>entry.contextKey===props.contextKey&&entry.kbId===detailId.value&&entry.snapshot&&entry.readVersion>lastFileRead).sort((a,b)=>b.readVersion-a.readVersion)[0];
  if(!current?.snapshot)return;clearDocumentCacheFor(current.kbId);lastFileRead=current.readVersion;detailRequest?.abort();detailRequest=null;record.value=current.snapshot.record;files.value=current.snapshot.files;content.value=current.snapshot.content;detailState.value='ready';
  props.creationStore.observeRecords(props.contextKey, [current.snapshot.record], 'detail');
});
function uploadFiles(selected:readonly File[]){if(record.value&&detailState.value==='ready'&&!props.blockedKbIds?.has(record.value.id))void props.fileOperations.run(props.contextKey,props.targetLabel,props.repository,record.value,files.value,{kind:'upload',files:selected});}
function removeFile(file:KnowledgeBaseFileRow){if(record.value&&detailState.value==='ready'&&!props.blockedKbIds?.has(record.value.id))void props.fileOperations.run(props.contextKey,props.targetLabel,props.repository,record.value,files.value,{kind:'delete',file});}
let lastRowRead=Math.max(0,...props.rowOperations.entries.value.map(entry=>entry.readVersion));
watch(()=>props.rowOperations.entries.value,entries=>{
  for(const entry of entries){if(entry.contextKey!==props.contextKey)continue;if(entry.kind==='delete'&&entry.phase==='accepted'){clearDocumentCacheFor(entry.id);props.creationStore.markDeleted(props.contextKey,entry.id);if(detailId.value===entry.id){generation++;void closeDetail();}}
    if(entry.readVersion>lastRowRead&&entry.rows){clearDocumentCacheFor(entry.id);lastRowRead=entry.readVersion;request?.abort();request=null;acceptList(entry.rows);}
  }
});
function refreshRecord(row:KnowledgeBaseSummary){if(props.blockedKbIds?.has(row.id))return;void props.rowOperations.run(props.contextKey,props.targetLabel,props.repository,row,'refresh');}
function deleteRecord(row:KnowledgeBaseSummary){if(props.blockedKbIds?.has(row.id))return;void props.rowOperations.run(props.contextKey,props.targetLabel,props.repository,row,'delete');}
let generation=0,mounted=true;
let uncertainSeen=false;
watch(()=>creationEntry.value?.phase,phase=>{
  if(phase==='uncertain')uncertainSeen=true;
  if(phase==='accepted'&&uncertainSeen&&createOpen.value&&creationEntry.value?.contextKey===props.contextKey){uncertainSeen=false;void acceptCreation(creationEntry.value,props.repository,generation);}
});
const createValidationAttempt=ref(0),createSession=ref(0);
const createSource=shallowRef<HTMLButtonElement|null>(null);
let sourceSerial=0;
function openCreate(source:HTMLButtonElement){
  recoveryOpen.value=false;recoverySource.value=null;
  clearDocumentPreview();resetSearchPreview();generation++;detailRequest?.abort();detailRequest=null;detailId.value=null;detailSource.value=null;record.value=null;files.value=[];content.value=null;createSource.value=source;
  const unresolved=props.creationStore.entries.value.find(entry=>entry.contextKey===props.contextKey&&['preparing','submitting','uncertain'].includes(entry.phase));
  uncertainSeen=unresolved?.phase==='uncertain';creationEntryId.value=unresolved?.submissionId??null;createDraft.value=unresolved?JSON.parse(JSON.stringify(unresolved.draft)):defaultKnowledgeBaseDraft();createItems.value=unresolved?unresolved.files.map(file=>({id:`source-${++sourceSerial}`,file,status:'selected' as const})):[];createErrors.value={};createError.value=unresolved?.error??null;createSession.value++;createOpen.value=true;
}
function closeCreate(){generation++;createOpen.value=false;}
async function checkCreate(){
  const entry=creationEntry.value;
  if(entry?.phase!=='uncertain')return;
  await props.creationStore.check(entry.submissionId);
  if(creationEntryId.value===entry.submissionId&&createOpen.value)createError.value=creationEntry.value?.error??null;
}
function updateCreateDraft(draft:KnowledgeBaseCreateDraft){if(createBusy.value||createBlocked.value)return;const sizeChanged=draft.chunkSize!==createDraft.value.chunkSize;createDraft.value=draft;if(sizeChanged){const problems=validateKnowledgeBaseAdvanced(draft),errors={...createErrors.value};for(const key of ['chunkSize','chunkOverlap']){if(problems[key])errors[key]=problems[key];else delete errors[key];}createErrors.value=errors;}}
function chooseCreateFiles(files:readonly File[]){if(createBusy.value||createBlocked.value)return;const error=validateKnowledgeBaseFiles(files),errors={...createErrors.value};if(error)errors.files=error;else delete errors.files;createErrors.value=errors;if(error)return;createItems.value=[...createItems.value,...files.map(file=>({id:`source-${++sourceSerial}`,file,status:'selected' as const}))];}
function removeCreateFile(id:string){if(!createBusy.value&&!createBlocked.value)createItems.value=createItems.value.filter(item=>item.id!==id);}
async function submitCreate(submittedDraft?:KnowledgeBaseCreateDraft){
  if(!createOpen.value||createBusy.value||createBlocked.value)return;
  const draft=submittedDraft??createDraft.value;createDraft.value=draft;
  createErrors.value={...validateKnowledgeBaseCommon(draft,createItems.value),...validateKnowledgeBaseAdvanced(draft)};
  if(Object.keys(createErrors.value).length){createValidationAttempt.value++;return;}
  const original=props.repository,started=++generation;createError.value=null;
  const submission=props.creationStore.submit(props.contextKey,props.targetLabel,original,draft,createItems.value.map(item=>item.file));
  creationEntryId.value=props.creationStore.entries.value.at(-1)!.submissionId;
  const result=await submission;
  if(!mounted||original!==props.repository||started!==generation||!createOpen.value)return;
  if(result.phase!=='accepted'){createError.value=result.error;return;}
  await acceptCreation(result,original,started);
}
async function acceptCreation(result:KnowledgeBaseCreation,original:KnowledgeBasesRepository,started:number){
  createDraft.value=defaultKnowledgeBaseDraft();createItems.value=[];createErrors.value={};createOpen.value=false;
  if(!result.id){await loadList(true);return;}
  const [,savedResult]=await Promise.allSettled([
    loadList(true),
    original.retrieve(result.id,new AbortController().signal),
  ]);
  if(savedResult.status==='fulfilled'&&mounted&&original===props.repository&&started===generation){
    const saved=savedResult.value;
    detailId.value=saved.id;detailTitle.value=saved.name;detailTab.value='overview';void loadDetail(saved);
  }
}
let detailRequest:AbortController|null=null;
async function loadDetail(saved?:KnowledgeBaseRecord,retainCurrent=false) {
  detailError.value=null;detailRequest?.abort();const current=detailRequest=new AbortController(), id=detailId.value;
  if(!id)return;
  clearDocumentCacheFor(id);
  if(!retainCurrent){record.value=null;files.value=[];content.value=null;detailState.value='loading';}
  else detailState.value='content-loading';
  try {
    const result=saved??await props.repository.retrieve(id,current.signal);
    if(current!==detailRequest||current.signal.aborted||id!==detailId.value)return;
    props.creationStore.observeRecords(props.contextKey, [result], 'detail');
    record.value=result;detailState.value='content-loading';
    try {
      const [nextFiles,nextContent]=await Promise.all([props.repository.files(id,current.signal),props.repository.content(id,current.signal)]);
      if(current!==detailRequest||current.signal.aborted||id!==detailId.value)return;
      files.value=nextFiles;content.value=nextContent;detailState.value='ready';
    } catch { if(current===detailRequest&&!current.signal.aborted){files.value=[];content.value=null;detailState.value='content-error';} }
  } catch { if(current===detailRequest&&!current.signal.aborted){
    const placeholder=pending.value.find(row=>row.id===id);
    if(placeholder){record.value={...placeholder,chunkSize:null,vectorDatabase:null,createdAt:null,visibility:null,agents:[],processingStats:null};files.value=[];content.value=null;detailState.value='pending';}
    else detailState.value='retrieve-error';
  } }
}
function selectRecord(row:KnowledgeBaseSummary,source:HTMLButtonElement) { recoveryOpen.value=false;recoverySource.value=null; resetSearchPreview();clearDocumentPreview();detailError.value=null;lastFileRead=Math.max(0,...props.fileOperations.entries.value.map(entry=>entry.readVersion));generation++;createOpen.value=false;detailId.value=row.id;detailTitle.value=row.name;detailSource.value=source;detailTab.value='overview';void loadDetail(); }
async function closeDetail() {
  resetSearchPreview();clearDocumentPreview();detailError.value=null;const source=detailSource.value;detailRequest?.abort();detailRequest=null;detailId.value=null;detailSource.value=null;record.value=null;files.value=[];content.value=null;detailTab.value='overview';
  await nextTick();if(source?.isConnected)source.focus({preventScroll:true});
}
function setDetailTab(tab:KnowledgeBaseDetailTab){detailTab.value=tab;}
defineExpose({recoveryOpen,recoverySource,detailSource,openRecovery,closeRecovery,searchState,searchPreviewOpen,searchPreviewSource,openSearchPreview,closeSearchPreview,runSearch,retrySearch,rerunSearch,documentPreview,detailError,openDocument,closeDocumentPreview,fileStates,uploadFiles,removeFile,detailId,detailTitle,record,files,content,detailState,detailTab,loadDetail,closeDetail,setDetailTab});
function sortBy(next: KnowledgeBaseSort) { sort.value = next; }
function acceptList(rows: KnowledgeBaseSummary[]) {
  const selected = detailId.value
    ? props.creationStore.entries.value.find(entry => entry.contextKey === props.contextKey &&
      entry.id === detailId.value && !entry.removed && !entry.indexingOutcome)
    : undefined;
  props.creationStore.observeRecords(props.contextKey, rows, 'list');
  records.value = rows;
  state.value = 'ready';
  if (selected && props.creationStore.entries.value.find(entry => entry.submissionId === selected.submissionId)?.indexingOutcome) {
    void loadDetail(undefined, Boolean(record.value));
  }
}
let request: AbortController | null = null;
async function loadList(silent=false) {
  if(silent&&request)return;
  request?.abort();const current = request = new AbortController();if(!silent)state.value = 'loading';
  try {
    const rows = await props.repository.list({ include_unavailable: true, signal: current.signal });
    if (request !== current || current.signal.aborted) return;
    acceptList(rows);
  } catch {
    if (!silent&&request === current && !current.signal.aborted) state.value = 'error';
  } finally { if(request===current)request=null; }
}
watch(() => props.repository, () => {
  documentCache.clear();
  createOpen.value=false;createSession.value=0;createSource.value=null;creationEntryId.value=null;
  createDraft.value=defaultKnowledgeBaseDraft();createItems.value=[];createErrors.value={};createError.value=null;
  recoveryOpen.value=false;recoverySource.value=null;resetSearchPreview();clearDocumentPreview();detailError.value=null;generation++;
  lastRowRead=Math.max(0,...props.rowOperations.entries.value.map(entry=>entry.readVersion));
  detailRequest?.abort();detailRequest=null;detailId.value=null;detailSource.value=null;record.value=null;files.value=[];content.value=null;
  records.value=[];query.value='';groups.value=[];sort.value=null;void loadList();
}, { immediate: true });
const indexingPoller = createVisibilityAwarePoller({
  baseMs: 3000,
  maxMs: 12000,
  onPoll: () => { if (state.value === 'ready') return loadList(true); },
});
watch(() => props.creationStore.needsPolling(props.contextKey), needed => {
  if (needed) indexingPoller.start();
  else indexingPoller.stop();
}, { immediate: true });
onBeforeUnmount(() => { documentCache.clear();resetSearchPreview();clearDocumentPreview();mounted=false;generation++;indexingPoller.stop();request?.abort();request = null;detailRequest?.abort();detailRequest=null; });
holdStartupWhile(() => state.value === "loading" || (Boolean(detailId.value) && detailState.value === "loading"));
</script>
<template>
  <AcornText v-if="availabilityError" role="alert"><p>{{availabilityError}}</p></AcornText>
  <KnowledgeBaseList :availability-busy="verifying || !availabilityRepository" :availability-blocked="id=>!!availabilityActivity?.blocked(contextKey,id)" @availability="changeAvailability" :blocked-kb-ids="blockedKbIds" :can-recover="Boolean(recoveryAvailable)" @activity="openRecovery($event)" :records="visibleRecords" :operations="rowStates" :can-refresh="Boolean(repository.refresh)" :can-delete="Boolean(repository.delete)" :state="state" :query="query" :groups="groups" :sort="sort" @query="query = $event" @groups="groups = $event" @sort="sortBy" @retry="loadList()" @select="selectRecord" @create="openCreate" @refresh="refreshRecord" @delete="deleteRecord" />
  <Teleport to="body">
    <KnowledgeBaseCreate :model-access="modelAccess" v-if="createSession" :key="createSession" :open="createOpen" :return-focus="createSource"
      :draft="createDraft" :items="createItems" :errors="createErrors" :error="createBusy ? null : creationEntry?.error ?? createError"
      :busy="createBusy" :blocked="createBlocked" :can-check="creationEntry?.phase==='uncertain'" :checking="Boolean(creationEntry?.checking)"
      :validation-attempt="createValidationAttempt" @draft="updateCreateDraft" @choose="chooseCreateFiles"
      @remove="removeCreateFile" @submit="submitCreate()" @close="closeCreate" @check="checkCreate" />
  </Teleport>
</template>
