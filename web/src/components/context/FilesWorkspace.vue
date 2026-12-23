<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { vDrawerScrollFade } from "../../composables/drawer-scroll-fade";
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import {agentContextShell,filesNavigationPage,type WorkspacePage} from "../../lib/workspace-navigation";
import WorkspaceSectionLayout from "../WorkspaceSectionLayout.vue";
import CollectionLoadingAnnouncement from "../tables/CollectionLoadingAnnouncement.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {AcornBadge,AcornBox,AcornButton,AcornCollection,AcornConfirmationDialog,AcornContentSection,AcornDrawer,AcornFileType,AcornInformationList,AcornInlineAlert,AcornLoadingIndicator,AcornMainContent,AcornSplitLayout,AcornStack,AcornSurfaceHeader,AcornTable} from '@es-agentflow/acorn-ui-vue';
import type {AcornCollectionRef,CollectionActionRequestDetail,CollectionQueryRequestDetail,CollectionResult,CollectionRowActivateRequestDetail,CollectionValue,DrawerOpenChangeDetail,FilterSetChangeDetail,FilterSetValue} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import FileUploadPanel from './FileUploadPanel.vue';
import WorkspaceFilePreview from './WorkspaceFilePreview.vue';
import {choiceFilter,choicesValue,filterChoices} from '../../lib/collection-filters';
import {routedViews} from '../../lib/routed-views';
import {createWorkspaceFileMutations} from '../../lib/workspace-file-mutations';
import {FilesSessionChangedError,workspaceFileTypes,workspaceFileSize,workspaceFilesPageSize,type FilesQuery,type WorkspaceFile,type WorkspaceFileDetail,type WorkspaceFilesRepository} from '../../lib/workspace-files';
const props=defineProps<{repository:WorkspaceFilesRepository;search:string;menuOpen:boolean;pages:readonly WorkspacePage[];link:(path:string)=>string;canSignOut:boolean}>();
const emit=defineEmits<{navigate:[path:string,replace:boolean];'open-navigation':[button:HTMLButtonElement];'sign-out':[]}>();
const parameters=computed(()=>new URLSearchParams(props.search)),selected=computed(()=>parameters.value.get('fileId')),uploading=computed(()=>parameters.value.get('uploadFiles')==='1');
const mutationRevision=ref(0),uploadPanel=ref<InstanceType<typeof FileUploadPanel>|null>(null),uploadCompleted=ref(false);
const collection=ref<AcornCollectionRef|null>(null);
const mutations=createWorkspaceFileMutations(props.repository,()=>mutationRevision.value++,{
 saved:()=>void load(),
 uploadComplete:()=>{uploadCompleted.value=true;},
 removed:id=>{
  if(!alive)return;
  if(selected.value===id)emit('navigate',url({fileId:null}),true);
  void load();
  void nextTick(focusCatalogHeading);
 },
});
const mutationState=computed(()=>{void mutationRevision.value;return{...mutations.state,deletion:{...mutations.state.deletion},busy:mutations.busy,uncertain:mutations.uncertain};});
const dialog=ref<'leave'|'signout'|'collision'|'delete'|null>(null);let decision:((answer:boolean)=>void)|undefined;
const confirmationSource = shallowRef<HTMLButtonElement | null>(null);
const page=computed(()=>{
 const requested=Number(parameters.value.get('filePage'));
 return Number.isSafeInteger(requested)&&requested>=1&&Number.isSafeInteger((requested-1)*workspaceFilesPageSize)?requested:1;
});
const query=computed<FilesQuery>(()=>{
 const p=parameters.value,size=p.get('fileSize')??'',type=p.get('fileType')??'';
 return {query:p.get('fileQuery')?.trim()??'',type:workspaceFileTypes.some(value=>value===type)?type:'',
  size:size==='small'||size==='medium'||size==='large'?size:'',offset:(page.value-1)*workspaceFilesPageSize};
});
const filterFields=[
 choiceFilter('type','Type',workspaceFileTypes.map(type=>({id:type,label:type})),{search:'local'}),
 choiceFilter('size','Size',[{id:'small',label:'Small'},{id:'medium',label:'Medium'},{id:'large',label:'Large'}]),
];
const filters=computed<FilterSetValue>(()=>({join:'and',items:[
 ...choicesValue('type',query.value.type?[query.value.type]:[]).items,
 ...choicesValue('size',query.value.size?[query.value.size]:[]).items,
]}));
const searchDraft=ref(query.value.query),files=shallowRef<WorkspaceFile[]>([]),total=ref(0),catalog=ref<'loading'|'ready'|'error'|'retired'>('loading'),catalogMessage=ref('');
const pageCount=computed(()=>Math.ceil(total.value/workspaceFilesPageSize));
const filtered=computed(()=>Boolean(query.value.query||query.value.type||query.value.size));
const catalogResult=computed<CollectionResult>(()=>{
 if(catalog.value==='loading')return {state:'ready'};
 if(catalog.value==='retired')return {state:'error',heading:catalogMessage.value,description:''};
 if(files.value.length)return {state:'ready'};
 if(catalog.value==='error')return {state:'error',heading:'Couldn’t load files.',description:'',action:{id:'retry',label:'Retry loading files'}};
 if(filtered.value)return {state:'no-results',heading:'No matching files.',description:'Try a different search or clear the filters.'};
 return {state:'empty',heading:'No files yet.',description:''};
});
const collectionValue=computed<CollectionValue>(()=>({
 title:'Files',
 headingLevel:1,
 search:{query:searchDraft.value,label:'Search files',size:'md',disabled:catalog.value==='retired'},
 filterSet:{fields:filterFields,value:filters.value,label:'Filter files',disabled:catalog.value==='retired'},
 filtered:filtered.value,
 primaryAction:{id:'upload',label:'Upload files',disabled:catalog.value==='retired'||mutationState.value.busy},
 actions:[{id:'refresh',label:'Refresh files',disabled:catalog.value==='loading'||catalog.value==='retired'}],
 ...(pageCount.value>1&&page.value<=pageCount.value&&(catalog.value==='ready'||catalog.value==='loading')?{
  pagination:{page:page.value,pageCount:pageCount.value,busy:catalog.value==='loading',disabled:searchDraft.value.trim()!==query.value.query},
 }:{}),
 result:catalogResult.value,
}));
const detail=shallowRef<WorkspaceFileDetail|null>(null),detailState=ref<'loading'|'ready'|'error'|'missing'|'retired'>('loading'),detailMessage=ref(''),downloading=ref(false),downloadMessage=ref(''),downloadFailed=ref(false);
const previewBounds={primaryMin:384,companionMin:320,companionMax:320};
const primary=ref<HTMLElement|null>(null),detailHeading=ref<HTMLElement|null>(null),lastOpener=shallowRef<{id:string;element:HTMLElement}|null>(null),narrow=ref(false);
const previewDrawer=ref<InstanceType<typeof AcornDrawer>|null>(null);
const previewReturn=shallowRef<HTMLElement|null>(null);
let alive=true,listRequest:AbortController|null=null,detailRequest:AbortController|null=null,downloadRequest:AbortController|null=null,searchTimer:ReturnType<typeof setTimeout>|undefined;
const blobs=new Map<string,ReturnType<typeof setTimeout>>();
function revoke(){for(const[url,timer]of blobs){clearTimeout(timer);URL.revokeObjectURL(url);}blobs.clear();}
function retire(){mutations.retire();decide(false);listRequest?.abort();detailRequest?.abort();downloadRequest?.abort();clearTimeout(searchTimer);revoke();files.value=[];total.value=0;detail.value=null;catalog.value='retired';detailState.value='retired';catalogMessage.value='The original Files session ended. Reopen the workspace.';detailMessage.value=catalogMessage.value;downloadMessage.value='';}
function url(changes:Record<string,string|null>={}){const p=new URLSearchParams(props.search);for(const[k,v]of Object.entries(changes)){if(v===null||v==='')p.delete(k);else p.set(k,v);}return`/context/files${p.size?'?'+p:''}`;}
async function load(){
 if(!alive||catalog.value==='retired')return;
 listRequest?.abort();
 const operation=listRequest=new AbortController(),owner=props.repository,q=query.value;
 files.value=[];
 catalog.value='loading';
 try{
  const result=await owner.list(q,operation.signal);
  if(!alive||listRequest!==operation||operation.signal.aborted||owner!==props.repository)return;
  total.value=result.total;
  const lastPage=Math.max(1,pageCount.value);
  if(page.value>lastPage){
   emit('navigate',url({filePage:lastPage>1?String(lastPage):null}),true);
   return;
  }
  files.value=result.files;
  catalog.value='ready';
 }catch(error){
  if(!alive||listRequest!==operation||operation.signal.aborted)return;
  if(error instanceof FilesSessionChangedError)retire();
  else catalog.value='error';
 }
}
async function open(){
 detailRequest?.abort();downloadRequest?.abort();downloading.value=false;revoke();detail.value=null;downloadMessage.value='';detailMessage.value='';const id=selected.value;if(!id||uploading.value||!alive||catalog.value==='retired')return;const operation=detailRequest=new AbortController(),owner=props.repository;detailState.value='loading';
 try{const result=await owner.read(id,operation.signal);if(!alive||detailRequest!==operation||operation.signal.aborted||id!==selected.value||owner!==props.repository)return;detail.value=result;detailState.value=result?'ready':'missing';if(result)files.value=files.value.map(file=>file.id===result.file.id?{...result.file}:file);else detailMessage.value='This file is unavailable.';}
 catch(error){if(!alive||detailRequest!==operation||operation.signal.aborted)return;if(error instanceof FilesSessionChangedError)retire();else{detailState.value='error';detailMessage.value='Couldn’t load this file. Try again.';}}
}
function ask(kind:'leave'|'signout'|'collision'|'delete', source: HTMLButtonElement | null = null){if(decision)return Promise.resolve(false);confirmationSource.value=source;dialog.value=kind;return new Promise<boolean>(resolve=>decision=resolve);}
function decide(answer:boolean){dialog.value=null;decision?.(answer);decision=undefined;}
async function requestWorkspaceLeave(action:()=>void|Promise<void>,signOut=false){if(signOut){if(mutations.requiresLeaveGuard&&!await ask('signout'))return false;retire();await action();return true;}if(mutations.busy){mutations.state.message='Wait for the current file change before leaving.';mutationRevision.value++;return false;}if(mutations.requiresLeaveGuard&&!await ask('leave'))return false;mutations.clear();await action();return true;}
function navigate(event:MouseEvent,path:string){if(event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;event.preventDefault();
 const element=event.currentTarget as HTMLElement;
 const id=element.dataset.fileId;
 void requestWorkspaceLeave(()=>{if(id)lastOpener.value={id,element};emit('navigate',path,false);});}
function openRow(event:CustomEvent<CollectionRowActivateRequestDetail>){
 const {id,row}=event.detail;
 void requestWorkspaceLeave(()=>{lastOpener.value={id,element:row};emit('navigate',url({fileId:id,uploadFiles:null}),false);});
}
function focusCatalogHeading(){collection.value?.element?.focusHeading({preventScroll:true});}
function uploadTrigger(){return collection.value?.element?.querySelector<HTMLButtonElement>('[data-acorn-collection-actions] acorn-button[variant="primary"] > button');}
function upload(){if(uploading.value){uploadPanel.value?.focusHeading();return;}void requestWorkspaceLeave(()=>emit('navigate',url({uploadFiles:'1',fileId:null}),false));}
function collectionAction(event:CustomEvent<CollectionActionRequestDetail>){
 if(event.detail.id==='upload')upload();
 else if(event.detail.id==='retry'||event.detail.id==='refresh')void load();
}
async function startUpload(){if(mutations.hasCollisions&&!await ask('collision'))return;await mutations.start(true);await nextTick();if(alive&&uploading.value&&!mutations.state.retired&&dialog.value===null&&document.activeElement===document.body)uploadPanel.value?.focusHeading();}
async function remove(source: HTMLButtonElement){const file=detail.value?.file;if(!file||!await ask('delete', source)||!alive||detail.value?.file.id!==file.id||catalog.value==='retired')return;await mutations.remove(file);}
function recordOpener(id:string|null){
 const opener=lastOpener.value;
 if(opener&&opener.id===id&&opener.element.isConnected)return opener.element;
 return id?primary.value?.querySelector<HTMLElement>(`[data-file-id="${CSS.escape(id)}"]`)??null:null;
}
async function close(replace=false){
 const id=selected.value,wasUpload=uploading.value;
 await requestWorkspaceLeave(async()=>{
  previewReturn.value=recordOpener(id)??collection.value?.element??null;
  emit('navigate',url({fileId:null,uploadFiles:null}),replace);
  if(wasUpload){
   await nextTick();
   const trigger=uploadTrigger();
   if(trigger)trigger.focus({preventScroll:true});
   else focusCatalogHeading();
  }
 });
}
function dismissPreview(event:CustomEvent<DrawerOpenChangeDetail>){
 if(event.target===previewDrawer.value?.element&&!event.detail.open)void close();
}
function search(event:CustomEvent<CollectionQueryRequestDetail>){
 searchDraft.value=event.detail.query;
 clearTimeout(searchTimer);
 searchTimer=setTimeout(()=>emit('navigate',url({fileQuery:searchDraft.value.trim(),filePage:null}),true),250);
}
function clearQuery(){
 clearTimeout(searchTimer);
 searchDraft.value='';
 emit('navigate',url({fileQuery:null,fileType:null,fileSize:null,filePage:null}),true);
}
function filter(event:CustomEvent<FilterSetChangeDetail>){
 const {value,validation}=event.detail;
 if(!validation.valid)return;
 clearTimeout(searchTimer);
 emit('navigate',url({fileQuery:searchDraft.value.trim(),fileType:filterChoices(value,'type')[0]??null,
  fileSize:filterChoices(value,'size')[0]??null,filePage:null}),true);
}
function changePage(next:number){
 if(catalog.value!=='ready'||next===page.value||next<1||next>pageCount.value||searchDraft.value.trim()!==query.value.query)return;
 emit('navigate',url({filePage:next>1?String(next):null}),false);
}
async function download(){
 const current=detail.value?.file;if(!current||downloading.value)return;downloadRequest?.abort();const operation=downloadRequest=new AbortController();downloading.value=true;downloadMessage.value='';downloadFailed.value=false;
 try{const bytes=await props.repository.download(current,operation.signal);if(!alive||operation!==downloadRequest||operation.signal.aborted||current.id!==selected.value)return;const source=URL.createObjectURL(new Blob([new Uint8Array(bytes).buffer],{type:'application/octet-stream'}));const link=document.createElement('a');link.href=source;link.download=current.name;document.body.append(link);link.click();link.remove();blobs.set(source,setTimeout(()=>{URL.revokeObjectURL(source);blobs.delete(source);},1000));downloadMessage.value='Download started.';}
 catch(error){if(!alive||operation!==downloadRequest||operation.signal.aborted)return;if(error instanceof FilesSessionChangedError)retire();else{downloadFailed.value=true;downloadMessage.value='Couldn’t download this file. Try again.';}}
 finally{if(operation===downloadRequest)downloading.value=false;}
}
const fileDateFormatter = new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' });
function date(value:string|null){return value?fileDateFormatter.format(new Date(value)):'—';}
async function focusHeading(){await nextTick();if(uploading.value)uploadPanel.value?.focusHeading();else if(selected.value)detailHeading.value?.focus({preventScroll:true});else focusCatalogHeading();}
watch([()=>query.value.query,()=>query.value.type,()=>query.value.size,page],([term,type,size],[previousTerm,previousType,previousSize])=>{
 clearTimeout(searchTimer);
 searchDraft.value=term;
 if(term!==previousTerm||type!==previousType||size!==previousSize)total.value=0;
 void load();
},{immediate:true});
watch(selected,()=>{if(selected.value)previewReturn.value=null;void open();},{immediate:true});
watch(uploading,value=>{if(value)void mutations.loadPolicy();},{immediate:true});
watch([uploadCompleted,dialog,uploading],([completed,confirmation,open])=>{
 if(!completed||confirmation)return;
 uploadCompleted.value=false;
 if(alive&&open&&!mutations.state.retired)void close(true);
},{flush:'post'});
watch(()=>mutationState.value.retired,value=>{if(value&&catalog.value!=='retired')retire();});
watch(primary,(element,_old,onCleanup)=>{if(!element)return;const measure=()=>narrow.value=element.getBoundingClientRect().width<960;measure();const observer=new ResizeObserver(measure);observer.observe(element);onCleanup(()=>observer.disconnect());},{flush:'post'});
onBeforeUnmount(()=>{alive=false;mutations.retire();decide(false);listRequest?.abort();detailRequest?.abort();downloadRequest?.abort();clearTimeout(searchTimer);revoke();});
defineExpose({focusHeading,requestWorkspaceLeave,requiresLeaveGuard:computed(()=>{void mutationRevision.value;return mutations.requiresLeaveGuard;}),contextBlocked:computed(()=>mutationState.value.busy||mutationState.value.uncertain),headingId:computed(()=>uploading.value?'files-upload-heading':selected.value?'files-detail-heading':'files-heading')});
holdStartupWhile(() => catalog.value === "loading" || (Boolean(selected.value) && detailState.value === "loading"));
</script>
<template>
 <AcornSplitLayout view="primary" primary-label="Workspace files">
  <template #primary><main ref="primary" class="files-workspace" aria-label="Files" :data-composition-type="routedViews.files.type"><WorkspaceSectionLayout :shell="agentContextShell" :view="filesNavigationPage" :active-page="filesNavigationPage.id"
     :navigation-pages="pages" :link="link" :compact="narrow" :menu-open="menuOpen"
     @navigate="(event, path) => navigate(event, link(path))" @open-navigation="$emit('open-navigation', $event)">
   <template #main-content>
    <AcornMainContent variant="constrained">
     <AcornStack>
      <AcornCollection id="files-heading" ref="collection" :value="collectionValue" @collection-action-request="collectionAction"
       @collection-query-request="search" @collection-filter-change-request="filter" @collection-clear-request="clearQuery"
       @pagination-page-request="changePage($event.detail.page)" @collection-row-activate-request="openRow">
       <AcornTable identity-size="compact">
        <table v-responsive-columns="tableColumns.workspaceFiles" class="workspace-files-table" aria-label="Workspace files" :aria-busy="catalog==='loading'">
         <colgroup><col /><col class="file-type-column" /><col class="file-size-column" /></colgroup>
         <thead><tr><th scope="col">File</th><th scope="col">Type</th><th scope="col" data-acorn-table-numeric>Size</th></tr></thead>
         <tbody>
          <tr v-if="catalog==='loading'"><td colspan="3"><CollectionLoadingState decorative message="Loading files…" /></td></tr>
          <tr v-for="file in files" :key="file.id" :data-acorn-collection-row="file.id" :data-selected="selected===file.id||undefined">
           <th scope="row">
            <AcornStack direction="inline">
             <TableRecordIdentity :name="file.name" :href="url({fileId:file.id,uploadFiles:null})"
              data-acorn-table-row-highlight :data-file-id="file.id" :aria-current="selected===file.id?'page':undefined"
              @activate="navigate($event,url({fileId:file.id,uploadFiles:null}))">
              <template #icon>
               <span data-acorn-table-icon aria-hidden="true"><AcornFileType :type="file.type" size="xs" variant="soft" /></span>
              </template>
             </TableRecordIdentity>
             <AcornBadge v-if="file.processing==='processing'" size="sm">Processing</AcornBadge>
             <AcornBadge v-else-if="file.processing==='unavailable'" size="sm" tone="warning">Unavailable</AcornBadge>
            </AcornStack>
           </th>
           <td>{{file.type||'—'}}</td>
           <td data-acorn-table-numeric>{{workspaceFileSize(file.size)}}</td>
          </tr>
         </tbody>
        </table>
       </AcornTable>
      </AcornCollection>
      <CollectionLoadingAnnouncement :loading="catalog==='loading'" message="Loading files…" />
     </AcornStack>
    </AcornMainContent>
   </template>
  </WorkspaceSectionLayout></main></template>
 </AcornSplitLayout>
  <Teleport to="body"><FileUploadPanel v-if="uploading" ref="uploadPanel" :mutations="mutations" :revision="mutationRevision"
   :return-focus="uploadTrigger() ?? collection?.element ?? null" :can-sign-out="canSignOut"
   @close="close" @start="startUpload" @refresh="load()" @sign-out="emit('sign-out')" /></Teleport>
  <Teleport to="body"><AcornDrawer ref="previewDrawer" :open="Boolean(selected)&&!uploading" controlled size="lg"
  :initial-focus-element="detailHeading" :final-focus-element="previewReturn??recordOpener(selected)??collection?.element" @drawer-open-change="dismissPreview">
  <section data-acorn-drawer-content data-collection-detail="File preview">
   <header><AcornSurfaceHeader>
    <AcornHeading slot="heading" size="sm"><h2 id="files-detail-heading" ref="detailHeading" class="file-preview-title" tabindex="-1" data-acorn-drawer-title :aria-label="detail?.file.name??'File preview'"><span class="file-preview-title-full">{{detail?.file.name??'File preview'}}</span><span class="file-preview-title-compact" aria-hidden="true">File preview</span></h2></AcornHeading>
    <AcornButton slot="dismiss" variant="ghost" size="sm"><button type="button" data-acorn-drawer-close aria-label="Close file preview"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton>
   <AcornButton v-if="detail" slot="actions" variant="primary" size="sm" :loading="downloading"><button type="button" aria-label="Export original file" :disabled="downloading||detailState==='retired'" @click="download"><AppIcon name="action.download" data-acorn-button-icon="start" /><span class="file-preview-export-label">Export</span></button></AcornButton>
   <DrawerDeleteMenu v-if="detail" slot="actions" label="Delete file"
    :disabled-reason="mutationState.busy ? 'Wait for the current operation to finish.' : mutationState.uncertain ? 'Resolve the previous file change before deleting this file.' : undefined"
    @select="remove" />
   </AcornSurfaceHeader></header>
   <div v-drawer-scroll-fade data-acorn-drawer-body>
    <AcornSplitLayout :view="detail?'split':'primary'" companion-position="end" :resizable="false" :bounds="previewBounds"
     primary-label="File content" companion-label="File information">
     <template #primary><AcornBox inset="md"><AcornStack direction="block" align="stretch">
      <AcornInlineAlert v-if="downloadMessage" :tone="downloadFailed?'critical':'success'" announcement="polite"><div data-acorn-inline-alert-message>{{downloadMessage}}</div></AcornInlineAlert>
      <AcornInlineAlert v-if="mutationState.deletion.message" :tone="mutationState.deletion.phase==='deleting'?'info':'warning'" announcement="polite">
       <div data-acorn-inline-alert-message>{{mutationState.deletion.message}}</div>
       <div v-if="mutationState.deletion.phase==='uncertain'" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" :disabled="mutationState.busy" @click="mutations.checkDeletion">Check deletion state</button></AcornButton></div>
      </AcornInlineAlert>
      <AcornInlineAlert v-if="detailState==='error'" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{detailMessage}}</div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="open">Retry preview</button></AcornButton></div></AcornInlineAlert>
      <template v-else-if="!detail&&detailState==='loading'"><AcornLoadingIndicator variant="spinner" aria-hidden="true" /><AcornText size="sm" role="status"><p>Loading file preview…</p></AcornText></template>
      <AcornInlineAlert v-else-if="!detail" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{detailMessage||'This file is unavailable.'}}</div></AcornInlineAlert>
      <WorkspaceFilePreview v-else :key="detail.file.id" :detail="detail" :repository="repository" @session-ended="retire" />
     </AcornStack></AcornBox></template>
     <template v-if="detail" #companion><AcornBox inset="md">
      <AcornContentSection layout="stacked" body-surface="plain">
       <AcornHeading slot="heading"><h3>Details</h3></AcornHeading>
       <AcornStack>
        <AcornInformationList layout="stacked" separators="none" value-width="full"><dl>
         <div><dt><AcornText size="sm" tone="secondary"><span>Type</span></AcornText></dt><dd><AcornText size="md"><span>{{detail.file.type||'Unknown'}}</span></AcornText></dd></div>
         <div><dt><AcornText size="sm" tone="secondary"><span>Size</span></AcornText></dt><dd><AcornText size="md"><span>{{workspaceFileSize(detail.file.size)}}</span></AcornText></dd></div>
         <div><dt><AcornText size="sm" tone="secondary"><span>Uploaded</span></AcornText></dt><dd><AcornText size="md"><span>{{date(detail.file.uploadedAt)}}</span></AcornText></dd></div>
        </dl></AcornInformationList>
       </AcornStack>
      </AcornContentSection>
     </AcornBox></template>
    </AcornSplitLayout>
   </div>
  </section>
 </AcornDrawer></Teleport>
 <Teleport to="body"><AcornConfirmationDialog :open="dialog!==null" :final-focus-element="confirmationSource" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{dialog==='delete'?'Delete file':dialog==='signout'?'Sign out':dialog==='collision'?'Upload possible duplicates':'Leave Files'}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{dialog==='delete'?`Delete ${detail?.file.name??'this file'}? This removes the file from the workspace. You can’t recover it after deletion.`:dialog==='collision'?'Files with the same name and size are already listed. Their contents may differ. Upload another copy?':'Local queued files will be discarded. A file change already sent may still finish. Leaving will not repeat it.'}}</p></AcornText></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>{{dialog==='delete'?'Keep file':dialog==='signout'?'Stay signed in':dialog==='collision'?'Review queue':'Stay in Files'}}</button></AcornButton><AcornButton :variant="dialog==='delete'?'destructive':'primary'"><button type="button" data-acorn-confirmation-dialog-confirm>{{dialog==='delete'?'Delete file':dialog==='signout'?'Sign out':dialog==='collision'?'Upload another copy':'Discard and leave'}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>
.files-workspace { height:100%; min-width:0; }
.workspace-files-table { min-inline-size: 33rem; }
.file-type-column { inline-size: 5rem; }
.file-size-column { inline-size: 7rem; }
.file-preview-title-compact { display:none; }
@media (max-width: 42rem) { .file-preview-title-full { display:none; } .file-preview-title-compact { display:inline; } }
@media (max-width: 42rem) { .file-preview-export-label { display:none; } }
</style>
