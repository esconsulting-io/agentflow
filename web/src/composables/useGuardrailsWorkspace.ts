import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,toRaw,watch} from 'vue';
import {guardrailsContextKey} from '../lib/guardrails';
import type {GuardrailRecord,GuardrailsHost,GuardrailsRepository,GuardrailModel,GuardrailOperationState} from '../lib/guardrails';
import {guardrailDraft,guardrailDraftDirty} from '../lib/guardrail-drafts';
import {guardrailValidation,guardrailSchemaUnsupported} from '../lib/guardrail-validation';
import {guardrailUpdate,GuardrailWriteError} from '../lib/guardrail-tenant-mutations';
import {guardrailScopeOverlay} from '../lib/guardrail-scope';
import type {GuardrailScopeStatus} from '../lib/guardrail-scope';
import type {GuardrailDraft} from '../lib/guardrail-drafts';
import type { GuardrailCreateRequest } from '@es-agentflow/sdk';
import type {WorkspaceContext} from '../lib/workspace-scope';
interface Entry extends GuardrailOperationState {draft:GuardrailDraft;editing:boolean;version:number;revision:number;submission?:{version:number;kind:'config'|'enabled'|'scope';baseline:string}}
export function useGuardrailsWorkspace(repository:()=>GuardrailsRepository,context:()=>WorkspaceContext){
 const host=shallowRef<GuardrailsHost|null>(null),records=shallowRef<GuardrailRecord[]>([]),state=ref<'loading'|'ready'|'error'>('loading'),hostError=ref(false),selectedId=ref<string|null>(null),models=shallowRef<GuardrailModel[]>([]),createModels=shallowRef<GuardrailModel[]>([]),createModelsLoading=ref(false),creating=ref(false),createBusy=ref(false),createError=ref('');
 const scopeStatuses=shallowRef<Record<string,GuardrailScopeStatus>>({}),scopeError=ref('');
 const entries=reactive<Record<string,Entry>>({});const key=computed(()=>guardrailsContextKey(context()));let request:AbortController|null=null,modelsRequest:AbortController|null=null,source:HTMLElement|null=null,generation=0,authorityVersion=0,readSequence=0,acceptedRead=0,createModelsSequence=0;
 const leaveOpen=ref(false),leaveReturn=shallowRef<HTMLElement|null>(null),leaveError=ref('');let leaveResolve:((accepted:boolean)=>void)|null=null;
 let leaveRecordId:string|null=null;
 const selected=computed(()=>records.value.find(r=>r.id===selectedId.value)??null),entry=computed(()=>selectedId.value?entries[selectedId.value]??null:null),readOnly=computed(()=>Boolean(context().path)),locked=computed(()=>entry.value?.status==='saving'||entry.value?.status==='unconfirmed'),canEdit=computed(()=>!readOnly.value&&host.value?.canManageTenant===true&&host.value.update===true&&state.value==='ready'&&!locked.value&&!unsupported.value),dirty=computed(()=>Boolean(selected.value&&entry.value&&guardrailDraftDirty(entry.value.draft,selected.value)));
 const viewKey=computed(()=>JSON.stringify([key.value,host.value?.identity??null]));
 const unsupported=computed(()=>Boolean(selected.value&&guardrailSchemaUnsupported(selected.value)));
 const contextBlocked=computed(()=>Object.values(entries).some(item=>item.status==='saving'||item.status==='unconfirmed'));
 const requiresLeaveGuard=computed(()=>contextBlocked.value||records.value.some(record=>Boolean(entries[record.id]&&guardrailDraftDirty(entries[record.id].draft,record))));
 const validation=computed(()=>selected.value&&entry.value?guardrailValidation(selected.value,entry.value.draft):{}),canSave=computed(()=>canEdit.value&&dirty.value&&!Object.keys(validation.value).length);
 const defaults=computed(()=>{const r=selected.value;return r?{cadence:r.cadence,config:structuredClone(r.default_config),model:r.default_model??'',policy:r.default_policy??'',replacement_message:r.default_replacement_message}:null;});
 const canReset=computed(()=>Boolean(canEdit.value&&defaults.value&&entry.value&&JSON.stringify(defaults.value)!==JSON.stringify(toRaw(entry.value.draft))));
 function ensure(record:GuardrailRecord){if(!entries[record.id])entries[record.id]={draft:guardrailDraft(record),editing:false,version:0,revision:0,status:'idle',error:''};return entries[record.id];}
 function recoverFooterFocus(){const active=document.activeElement;if(active===document.body||active?.closest('[data-guardrail-footer]'))document.querySelector<HTMLElement>('[data-guardrail-heading]')?.focus({preventScroll:true});}
 function adoptAccess(access:GuardrailsHost){const signature=(value:GuardrailsHost|null)=>value?JSON.stringify([value.identity,value.state,value.canManageTenant,value.list,value.update,value.scopeWrite]):'';if(signature(host.value)!==signature(access))authorityVersion++;host.value=access;}
 function clearSessionState(){generation++;authorityVersion++;createModelsSequence++;records.value=[];models.value=[];createModels.value=[];createModelsLoading.value=false;creating.value=false;createBusy.value=false;createError.value='';selectedId.value=null;scopeStatuses.value={};scopeError.value='';leaveError.value='';source=null;for(const id of Object.keys(entries))delete entries[id];if(leaveResolve)void decideLeave(false);}
 async function requestLeave(scope:'workspace'|'detail'='workspace'):Promise<boolean>{
  if(leaveResolve)return false;
  const detail=scope==='detail';
  leaveError.value='';
  if(detail?locked.value:contextBlocked.value){leaveError.value='Check pending guardrail changes before leaving.';return false;}
  if(!(detail?dirty.value:requiresLeaveGuard.value))return true;
  leaveRecordId=detail?selectedId.value:null;
  leaveReturn.value=document.activeElement instanceof HTMLElement?document.activeElement:null;
  leaveOpen.value=true;
  return new Promise<boolean>(resolve=>leaveResolve=resolve);
 }
 async function decideLeave(accepted:boolean){if(accepted){for(const record of records.value){if(leaveRecordId!==null&&record.id!==leaveRecordId)continue;const item=entries[record.id];if(item){item.draft=guardrailDraft(record);item.version++;item.revision++;item.error='';}}}const resolve=leaveResolve;leaveResolve=null;leaveRecordId=null;leaveOpen.value=false;await nextTick();resolve?.(accepted);}
 let nonSilentInFlight=false;
 async function loadWorkspace(silent=false,force=false){if(silent&&nonSilentInFlight)return;request?.abort();const current=request=new AbortController(),original=repository(),target=context();if(!silent)nonSilentInFlight=true;if(!silent||!records.value.length)state.value='loading';hostError.value=false;if(!silent)scopeError.value='';
 try{
  if(original.hostAndSnapshot){
   const version=++readSequence;
   const bundled=await original.hostAndSnapshot(target,current.signal,{force});
   if(current!==request||current.signal.aborted)return;
   const access=bundled.host;
   const identityChanged=Boolean(host.value&&host.value.identity!==access.identity);
   if(identityChanged)clearSessionState();
   adoptAccess(access);
   if(bundled.models!==undefined)models.value=bundled.models;
   if(access.state!=='ready'||!target.path&&(access.canManageTenant===null||!access.list)){state.value='ready';return;}
   if(target.path&&!access.list)throw new Error('Guardrail list unavailable.');
   if(bundled.listError||bundled.records===undefined||(target.path&&bundled.effective===undefined))throw bundled.listError??new Error('Guardrail list unavailable.');
   if(!acceptRead(version)){state.value='ready';return;}
   scopeError.value='';
   if(target.path)applyScope(bundled.records,bundled.effective!,target);
   else{const previous=records.value;const rows=bundled.records;for(const record of rows){const item=entries[record.id],baseline=previous.find(r=>r.id===record.id);if(item&&baseline&&!['saving','unconfirmed'].includes(item.status)&&!guardrailDraftDirty(item.draft,baseline)){item.draft=guardrailDraft(record);item.revision++;}}records.value=rows;}
   state.value='ready';if(selectedId.value&&!selected.value)void close();
   return;
  }
  const access=await original.host(target,current.signal);if(current!==request||current.signal.aborted)return;const identityChanged=Boolean(host.value&&host.value.identity!==access.identity);if(identityChanged){clearSessionState();void loadModels();}adoptAccess(access);if(access.state!=='ready'||!target.path&&(access.canManageTenant===null||!access.list)){state.value='ready';return;}if(target.path&&!access.list)throw new Error('Guardrail list unavailable.');const result=target.path?await scopeRead(original,target,current.signal):await tenantRead(original,target,current.signal);if(current!==request||current.signal.aborted)return;if(!acceptRead(result.version)){state.value='ready';return;}scopeError.value='';if(result.kind==='scope'){applyScope(result.rows,result.effective,target);}else{const previous=records.value;const rows=result.rows;for(const record of rows){const item=entries[record.id],baseline=previous.find(r=>r.id===record.id);if(item&&baseline&&!['saving','unconfirmed'].includes(item.status)&&!guardrailDraftDirty(item.draft,baseline)){item.draft=guardrailDraft(record);item.revision++;}}records.value=rows;}state.value='ready';if(selectedId.value&&!selected.value)void close();
 }
 catch{if(current!==request||current.signal.aborted)return;hostError.value=host.value===null;if(target.path&&records.value.length){scopeError.value='Couldn’t load scoped guardrails.';state.value='ready';}else state.value='error';}
 finally{if(current===request&&!silent)nonSilentInFlight=false;}
 }
 function load(){return loadWorkspace(false,true);}
 function acceptRead(version:number){if(version<acceptedRead)return false;acceptedRead=version;return true;}
 async function tenantRead(original:GuardrailsRepository,target:WorkspaceContext,signal:AbortSignal){const version=++readSequence;return {kind:'tenant' as const,rows:await original.list(target,signal),version};}
 async function scopeRead(original:GuardrailsRepository,target:WorkspaceContext,signal:AbortSignal){const version=++readSequence;const [rows,effective]=await Promise.all([original.list(target,signal),original.effective(target,signal)]);return {kind:'scope' as const,rows,effective,version};}
 function applyScope(rows:GuardrailRecord[],effective:Awaited<ReturnType<GuardrailsRepository['effective']>>,target:WorkspaceContext){const merged=guardrailScopeOverlay(rows,effective,target);records.value=merged.records;scopeStatuses.value=merged.statuses;for(const r of merged.records){const item=entries[r.id];if(item&&item.status!=='saving'&&item.status!=='unconfirmed'){item.draft=guardrailDraft(r);item.revision++;}}}
 async function loadModels(){modelsRequest?.abort();const current=modelsRequest=new AbortController();models.value=[];try{const values=await repository().models(context(),current.signal);if(current===modelsRequest&&!current.signal.aborted)models.value=values;}catch{}}
 const canCreate=computed(()=>!readOnly.value&&host.value?.canManageTenant===true&&host.value.update&&state.value==='ready'&&!createBusy.value);
 async function loadCreateModels(){const original=repository(),target=context(),sequence=++createModelsSequence;if(!original.createModels)return;createModelsLoading.value=true;try{const values=await original.createModels(target,new AbortController().signal);if(sequence!==createModelsSequence||original!==repository()||guardrailsContextKey(target)!==key.value)return;createModels.value=values;createError.value=values.length?'':'Enable a model that supports guardrail evaluation in Model Access.';}catch{if(sequence===createModelsSequence){createModels.value=[];createError.value='Couldn’t load models for guardrail creation.';}}finally{if(sequence===createModelsSequence)createModelsLoading.value=false;}}
 async function openCreate(from:HTMLElement){if(!canCreate.value)return;source=from;creating.value=true;createError.value='';createModels.value=[];void loadCreateModels();await nextTick();document.querySelector<HTMLElement>('[data-guardrail-create-heading]')?.focus({preventScroll:true});}
 function createReturnFocus(){return source;}
 async function closeCreate(){if(createBusy.value)return;createModelsSequence++;createModelsLoading.value=false;creating.value=false;createError.value='';await nextTick();if(source?.isConnected&&source.getClientRects().length)source.focus({preventScroll:true});else document.querySelector<HTMLInputElement>('input[aria-label="Search guardrails"]')?.focus({preventScroll:true});}
 async function create(request:GuardrailCreateRequest){if(!canCreate.value)return;const original=repository(),createOperation=original.create;if(!createOperation)return;const target=context(),started=generation,owner=host.value!.identity;createBusy.value=true;createError.value='';try{if(original.mode!=='live'){const access=await original.host(target,new AbortController().signal);if(started!==generation)return;if(access.identity!==owner||access.canManageTenant!==true||!access.update)throw new GuardrailWriteError('rejected');adoptAccess(access);}const record=await createOperation(target,request,new AbortController().signal);if(started!==generation)return;records.value=[...records.value.filter(row=>row.id!==record.id),record];ensure(record);creating.value=false;selectedId.value=record.id;await nextTick();document.querySelector<HTMLElement>('[data-guardrail-heading]')?.focus({preventScroll:true});}catch{if(started===generation)createError.value='Couldn’t create guardrail. Review the form and try again.';}finally{if(started===generation)createBusy.value=false;}}
 async function open(record:GuardrailRecord,from:HTMLElement){creating.value=false;source=from;ensure(record);selectedId.value=record.id;await nextTick();document.querySelector<HTMLElement>('[data-guardrail-heading]')?.focus({preventScroll:true});}
 async function close(restoreFromDrawer=false){const active=document.activeElement,inside=Boolean(active?.closest('acorn-panel[label="Guardrail details"]'));selectedId.value=null;await nextTick();if(restoreFromDrawer||inside){if(source?.isConnected&&source.getClientRects().length)source.focus({preventScroll:true});else document.querySelector<HTMLElement>('input[aria-label="Search guardrails"]')?.focus({preventScroll:true});}}
 async function requestDetailClose(){
  const id=selectedId.value,owner=viewKey.value;
  if(id&&await requestLeave('detail')&&id===selectedId.value&&owner===viewKey.value&&!locked.value)await close(true);
 }
 function startEditing(){if(canEdit.value&&entry.value)entry.value.editing=true;}
 function change(draft:GuardrailDraft){if(!canEdit.value||!entry.value)return;entry.value.draft=structuredClone({...draft,config:toRaw(draft.config)});entry.value.version++;entry.value.status='idle';entry.value.error='';}
 function finishEditing(){if(entry.value)entry.value.editing=false;}
 function clear(){if(!canEdit.value||!entry.value||!selected.value)return;recoverFooterFocus();entry.value.draft=guardrailDraft(selected.value);entry.value.version++;entry.value.revision++;entry.value.error='';entry.value.status='idle';finishEditing();}
 function reset(){if(!canReset.value||!entry.value||!defaults.value)return;change(defaults.value);entry.value.revision++;}
 function settleOperation(operation: Entry) {
  operation.status = 'idle';
  operation.error = '';
  delete operation.submission;
  delete operation.availabilityIntent;
 }
 function applyReadback(id:string,rows:GuardrailRecord[],operation:Entry,checking=false){const record=rows.find(r=>r.id===id),unchanged=Boolean(checking&&record&&operation.submission?.baseline===JSON.stringify(guardrailUpdate(record,guardrailDraft(record))));records.value=rows;if(record&&!unchanged&&operation.submission?.kind==='config'&&operation.submission.version===operation.version){recoverFooterFocus();operation.draft=guardrailDraft(record);operation.revision++;operation.editing=false;}settleOperation(operation);if(selectedId.value&&!selected.value)void close();}
 async function tenantWrite(record:GuardrailRecord,kind:'config'|'enabled',enabled?:boolean){const operation=ensure(record);if(readOnly.value||host.value?.canManageTenant!==true||!host.value.update||state.value!=='ready'||['saving','unconfirmed'].includes(operation.status))return;
 if(kind==='config'&&guardrailSchemaUnsupported(record))return;
 const snapshot=kind==='enabled'?guardrailDraft(record):structuredClone({...operation.draft,config:toRaw(operation.draft.config)});if(Object.keys(guardrailValidation(record,snapshot)).length){operation.status='error';operation.error='The saved guardrail configuration is invalid. Review it before changing enablement.';return;}
 const original=repository(),target=context(),started=generation,owner=host.value.identity,authority=authorityVersion;operation.status='saving';operation.error='';operation.submission={version:operation.version,kind,baseline:JSON.stringify(guardrailUpdate(record,guardrailDraft(record)))};
 if (enabled !== undefined) operation.availabilityIntent = enabled;
 let dispatched=false,accepted=false;
 try{if(original.mode!=='live'){const access=await original.host(target,new AbortController().signal);if(started!==generation)return;if(access.identity!==owner){clearSessionState();adoptAccess(access);void load();return;}if(authority!==authorityVersion)throw new GuardrailWriteError('rejected');adoptAccess(access);if(access.canManageTenant!==true||!access.update)throw new GuardrailWriteError('rejected');}dispatched=true;await original.update(target,record.id,{...guardrailUpdate(record,snapshot,enabled??record.enabled),...(kind==='enabled'?{config:structuredClone(record.config)}:{})},new AbortController().signal);accepted=true;const result=await tenantRead(original,target,new AbortController().signal);if(started!==generation)return;applyReadback(record.id,acceptRead(result.version)?result.rows:records.value,operation);}
 catch(error){if(started!==generation)return;const uncertain=accepted||dispatched&&(!(error instanceof GuardrailWriteError)||error.kind==='uncertain');operation.status=uncertain?'unconfirmed':'error';
 if (!uncertain) delete operation.availabilityIntent;
 operation.error=uncertain?'The saved state is unconfirmed. Check saved state before trying again.':'Couldn’t save guardrail.';}
 }
 function save(){if(canSave.value&&selected.value)void tenantWrite(selected.value,'config');}
 function toggle(record:GuardrailRecord,enabled:boolean){if(readOnly.value)void scopeWrite(record,enabled);else void tenantWrite(record,'enabled',enabled);}
 function resetScope(record:GuardrailRecord){if(scopeStatuses.value[record.id]?.local)void scopeWrite(record,null);}
 async function scopeWrite(record:GuardrailRecord,enabled:boolean|null){const operation=ensure(record);if(!context().path||host.value?.canManageTenant!==true||!host.value.scopeWrite||state.value!=='ready'||scopeError.value||['saving','unconfirmed'].includes(operation.status))return;
 const original=repository(),target=context(),started=generation,owner=host.value.identity,authority=authorityVersion;operation.status='saving';operation.error='';operation.submission={version:operation.version,kind:'scope',baseline:''};
 if (enabled !== null) operation.availabilityIntent = enabled;
 let dispatched=false,accepted=false;
 try{if(original.mode!=='live'){const access=await original.host(target,new AbortController().signal);if(started!==generation)return;if(access.identity!==owner){clearSessionState();adoptAccess(access);void load();return;}if(authority!==authorityVersion)throw new GuardrailWriteError('rejected');adoptAccess(access);if(access.canManageTenant!==true||!access.scopeWrite)throw new GuardrailWriteError('rejected');}dispatched=true;await original.binding(target,record.id,enabled,new AbortController().signal);accepted=true;const result=await scopeRead(original,target,new AbortController().signal);if(started!==generation)return;settleOperation(operation);if(acceptRead(result.version))applyScope(result.rows,result.effective,target);}
 catch(error){if(started!==generation)return;const uncertain=accepted||dispatched&&(!(error instanceof GuardrailWriteError)||error.kind==='uncertain');operation.status=uncertain?'unconfirmed':'error';
 if (!uncertain) delete operation.availabilityIntent;
 if(uncertain)operation.error='The saved state is unconfirmed. Check saved state before trying again.';else scopeError.value=enabled===null?'Couldn’t reset scoped guardrail availability.':'Couldn’t update scoped guardrail availability.';}
 }
 async function check(id:string){const operation=entries[id];if(!operation||operation.status!=='unconfirmed'||!host.value)return;const started=generation,owner=host.value.identity,original=repository(),target=context(),authority=authorityVersion;operation.status='saving';try{const access=await original.host(target,new AbortController().signal);if(started!==generation)return;if(access.identity!==owner){clearSessionState();adoptAccess(access);void load();return;}if(authority===authorityVersion)adoptAccess(access);if(access.state!=='ready'||!access.list)throw new Error('Readback unavailable.');if(operation.submission?.kind==='scope'){const result=await scopeRead(original,target,new AbortController().signal);if(started===generation){settleOperation(operation);scopeError.value='';if(acceptRead(result.version))applyScope(result.rows,result.effective,target);state.value='ready';}}else{const result=await tenantRead(original,target,new AbortController().signal);if(started===generation){applyReadback(id,acceptRead(result.version)?result.rows:records.value,operation,true);state.value='ready';}}}catch{if(started===generation){operation.status='unconfirmed';operation.error='The saved state is still unconfirmed. Check saved state again.';}}}
 let lastVisibilityRefresh=0;
 function focusRefresh(event:Event){if(event.target===window&&Date.now()-lastVisibilityRefresh>=50)void loadWorkspace(true,true);}
 function visibilityRefresh(){if(document.visibilityState==='visible'){lastVisibilityRefresh=Date.now();void loadWorkspace(true,true);}}
 window.addEventListener('focus',focusRefresh);document.addEventListener('visibilitychange',visibilityRefresh);

 let unsubscribe:(()=>void)|undefined;
 function receiveAccess(access:GuardrailsHost){if(host.value&&host.value.identity!==access.identity){clearSessionState();adoptAccess(access);void load();if(!repository().hostAndSnapshot)void loadModels();}else adoptAccess(access);}
 watch([key,repository],()=>{
  unsubscribe?.();clearSessionState();request?.abort();modelsRequest?.abort();host.value=null;
  const original=repository(),target=context();
  unsubscribe=original.subscribeHost?.(receiveAccess);
  const cachedHost=original.cachedHost?.(target)??null;
  const cachedSnapshot=cachedHost?original.cachedSnapshot?.(target)??null:null;
  if(cachedHost&&cachedSnapshot&&(!target.path||cachedSnapshot.effective!==null)){
   adoptAccess(cachedHost);
   models.value=cachedSnapshot.models;
   if(target.path)applyScope(cachedSnapshot.records,cachedSnapshot.effective!,target);
   else records.value=cachedSnapshot.records;
   state.value='ready';
   void loadWorkspace(true,true);
  }else{
   void loadWorkspace(false,false);
   if(!original.hostAndSnapshot)void loadModels();
  }
 },{immediate:true});
 onBeforeUnmount(()=>{unsubscribe?.();window.removeEventListener('focus',focusRefresh);document.removeEventListener('visibilitychange',visibilityRefresh);leaveResolve?.(false);leaveResolve=null;generation++;request?.abort();modelsRequest?.abort();request=null;modelsRequest=null;});
 return reactive({host,records,state,hostError,models,entries,selectedId,selected,entry,readOnly,canEdit,dirty,locked,unsupported,contextBlocked,requiresLeaveGuard,leaveOpen,leaveReturn,leaveError,requestLeave,decideLeave,scopeStatuses,scopeError,validation,canSave,canReset,creating,createBusy,createError,createModels,createModelsLoading,canCreate,openCreate,createReturnFocus,closeCreate,create,loadCreateModels,key,viewKey,load,open,close,requestDetailClose,startEditing,finishEditing,change,clear,reset,save,toggle,resetScope,check});
}
export type GuardrailsController=ReturnType<typeof useGuardrailsWorkspace>;
