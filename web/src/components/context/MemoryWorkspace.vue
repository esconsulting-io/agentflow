<script setup lang="ts">
import DrawerRegion from "../DrawerRegion.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,onMounted,ref,shallowRef,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornCollection,AcornDataTable,AcornDrawer,AcornEmptyState,AcornHeading,AcornStack,AcornSurfaceHeader,AcornText} from '@esconsulting-io/acorn-ui-vue';
import type {AcornDataTableInstance,CollectionValue,CollectionActionRequestDetail,DataTableColumn,DataTableValue,DrawerOpenChangeDetail,FilterSetChangeDetail} from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import MemoryCapabilityPage from './MemoryCapabilityPage.vue';
import {createMemoryCreation} from '../../lib/memory-creation';
import {choiceFilter,choicesValue,filterChoices} from '../../lib/collection-filters';
import type {MemoryCapabilityRepository} from '../../lib/memory-capability';
import {MemoryCatalogSessionError,MemoryDeleteError,memoryDate,type MemoryDeletionView,type MemoryDeleteResult,type MemoryCatalogRepository,type MemoryDetailView,type MemoryFilter,type SavedMemory} from '../../lib/memory-catalog';
const props=defineProps<{repository:MemoryCatalogRepository;capabilityRepository:MemoryCapabilityRepository;search:string}>();
const emit=defineEmits<{navigate:[path:string,replace:boolean]}>(),root=ref<HTMLElement|null>(null),capability=ref<InstanceType<typeof MemoryCapabilityPage>|null>(null);
const creationController=shallowRef<ReturnType<typeof createMemoryCreation>|null>(null),creationRevision=ref(0),unknownCreation=ref(false),creationLeaveOpen=ref(false),creationLeaveFinalFocus=shallowRef<HTMLElement|null>(null),creationSignOut=ref(false),creationLeaveReason=ref<'dirty'|'uncertain'|'sent'|'new'>('dirty');let creationDecision:((accepted:boolean)=>void)|undefined,creationLeaveReturns=false;
const params=computed(()=>new URLSearchParams(props.search)),selected=computed(()=>params.value.get('memoryId'));
const settingsPlacement=computed(()=>params.value.get('memoryLayout')||'above');
const settingsOpen=ref(false),settingsLauncher=ref<HTMLButtonElement|null>(null),settingsHeading=ref<HTMLElement|null>(null);
function changeSettingsDrawer(event:CustomEvent<DrawerOpenChangeDetail>){if(event.detail.open||!capability.value?.contextBlocked)settingsOpen.value=event.detail.open;}
const isCreating=computed(()=>params.value.get('memoryCreate')==='1');
const creationView=computed(()=>{void creationRevision.value;const state=creationController.value?.state;return isCreating.value&&!retired&&state&&state.phase!=='retired'?{...state,draft:{...state.draft}}:null;});
const creationRequired=computed(()=>{void creationRevision.value;return Boolean(creationController.value&&(creationController.value.blocked||creationController.value.dirty));});
const creationBusy=computed(()=>{void creationRevision.value;return Boolean(creationController.value?.blocked);});
const filter=computed<MemoryFilter>(()=>({scope:params.value.get('memoryScope')==='all'?'all':'user',kind:params.value.get('memoryKind')==='core'?'core':params.value.get('memoryKind')==='archival'?'archival':null}));
const rows=shallowRef<SavedMemory[]>([]),total=ref(0),nextOffset=ref<number|null>(null),phase=ref<'loading'|'ready'|'error'|'retired'>('loading'),message=ref(''),moreBusy=ref(false),query=ref('');
const deletionPhase=ref<MemoryDeletionView['phase']>('idle'),deletionMessage=ref(''),deleteTarget=shallowRef<SavedMemory|null>(null),notice=ref(''),leaveOpen=ref(false);
const deletionBlocked=computed(()=>['confirming','deleting','uncertain','checking'].includes(deletionPhase.value));
const deletion=computed<MemoryDeletionView>(()=>({phase:deletionPhase.value,message:deletionMessage.value,supported:Boolean(props.repository.remove),blocked:deletionBlocked.value,canDelete:Boolean(props.repository.remove)&&deletionPhase.value==='idle'&&!capability.value?.contextBlocked&&!creationView.value&&companion.value?.state==='ready'&&!retired}));
let deletionRequest:AbortController|null=null,leaveDecision:((accepted:boolean)=>void)|undefined;
const companion=shallowRef<MemoryDetailView|null>(null),panelOpen=computed(()=>companion.value!==null||creationView.value!==null),returnRequested=ref(false);
let alive=true,retired=false,listRequest:AbortController|null=null,detailRequest:AbortController|null=null,returnTarget:HTMLElement|null=null,returnId:string|null=null;
const MemoryTable=AcornDataTable as new()=>AcornDataTableInstance<SavedMemory>;
const columns:DataTableColumn<SavedMemory>[]=[{id:'content',label:'Content',value:r=>r.content,identity:true,minWidth:'13rem',responsivePriority:'primary'},{id:'kind',label:'Kind',value:r=>r.kind==='core'?'Core':'Archival',width:'1%',minWidth:'6rem',responsivePriority:'primary'},{id:'scope',label:'Memory scope',value:r=>r.scope==='user'?'User':'Agent',width:'1%',minWidth:'7rem',responsivePriority:'secondary'},{id:'updated',label:'Updated',value:r=>memoryDate(r.updated_at),minWidth:'10rem',responsivePriority:'secondary'}];
const visibleRows=computed(()=>{const q=query.value.trim().toLocaleLowerCase();return rows.value.filter(r=>!q||[r.content,r.kind,r.scope,r.agent_id].some(v=>v?.toLocaleLowerCase().includes(q)));});
const filterFields=[
 choiceFilter('kind','Kind',[{id:'core',label:'Core'},{id:'archival',label:'Archival'}]),
 choiceFilter('scope','Memory scope',[{id:'user',label:'User memories'},{id:'all',label:'User and agent memories'}]),
];
const filterDisabled=computed(()=>phase.value==='retired'||deletionBlocked.value||creationRequired.value);
const collection=computed<CollectionValue>(()=>({
 title:'Saved memories',headingLevel:2,
 ...(props.repository.create?{primaryAction:{id:'add-memory',label:'Add memory',disabled:phase.value==='retired'||isCreating.value||deletionBlocked.value||Boolean(capability.value?.contextBlocked)}}:{}),
 search:{label:'Search loaded memories',query:query.value,size:'md'},
 filterSet:{fields:filterFields,label:'Filter memories',disabled:filterDisabled.value,value:{join:'and',items:[
  ...choicesValue('kind',filter.value.kind?[filter.value.kind]:[]).items,
  ...choicesValue('scope',filter.value.scope==='all'?['all']:[]).items,
 ]}},
}));
const table=computed<DataTableValue<SavedMemory>>(()=>({label:'Saved memories', identitySize: 'compact',rows:visibleRows.value,rowKey:r=>r.id,columns,selectedKeys:selected.value?[selected.value]:[],rowActivation:'request',responsive:'priority',captionVisibility: 'visually-hidden',rowDividers:'header-only',result:phase.value==='loading'?{status:'loading',message:'Loading saved memories…'}:phase.value!=='ready'&&!rows.value.length?{status:'error',message:message.value}:{status:'ready'},emptyMessage:query.value.trim()?'No matching loaded memories.':'No saved memories.'}));
function url(changes:Record<string,string|null>){const search=new URLSearchParams(props.search);for(const[k,v]of Object.entries(changes)){if(v===null||!v)search.delete(k);else search.set(k,v);}return'/context/memory'+(search.size?'?'+search:'');}
function retire(error:MemoryCatalogSessionError){if(retired)return;retired=true;creationController.value?.retire();resolveCreationLeave(false);unknownCreation.value=false;notice.value='';query.value='';total.value=0;returnTarget=null;returnId=null;returnRequested.value=false;deletionRequest?.abort();deleteTarget.value=null;deletionPhase.value='idle';deletionMessage.value='';resolveLeave(false);listRequest?.abort();detailRequest?.abort();rows.value=[];nextOffset.value=null;companion.value=null;phase.value='retired';message.value=error.message;props.repository.retire();if(error.kind!=='scope-required'){props.capabilityRepository.retire();capability.value?.retire();}}
async function load(more=false,silent=false){
 if(!alive||retired||more&&nextOffset.value===null)return;listRequest?.abort();const operation=listRequest=new AbortController(),requestFilter={...filter.value},offset=more?nextOffset.value!:0,repository=props.repository;
 if(more)moreBusy.value=true;else if(!silent||!rows.value.length){phase.value='loading';rows.value=[];nextOffset.value=null;total.value=0;}message.value='';
 try{const page=await repository.list(requestFilter,offset,operation.signal);if(!alive||listRequest!==operation||operation.signal.aborted||repository!==props.repository)return;if(more&&(page.total!==total.value||page.memories.some(m=>rows.value.some(r=>r.id===m.id))))throw Error('Memory pagination changed.');rows.value=more?[...rows.value,...page.memories]:page.memories;total.value=page.total;nextOffset.value=page.nextOffset;phase.value='ready';}
 catch(error){if(!alive||listRequest!==operation||operation.signal.aborted)return;if(error instanceof MemoryCatalogSessionError)retire(error);else{phase.value='error';message.value=more?'Couldn’t load more memories. Earlier entries remain available. Reload the list to check current entries.':'Couldn’t load saved memories. Try again.';}}
 finally{if(listRequest===operation)moreBusy.value=false;}
}
async function detail(id:string,silent=false){if(!alive||retired)return;detailRequest?.abort();const operation=detailRequest=new AbortController(),repository=props.repository;const existing=companion.value?.id===id&&companion.value.state==='ready'?companion.value.record:null;if(silent&&existing)companion.value={id,record:existing,state:'ready',message:''};else companion.value={id,record:null,state:'loading',message:''};try{const memory=await repository.read(id,operation.signal);if(!alive||detailRequest!==operation||operation.signal.aborted||selected.value!==id||repository!==props.repository)return;companion.value={id,record:memory,state:memory?'ready':'missing',message:memory?'':'This memory is no longer available.'};}catch(error){if(!alive||detailRequest!==operation||operation.signal.aborted)return;if(error instanceof MemoryCatalogSessionError)retire(error);else companion.value={id,record:null,state:'error',message:'Couldn’t load this saved memory. Try again.'};}}
function open(row:SavedMemory,source:HTMLElement){if(deletionBlocked.value)return;if(creationView.value){void requestCreationLeave(()=>openCurrent(row,source));return;}openCurrent(row,source);}
function openCurrent(row:SavedMemory,source:HTMLElement){deletionMessage.value='';deletionPhase.value='idle';notice.value='';returnRequested.value=false;returnId=row.id;returnTarget=source;emit('navigate',url({memoryId:row.id,memoryCreate:null}),false);}
function openRow(event:Event){const request=event as CustomEvent<{id:string;row:HTMLTableRowElement}>,row=rows.value.find(r=>r.id===request.detail.id);if(row){request.preventDefault();open(row,request.detail.row);}}
function setFilters(kind:MemoryFilter['kind'],scope:MemoryFilter['scope']){
 if(filterDisabled.value||kind===filter.value.kind&&scope===filter.value.scope)return;
 emit('navigate',url({memoryKind:kind,memoryScope:scope==='all'?'all':null,memoryId:null}),true);
}
function changeFilters(event:CustomEvent<FilterSetChangeDetail>){
 const {value,validation}=event.detail;
 if(!validation.valid)return;
 const kind=filterChoices(value,'kind')[0],scope=filterChoices(value,'scope')[0];
 setFilters(kind==='core'||kind==='archival'?kind:null,scope==='all'?'all':'user');
}
function clearFilters(){query.value='';setFilters(null,'user');}
function closePanel(){if(deletionBlocked.value)return;if(creationView.value){const refresh=['uncertain','saving','checking'].includes(creationController.value?.state.phase??'');void requestCreationLeave(()=>{closeCurrentPanel(true);if(refresh)void load();},false,true);return;}closeCurrentPanel();}
function closeCurrentPanel(forceReturn=false){const active=document.activeElement;returnRequested.value=forceReturn||active===document.body||active instanceof HTMLElement&&Boolean(active.closest('acorn-panel'));detailRequest?.abort();companion.value=null;emit('navigate',url({memoryId:null,memoryCreate:null}),false);}
function restoreFocus(fallback:HTMLElement|null){if(!returnRequested.value)return;returnRequested.value=false;const active=memoryActiveElement();if(active!==document.body&&active!==fallback&&!memoryFocusFallback(active))return;const current=returnId?root.value?.querySelector<HTMLElement>(`[data-memory-id="${CSS.escape(returnId)}"]`):null;const usable=(target:HTMLElement|null|undefined)=>target?.isConnected&&target.getClientRects().length&&!target.closest('[inert],[hidden]');const target=usable(current)?current:usable(returnTarget)?returnTarget:root.value?.querySelector<HTMLInputElement>('input[aria-label="Search loaded memories"]');target?.focus({preventScroll:true});}
function focus(){if(!capability.value?.contextBlocked&&!deletionBlocked.value&&!creationBusy.value&&!retired){void load(false,true);if(selected.value&&!isCreating.value)void detail(selected.value,true);}}
const deleteReturnFocus = shallowRef<HTMLButtonElement | null>(null);
function requestDeletion(source: HTMLButtonElement){if(!deletion.value.canDelete||!companion.value?.record)return;deleteReturnFocus.value=source;deleteTarget.value=structuredClone(companion.value.record);deletionMessage.value='';deletionPhase.value='confirming';}
async function resolveDeletion(confirmed:boolean){if(deletionPhase.value!=='confirming')return;if(!confirmed){deleteTarget.value=null;deletionPhase.value='idle';return;}await runDeletion(false);}
async function finishDeletion(result:MemoryDeleteResult){
 if(result.state!=='absent'){companion.value={id:result.memory.id,record:result.memory,state:'ready',message:''};deletionPhase.value='idle';deletionMessage.value=result.state==='changed'?'This memory changed before deletion. Review its current content and confirm again if you still want to delete it.':'This memory is still present. Review its current content before deciding again.';deleteTarget.value=null;return;}
 const id=deleteTarget.value?.id??selected.value;companion.value=id?{id,record:null,state:'missing',message:'This memory is currently absent.'}:null;
 await load();if(!alive||retired)return;if(phase.value!=='ready'||rows.value.some(r=>r.id===id)){deletionPhase.value='uncertain';deletionMessage.value='Memory absence was observed, but the refreshed list could not be verified. Check the current memory again.';return;}
 deletionPhase.value='idle';deletionMessage.value='';deleteTarget.value=null;notice.value='Memory is no longer present.';closePanel();
}
async function runDeletion(check:boolean){
 const before=deleteTarget.value??companion.value?.record,id=before?.id??selected.value;if(!alive||retired||!id||check&&!['uncertain','rejected'].includes(deletionPhase.value)||!check&&deletionPhase.value!=='confirming')return;
 const wasUncertain=deletionPhase.value==='uncertain',operation=deletionRequest=new AbortController(),repository=props.repository;deletionPhase.value=check?'checking':'deleting';deletionMessage.value='';detailRequest?.abort();listRequest?.abort();
 try{const result=check?await repository.read(id,operation.signal).then(memory=>memory?{state:'present' as const,memory}:{state:'absent' as const}):before&&repository.remove?await repository.remove(before,operation.signal):null;
  if(!alive||retired||operation.signal.aborted||deletionRequest!==operation||repository!==props.repository||selected.value!==id)return;if(!result)throw new MemoryDeleteError('rejected');await finishDeletion(result);
 }catch(error){if(!alive||retired||operation.signal.aborted||deletionRequest!==operation)return;if(error instanceof MemoryCatalogSessionError)retire(error);else{deletionPhase.value=check&&wasUncertain||error instanceof MemoryDeleteError&&error.kind==='uncertain'?'uncertain':'rejected';deletionMessage.value=check?(wasUncertain?'Couldn’t check the current memory. The deletion outcome remains unconfirmed.':'Couldn’t reload the current memory. Reload it before deciding again.'):error instanceof MemoryDeleteError?error.message:'The deletion could not start. Reload the current memory before deciding again.';}}
}
function resolveLeave(accepted:boolean){leaveOpen.value=false;leaveDecision?.(accepted);leaveDecision=undefined;}
async function requestWorkspaceLeave(action:()=>void|Promise<void>,signOut=false){if(creationView.value)return requestCreationLeave(()=>capability.value?capability.value.requestWorkspaceLeave(action,signOut).then(()=>{}):action(),signOut);if(deletionBlocked.value){if(!signOut)return false;leaveOpen.value=true;if(!await new Promise<boolean>(resolve=>leaveDecision=resolve))return false;retire(new MemoryCatalogSessionError());}if(capability.value)return capability.value.requestWorkspaceLeave(action,signOut);await action();return true;}
function beforeUnload(event:BeforeUnloadEvent){if(deletionBlocked.value||creationRequired.value){event.preventDefault();event.returnValue='';}}
function resolveCreationLeave(accepted:boolean){creationLeaveFinalFocus.value=accepted&&creationLeaveReturns?returnTarget:null;creationLeaveOpen.value=false;creationLeaveReturns=false;creationDecision?.(accepted);creationDecision=undefined;}
async function askCreation(reason:'dirty'|'uncertain'|'sent'|'new',signOut=false,returnToCatalog=false){if(creationLeaveOpen.value)return false;creationLeaveReason.value=reason;creationSignOut.value=signOut;creationLeaveReturns=returnToCatalog;creationLeaveFinalFocus.value=null;creationLeaveOpen.value=true;return new Promise<boolean>(resolve=>creationDecision=resolve);}
async function requestCreationLeave(action:()=>void|Promise<void>,signOut=false,returnToCatalog=false){
 const controller=creationController.value;if(!controller){await action();return true;}const sent=['saving','uncertain','checking'].includes(controller.state.phase);
 if(controller.blocked&&controller.state.phase!=='uncertain'&&!signOut)return false;
 if((controller.blocked||controller.dirty)&&!await askCreation(sent?(signOut?'sent':'uncertain'):'dirty',signOut,returnToCatalog))return false;
 if(controller!==creationController.value||retired)return false;if(sent){unknownCreation.value=true;notice.value='A memory creation is still unconfirmed. Review current entries before creating another memory.';}controller.retire();await action();return true;
}
function memoryFocusFallback(active:Element|null){const host=document.activeElement;return host?.localName==='acorn-split-layout'&&(active===host||active?.getAttribute('role')==='group');}
function memoryActiveElement(){let active=document.activeElement;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;return active;}
async function addMemory(event:CustomEvent<CollectionActionRequestDetail>){
 if(event.detail.id!=='add-memory'||retired||isCreating.value||deletionBlocked.value||capability.value?.contextBlocked||!props.repository.create)return;const repository=props.repository;
 if(unknownCreation.value&&!await askCreation('new'))return;if(retired||repository!==props.repository||deletionBlocked.value||capability.value?.contextBlocked)return;
 const active=memoryActiveElement();returnTarget=active instanceof HTMLElement?active:null;returnId=null;returnRequested.value=false;emit('navigate',url({memoryCreate:'1',memoryId:null}),false);
}
watch(isCreating,open=>{creationController.value?.retire();creationController.value=null;if(open&&!retired){
 // A new creation is a different record intent; an earlier known rejection is no longer its recovery state.
 if(!deletionBlocked.value){deletionRequest?.abort();deletionRequest=null;deleteTarget.value=null;deletionPhase.value='idle';deletionMessage.value='';}
 detailRequest?.abort();companion.value=null;creationController.value=createMemoryCreation(props.repository,()=>creationRevision.value++,retire);}},{immediate:true});
watch(()=>creationView.value?.phase,async phase=>{const controller=creationController.value,result=controller?.state.result;if(phase!=='saved'||!controller||!result?.current)return;const repository=props.repository,refresh=filter.value.scope==='user'&&filter.value.kind===result.current.kind;query.value='';notice.value=controller.state.message;emit('navigate',url({memoryCreate:null,memoryId:result.receipt.id,memoryScope:'user',memoryKind:result.current.kind}),true);if(refresh){await nextTick();if(alive&&!retired&&repository===props.repository&&selected.value===result.receipt.id)void load();}});
const creationLeaveTitle=computed(()=>creationSignOut.value?'Sign out':creationLeaveReason.value==='new'?'Create another memory':creationLeaveReason.value==='dirty'?'Unsaved memory':'Leave creation unconfirmed');
const creationLeaveMessage=computed(()=>creationLeaveReason.value==='new'?'A previous creation is still unconfirmed and may finish. Starting another memory could create a duplicate.':creationLeaveReason.value==='dirty'?'Discard this unsaved memory draft before leaving?':'A creation already sent may still finish. Review saved memories before deciding to create another.');
const creationLeaveCancel=computed(()=>creationSignOut.value?'Stay signed in':creationLeaveReason.value==='new'?'Keep reviewing':creationLeaveReason.value==='dirty'?'Keep editing':'Keep checking');
const creationLeaveConfirm=computed(()=>creationSignOut.value?'Sign out':creationLeaveReason.value==='new'?'Start a new draft':creationLeaveReason.value==='dirty'?'Discard draft':'Review saved memories');
watch([()=>filter.value.scope,()=>filter.value.kind],()=>void load(),{immediate:true});
watch([selected,isCreating],([id,creating])=>{if(id&&!creating)void detail(id);else{detailRequest?.abort();companion.value=null;}},{immediate:true});
watch(()=>capability.value?.retirementMessage,value=>{if(value&&!retired){const error=new MemoryCatalogSessionError();error.message=value;retire(error);}});
onMounted(()=>{window.addEventListener('focus',focus);window.addEventListener('beforeunload',beforeUnload);});onBeforeUnmount(()=>{alive=false;creationController.value?.retire();resolveCreationLeave(false);deletionRequest?.abort();resolveLeave(false);window.removeEventListener('beforeunload',beforeUnload);listRequest?.abort();detailRequest?.abort();window.removeEventListener('focus',focus);});
defineExpose({companion,creationView,creationExternalBusy:computed(()=>deletionBlocked.value||Boolean(capability.value?.contextBlocked)),editCreation(field:'kind'|'content',value:string){creationController.value?.edit(field,value);},saveCreation(){if(!capability.value?.contextBlocked&&!deletionBlocked.value)return creationController.value?.save();},confirmCreation(accepted:boolean){return creationController.value?.confirm(accepted);},checkCreation(){return creationController.value?.check();},panelOpen,closePanel,returnRequested,restoreFocus,deletion,requestDeletion,checkDeletion(){return runDeletion(true);},retryDetail(){if(selected.value&&!deletionBlocked.value){deletionPhase.value='idle';deletionMessage.value='';void detail(selected.value);}},contextBlocked:computed(()=>creationRequired.value||deletionBlocked.value||Boolean(capability.value?.contextBlocked)),requiresLeaveGuard:computed(()=>creationRequired.value||deletionBlocked.value||Boolean(capability.value?.requiresLeaveGuard)),requestWorkspaceLeave});
holdStartupWhile(() => phase.value === "loading" || companion.value?.state === "loading");
</script>
<template><div ref="root" class="memory-preview">
<AcornStack :class="{'memory-preview-side':settingsPlacement==='side'}">
 <MemoryCapabilityPage v-if="settingsPlacement==='above'" ref="capability" :repository="capabilityRepository" :external-busy="deletionBlocked||creationRequired" />
 <div v-if="settingsPlacement==='drawer'" class="memory-preview-settings">
  <AcornButton variant="secondary" size="icon"><button ref="settingsLauncher" type="button" aria-haspopup="dialog" aria-label="Memory settings" @click="settingsOpen=true"><AppIcon name="action.configure" data-acorn-button-icon="start" /></button></AcornButton>
 </div>
 <section aria-label="Saved memories catalog"><AcornStack><AcornText v-if="notice" role="status"><p>{{notice}}</p></AcornText><AcornCollection :value="collection" @collection-action-request="addMemory" @collection-query-request="query=$event.detail.query" @collection-filter-change-request="changeFilters" @collection-clear-request="clearFilters">
  <MemoryTable :value="table" @data-table-row-activate-request="openRow"><template #cell="{row,columnId,value}"><TableRecordIdentity v-if="columnId==='content'" :name="row.content||'Empty content'" icon="page.memory" :action-label="`Open memory: ${row.content||'Empty content'}`" :data-memory-id="row.id" :aria-current="selected===row.id?'true':undefined" @activate="open(row,$event.currentTarget as HTMLElement)"/><time v-else-if="columnId==='updated'" :datetime="row.updated_at">{{value}}</time><AcornText v-else size="sm"><span>{{value}}</span></AcornText></template><template #state="{kind,message:stateMessage}"><CollectionLoadingState v-if="kind==='loading'" :message="stateMessage" /><AcornEmptyState v-else-if="kind!=='error'" :value="{ heading: stateMessage, headingLevel: 3 }" /><AcornText v-else role="alert"><p>{{stateMessage}}</p></AcornText></template></MemoryTable>
 </AcornCollection>
  <AcornText v-if="message&&rows.length" role="alert"><p>{{message}}</p></AcornText><AcornButton v-if="phase==='error'" variant="secondary"><button type="button" @click="load()">{{rows.length?'Reload memory list':'Retry loading memories'}}</button></AcornButton>
  <AcornText v-if="phase==='ready'" size="sm" tone="secondary"><p>{{rows.length}} of {{total}} memories loaded</p></AcornText><AcornButton v-if="nextOffset!==null&&!message" variant="secondary"><button type="button" :disabled="moreBusy||deletionBlocked||creationRequired" @click="load(true)">{{moreBusy?'Loading more memories…':'Load more memories'}}</button></AcornButton>
 </AcornStack></section>
 <aside v-if="settingsPlacement==='side'" aria-labelledby="memory-preview-side-heading"><AcornHeading size="md"><h2 id="memory-preview-side-heading">Memory settings</h2></AcornHeading><MemoryCapabilityPage ref="capability" :repository="capabilityRepository" :external-busy="deletionBlocked||creationRequired" /></aside>
</AcornStack></div>
<Teleport v-if="settingsPlacement==='drawer'" to="body"><AcornDrawer :open="settingsOpen" controlled size="sm" body-scroll="content" :initial-focus-element="settingsHeading" :final-focus-element="settingsLauncher" @drawer-open-change="changeSettingsDrawer"><section data-acorn-drawer-content><header><AcornSurfaceHeader><AcornHeading slot="heading" size="sm"><h2 ref="settingsHeading" tabindex="-1" data-acorn-drawer-title>Memory settings</h2></AcornHeading><AcornButton slot="dismiss" variant="ghost" size="sm"><button type="button" data-acorn-drawer-close aria-label="Close memory settings" :disabled="capability?.contextBlocked"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton></AcornSurfaceHeader></header><div data-acorn-drawer-body><DrawerRegion><MemoryCapabilityPage ref="capability" :repository="capabilityRepository" :external-busy="deletionBlocked||creationRequired" /></DrawerRegion></div></section></AcornDrawer></Teleport>
<Teleport to="body"><AcornConfirmationDialog :open="deletionPhase==='confirming'" :final-focus-element="deleteReturnFocus" @confirmation-action="resolveDeletion($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete saved memory</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText><p data-acorn-confirmation-dialog-message>Delete this saved memory permanently? Another tab may change its content before deletion.</p></AcornText><AcornText v-if="deleteTarget"><p>{{deleteTarget.kind==='core'?'Core':'Archival'}} · {{deleteTarget.scope==='user'?'User memory':'Agent memory'}}</p></AcornText><AcornText v-if="deleteTarget"><p class="memory-delete-content">{{deleteTarget.content}}</p></AcornText></AcornStack></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep memory</button></AcornButton><AcornButton variant="destructive"><button type="button" data-acorn-confirmation-dialog-confirm>Delete memory</button></AcornButton></footer></section></AcornConfirmationDialog>
<AcornConfirmationDialog :open="leaveOpen" @confirmation-action="resolveLeave($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Sign out</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>A deletion already sent may still finish. Check your saved memories when you return.</p></AcornText></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Stay signed in</button></AcornButton><AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>Sign out</button></AcornButton></footer></section></AcornConfirmationDialog><AcornConfirmationDialog :final-focus-element="creationLeaveFinalFocus" :open="creationLeaveOpen" @confirmation-action="resolveCreationLeave($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{creationLeaveTitle}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{creationLeaveMessage}}</p></AcornText></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>{{creationLeaveCancel}}</button></AcornButton><AcornButton :variant="creationLeaveReason==='dirty'&&!creationSignOut?'destructive':'primary'"><button type="button" data-acorn-confirmation-dialog-confirm>{{creationLeaveConfirm}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport></template>
<style scoped>
.memory-delete-content{white-space:pre-wrap;overflow-wrap:anywhere}
.memory-preview{container-type:inline-size}
.memory-preview-settings{display:flex;justify-content:flex-end}
@container (min-width:48rem){.memory-preview-side{display:grid;grid-template-columns:minmax(0,1fr) minmax(13rem,16rem);align-items:start;gap:var(--acorn-space-xl)}}
</style>
