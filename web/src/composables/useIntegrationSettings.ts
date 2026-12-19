import {computed,nextTick,onBeforeUnmount,reactive,ref,shallowRef,watch} from 'vue';
import type { Integration } from "../lib/responses/integrations.ts";
import type {CatalogRow} from '../lib/tools-catalog';
import type {ToolsOperationContext,ToolsRepository} from '../lib/tools-repository';
import {prepareToolsCloseFocus,settleToolsFocus,toolsActiveElement,toolsLeaveReturnTarget} from '../lib/tools-focus';
import type {PrepareToolsCloseFocus} from '../lib/tools-focus';
import {oauthIdentity} from '../lib/mcp-oauth';
import {toolsResourceKey} from '../lib/tools-workspace';
import {ToolsOperationError} from '../lib/tool-settings';
import {integrationConnectionLabel,integrationSavedKey,type IntegrationTestFeedback,type IntegrationTestRequest} from '../lib/integration-testing';
import {emptyIntegrationDraft,externalIntegrationKey,externalIntegrationKeyStatus,integrationCanConfigureKey,integrationCanEdit,integrationCreatePayload,integrationDraftFrom,integrationErrors,integrationMetadataKey,integrationReplacement,integrationSlug,integrationUpdatePayload} from '../lib/integration-settings';
import type {IntegrationDraft,IntegrationField,IntegrationFieldErrors} from '../lib/integration-settings';

interface ExpectedMetadata{display_name:string;description:string;base_url:string;auth_header_name:string|null;auth_scheme:string;slug:string}
interface Journal{owner:string;id:string|null;slug:string;kind:'create'|'edit';stage:'create'|'metadata'|'configure'|'readback';unknown:boolean;metadataAccepted:boolean;credentialAccepted:boolean;hadSecret:boolean;startRevision:number|null;expected:ExpectedMetadata;ack:Integration|null}
type KeyStatus=Integration['field_status'][number];
type PendingCredential={action:'save';saved:KeyStatus|null}|{action:'remove';acknowledged:boolean};
export interface IntegrationEditorView{identity:number;owner:string;mode:'create'|'edit'|'credential'|'reference';record:Integration|null;reference:{id:string;name:string;description:string;installation:string;credentials:string;connection:string};draft:IntegrationDraft;baseline:string;fields:IntegrationFieldErrors;error:string;message:string;busy:'create'|'update'|'configure'|'remove'|'refresh'|'test'|null;readOnly:boolean;testResult:IntegrationTestFeedback|null;testUnknown:boolean;testUnconfirmed:boolean;testRequest:IntegrationTestRequest|null;testReviewed:boolean;journal:Journal|null;credentialPending:boolean;metadataFingerprint:string|null;source:HTMLElement;fallback:HTMLElement|null}
interface Options{context:()=>ToolsOperationContext|null;repository:()=>ToolsRepository;refresh:()=>Promise<CatalogRow[]>;focus:(field:IntegrationField)=>void;saved:(record:Integration)=>void;prepareCloseFocus?:PrepareToolsCloseFocus}
const journals=new Map<string,Journal>();
const pendingCredentials=new Map<string,PendingCredential>();
const unconfirmedTests=reactive(new Map<string,IntegrationTestRequest>());
const reviewedTests=reactive(new Map<string,IntegrationTestRequest>());
const owner=(context:ToolsOperationContext)=>JSON.stringify([context.key,oauthIdentity(context),toolsResourceKey(context)]);
const realm=(who:string)=>{const parsed=JSON.parse(who);return parsed[2]??who;};
const idKey=(who:string,id:string)=>JSON.stringify([realm(who),'integration','id',id]);
const slugKey=(who:string,slug:string)=>JSON.stringify([realm(who),'integration','slug',slug]);
const fingerprint=(value:ExpectedMetadata)=>JSON.stringify(value);
const sameKeyStatus=(left:KeyStatus,right:KeyStatus)=>left.source===right.source&&left.configured===right.configured&&left.last_four===right.last_four;
const matches=(record:Integration,expected:ExpectedMetadata)=>record.display_name===expected.display_name&&record.description===expected.description&&record.base_url===expected.base_url&&record.auth_scheme===expected.auth_scheme&&record.slug===expected.slug&&(expected.auth_scheme!=='api_key'||record.auth_header_name===expected.auth_header_name);
function remember(journal:Journal){if(journal.id)journals.set(idKey(journal.owner,journal.id),{...journal});journals.set(slugKey(journal.owner,journal.slug),{...journal});}
function forget(journal:Journal){if(journal.id)journals.delete(idKey(journal.owner,journal.id));journals.delete(slugKey(journal.owner,journal.slug));}
export function useIntegrationSettings(options:Options){
 const view=shallowRef<IntegrationEditorView|null>(null),leaveOpen=ref(false),leaveReturn=shallowRef<HTMLElement|null>(null);
 const testResults=reactive(new Map<string,{key:string}&NonNullable<IntegrationEditorView['testResult']>>());
 // Rejecting a write or reusing an earlier metadata acknowledgement must preserve a later test.
 function clearTestResult(target:IntegrationEditorView,id:string){testResults.delete(idKey(target.owner,id));target.testResult=null;}
 function connectionStatus(row:CatalogRow){const context=options.context(),record=row.integrationInfo;if(!context||!record)return null;const key=idKey(owner(context),record.id),result=testResults.get(key);return integrationConnectionLabel(record,unconfirmedTests.has(key)||reviewedTests.has(key),result?.key===integrationSavedKey(record)?result:null,row.connection||'Not tested');}
 const testAvailable=computed(()=>{
  const context=options.context(),target=view.value;
  if(context?.host.state!=='ready'||!context.host.permissions.manage||context.host.configurationScope==='override'||context.host.integrations?.test===false||target?.readOnly)return false;
  return target?.mode!=='credential'||options.repository().mode==='live'||Boolean(context.host.operationsUrl);
 });
 const canTest=computed(()=>{
  const target=view.value;
  if(!target?.record||!testAvailable.value||target.journal||target.credentialPending||target.testUnknown)return false;
  return target.record.kind==='custom_api'||target.mode==='credential'&&target.record.configured;
 });
 const canResolveTest=computed(()=>Boolean(testAvailable.value&&view.value?.testUnknown&&!view.value.busy&&!view.value.journal&&!view.value.credentialPending));
 let request:AbortController|null=null,generation=0,identity=0,alive=true,resolveLeave:((discard:boolean)=>void)|null=null;
 const canCreate=computed(()=>{const context=options.context();return Boolean(context?.host.state==='ready'&&context.host.permissions.manage&&context.host.configurationScope!=='override'&&context.host.integrations?.create!==false&&context.host.integrations?.list!==false);});
 const editable=computed(()=>{
  const context=options.context(),target=view.value;
  if(!context||!target||target.readOnly||context.host.state!=='ready'||!context.host.permissions.manage||context.host.configurationScope==='override')return false;
  if(target.mode==='create')return context.host.integrations?.create!==false;
  if(!target.record)return false;
  if(target.mode==='credential')return integrationCanConfigureKey(target.record,context.host);
  return target.mode==='edit'&&integrationCanEdit(target.record,context.host);
 });
 const dirty=computed(()=>Boolean(view.value&&view.value.mode!=='reference'&&(integrationMetadataKey(view.value.draft)!==view.value.baseline||view.value.draft.key!=='')));
 const canRemoveCredential=computed(()=>{
  const target=view.value;
  if(target?.mode!=='credential'||!target.record||target.busy||target.credentialPending||!editable.value||dirty.value||options.context()?.host.integrations?.remove===false)return false;
  const status=externalIntegrationKeyStatus(target.record);
  return status?.configured===true&&status.source==='tenant';
 });
 function clear(){const target=view.value;if(!target||!['edit','credential'].includes(target.mode)||!target.record||target.busy||target.journal||target.credentialPending||!editable.value)return;target.draft=integrationDraftFrom(target.record);target.baseline=integrationMetadataKey(target.draft);target.fields={};target.error='';target.message='';target.metadataFingerprint=null;}
 const contextOwner=computed(()=>options.context()?owner(options.context()!):'');
 const current=(target:IntegrationEditorView,version:number,signal:AbortSignal)=>alive&&view.value===target&&generation===version&&!signal.aborted&&contextOwner.value===target.owner;
 function invalidate(){const target=view.value;if(target){target.draft.key='';if(target.busy&&target.journal){target.journal.unknown=true;remember(target.journal);}}generation++;request?.abort();request=null;view.value=null;leaveOpen.value=false;resolveLeave?.(false);resolveLeave=null;}
 watch(contextOwner,()=>{testResults.clear();invalidate();});
 watch(()=>options.context()?.host,host=>{const target=view.value;if(!target)return;if(!host||host.state!=='ready'){invalidate();return;}if(!host.permissions.manage){target.draft.key='';generation++;request?.abort();request=null;if(target.journal){target.journal.unknown=true;remember(target.journal);}target.busy=null;target.readOnly=true;target.mode='reference';if(target.record){target.draft=integrationDraftFrom(target.record);target.baseline=integrationMetadataKey(target.draft);}target.error='Integration settings are read-only in this workspace.';return;}if(target.mode==='edit'&&target.record&&!integrationCanEdit(target.record,host)||target.mode==='create'&&host.integrations?.create===false||target.mode==='credential'&&target.record&&!integrationCanConfigureKey(target.record,host)){target.draft.key='';generation++;request?.abort();request=null;if(target.journal){target.journal.unknown=true;remember(target.journal);}target.busy=null;target.readOnly=true;target.mode='reference';target.error='Integration editing is unavailable in this workspace.';}});
 function open(row:CatalogRow|null,source:HTMLElement,fallback:HTMLElement|null){const context=options.context();if(!context||context.host.state!=='ready'||view.value?.busy||view.value&&dirty.value||!row&&!canCreate.value)return false;const record=row?.integrationInfo?structuredClone(row.integrationInfo):null,draft=record?integrationDraftFrom(record):emptyIntegrationDraft(),who=owner(context),pending=record?journals.get(idKey(who,record.id))??(record.slug?journals.get(slugKey(who,record.slug)):undefined):undefined;
  let mode:IntegrationEditorView['mode']='reference';
  if(!row)mode='create';
  else if(record&&integrationCanEdit(record,context.host))mode='edit';
  else if(record&&integrationCanConfigureKey(record,context.host))mode='credential';
  const credentialPending=Boolean(mode==='credential'&&record&&pendingCredentials.has(idKey(who,record.id)));
  view.value=reactive({identity:++identity,owner:who,mode,record,reference:{id:row?.id??'',name:row?.name??'New integration',description:row?.description??'',installation:row?.installation??'',credentials:row?.credentials??'',connection:row?.connection??''},draft,baseline:integrationMetadataKey(draft),fields:{},error:pending||credentialPending?'A previous integration write needs saved-state verification.':'',message:'',busy:null,readOnly:false,testResult:record&&testResults.get(idKey(who,record.id))?.key===integrationSavedKey(record)?testResults.get(idKey(who,record.id))!:null,testUnknown:Boolean(record&&unconfirmedTests.has(idKey(who,record.id))),testUnconfirmed:Boolean(record&&(unconfirmedTests.has(idKey(who,record.id))||reviewedTests.has(idKey(who,record.id)))),testRequest:record?unconfirmedTests.get(idKey(who,record.id))??reviewedTests.get(idKey(who,record.id))??null:null,testReviewed:false,journal:pending?{...pending}:null,credentialPending,metadataFingerprint:null,source,fallback}) as IntegrationEditorView;if(view.value.testResult?.readbackPending)view.value.error='Test result received, but saved state remains unconfirmed. Check saved integration.';return true;
 }
 function change(field:IntegrationField|'auth',value:string){const target=view.value;if(!target||target.busy||target.journal||target.credentialPending||!editable.value||target.mode==='credential'&&field!=='key')return;if(field==='auth'){if(target.mode!=='create'||!['api_key','bearer','api_key_query','none'].includes(value))return;target.draft.auth=value as IntegrationDraft['auth'];target.draft.header='';target.draft.key='';delete target.fields.header;delete target.fields.key;}else{if(target.mode==='edit'&&(field==='slug'||field==='header'&&target.draft.auth==='api_key_query'))return;target.draft[field]=value;delete target.fields[field];if(field==='slug')target.draft.slugEdited=true;if(field==='name'&&!target.draft.slugEdited){target.draft.slug=integrationSlug(value);delete target.fields.slug;}}
  target.error='';target.message='';if(target.mode==='create'){const previous=journals.get(slugKey(target.owner,target.draft.slug));if(previous){target.journal={...previous};target.error='This identifier has an unfinished write. Check saved state before creating another integration.';}}
 }
 function decide(discard:boolean){const target=leaveReturn.value,editor=view.value;if(discard&&editor)leaveReturn.value=returnTarget(editor);leaveOpen.value=false;resolveLeave?.(discard);resolveLeave=null;if(!discard)void nextTick().then(()=>settleToolsFocus(target,true,()=>editor!==null&&!leaveOpen.value&&view.value===editor&&contextOwner.value===editor.owner));}
 // The retained collection is hidden in companion mode until the Panel closes.
 function returnTarget(target:IntegrationEditorView){const usable=(element:HTMLElement|null)=>Boolean(element?.isConnected&&!element.matches(':disabled'));const row=target.record?document.getElementById('integration-manage-'+target.record.id):null;return usable(target.source)?target.source:usable(row)?row:usable(target.fallback)?target.fallback:null;}
 async function close(origin?:HTMLElement,explicit=false){
  const target=view.value;if(!target)return true;if(target.busy)return false;
  const active=origin??toolsActiveElement(),recover=explicit||!active||active===document.body||Boolean(document.getElementById('integration-panel')?.contains(active));
  if(dirty.value){if(resolveLeave)return false;leaveReturn.value=toolsLeaveReturnTarget(active);leaveOpen.value=true;const discard=await new Promise<boolean>(resolve=>resolveLeave=resolve);if(!discard||view.value!==target)return false;}
  target.draft.key='';
  const restoreFocus = (options.prepareCloseFocus ?? prepareToolsCloseFocus)(
    () => returnTarget(target), () => !view.value && contextOwner.value === target.owner, recover ? null : active,
  );
  view.value=null;
  await nextTick();
  await restoreFocus?.();
  return true;
 }
 async function readBack(target:IntegrationEditorView,journal:Journal,context:ToolsOperationContext,version:number,signal:AbortSignal,thenTest=false){
  let record:Integration,rows:CatalogRow[];if(!journal.id){rows=await options.refresh();if(!current(target,version,signal))return;const found=rows.find(row=>row.integrationInfo?.slug===journal.slug)?.integrationInfo;if(!found)throw new Error('The created integration was not returned.');journal.id=found.id;remember(journal);record=await options.repository().retrieveIntegration(context,found.id,signal);}else{const results=await Promise.all([options.repository().retrieveIntegration(context,journal.id,signal),options.refresh()]);record=results[0];rows=results[1];}
  if(!current(target,version,signal))return;if(record.kind!=='custom_api'||!matches(record,journal.expected)||!rows.some(row=>row.id===record.id))throw new Error('Saved integration details do not yet match this operation.');target.record=record;
  if(journal.unknown&&(journal.stage==='configure'||journal.kind==='create'&&journal.hadSecret)){target.mode='edit';target.draft=integrationDraftFrom(record);target.baseline=integrationMetadataKey(target.draft);throw new Error('Credential outcome is still unknown. An already-configured summary does not verify the submitted value.');}
  if(journal.unknown&&journal.stage==='metadata'&&(!record.revision||journal.startRevision===null||record.revision<=journal.startRevision))throw new Error('The metadata write outcome is still unknown.');
  if(journal.unknown&&journal.stage==='metadata'&&journal.hadSecret){forget(journal);target.journal=null;target.draft=integrationDraftFrom(record);target.baseline=integrationMetadataKey(target.draft);target.metadataFingerprint=fingerprint(journal.expected);target.error='Metadata verified. Re-enter a replacement credential to finish saving.';return;}
  if(journal.ack&&record.revision!==null&&journal.ack.revision!==null&&record.revision<journal.ack.revision)throw new Error('The saved integration revision is not current.');
  if(journal.credentialAccepted&&(!record.configured||journal.ack?.field_status.some(expected=>!record.field_status.some(field=>field.id===expected.id&&field.configured===expected.configured&&field.last_four===expected.last_four))))throw new Error('The saved credential summary could not be verified.');
  forget(journal);target.journal=null;target.draft=integrationDraftFrom(record);target.baseline=integrationMetadataKey(target.draft);target.fields={};target.error='';target.busy=null;clearTestResult(target,record.id);options.saved(record);
  if(thenTest){target.mode='edit';await testConnection();}
  else await close();
 }
 async function checkCredential(target:IntegrationEditorView,context:ToolsOperationContext,version:number,signal:AbortSignal){
  const id=target.record!.id,key=idKey(target.owner,id);
  const pending=pendingCredentials.get(key);
  if(!pending)return;
  const [saved,rows]=await Promise.all([options.repository().retrieveIntegration(context,id,signal),options.refresh()]);
  if(!current(target,version,signal))return;
  const row=rows.find(row=>row.id===id)?.integrationInfo;
  const status=externalIntegrationKeyStatus(saved),catalogStatus=row&&externalIntegrationKeyStatus(row);
  if(!status||!catalogStatus||!sameKeyStatus(status,catalogStatus))throw new Error('Saved credential status could not be verified.');

  pendingCredentials.delete(key);
  target.credentialPending=false;
  target.record=saved;
  target.busy=null;
  clearTestResult(target,id);
  unconfirmedTests.delete(key);
  reviewedTests.delete(key);
  target.testUnknown=false;
  target.testUnconfirmed=false;
  target.testRequest=null;
  target.testReviewed=false;

  if(pending.action==='save'&&pending.saved&&sameKeyStatus(pending.saved,status)){
   options.saved(saved);
   await close();
   return;
  }
  if(pending.action==='remove'&&!status.configured&&status.source!=='tenant'){
   target.message=status.source==='platform'
    ? 'Organization key removed. This integration now uses the platform key.'
    : 'Organization key removed. This integration now needs an API key.';
  }else if(pending.action==='save'?pending.saved:pending.acknowledged){
   target.error='The credential changed during verification. The latest saved status is shown.';
  }else{
   target.error=pending.action==='remove'
    ? 'An organization key is still saved. The removal could not be confirmed.'
    : 'Saved status refreshed. The previous save outcome is unknown.';
  }
  await nextTick();
  if(current(target,version,signal))options.focus('key');
 }
 async function writeCredential(target:IntegrationEditorView,context:ToolsOperationContext,pending:PendingCredential){
  const record=target.record!;
  const key=idKey(target.owner,record.id);
  const payload=pending.action==='save'?{credentials:{api_key:target.draft.key}}:null;
  const version=generation,operation=request=new AbortController();
  pendingCredentials.set(key,pending);
  target.credentialPending=true;
  target.error='';
  target.message='';
  target.busy=pending.action==='save'?'configure':'remove';
  try{
   if(pending.action==='save'&&payload){
    const saved=await options.repository().configureIntegration(context,record.id,payload,operation.signal);
    const status=externalIntegrationKeyStatus(saved);
    const ending=Array.from(payload.credentials.api_key.trim()).slice(-4).join('');
    if(status?.configured&&status.source==='tenant'&&status.last_four===ending)pending.saved=status;
   }else if(pending.action==='remove'){
    await options.repository().removeIntegrationCredential(context,record.id,operation.signal);
    pending.acknowledged=true;
   }
   if(!current(target,version,operation.signal))return;
   target.draft.key='';
   if(pending.action==='save'&&!pending.saved)throw new ToolsOperationError('Credential save outcome is unconfirmed.',202);
   try{await checkCredential(target,context,version,operation.signal);}
   catch{if(current(target,version,operation.signal))target.error='Couldn’t verify the saved credential. Check saved integration.';}
  }catch(reason){
   if(!current(target,version,operation.signal))return;
   if(reason instanceof ToolsOperationError&&reason.status>=400&&reason.status<500&&reason.status!==408){
    pendingCredentials.delete(key);
    target.credentialPending=false;
    target.error=pending.action==='remove'?'The organization key couldn’t be removed.':'The credential couldn’t be saved.';
    if(reason.status===403){target.draft.key='';target.readOnly=true;}
   }else{
    target.draft.key='';
    target.error=pending.action==='remove'
     ? 'We couldn’t confirm the removal. Check the saved integration before trying again.'
     : 'We couldn’t confirm the save. Check the saved integration before trying again.';
   }
  }finally{
   if(payload)payload.credentials.api_key='';
   if(current(target,version,operation.signal))target.busy=null;
  }
 }
 async function removeCredential(){
  const target=view.value,context=options.context();
  if(!target||!context||!canRemoveCredential.value)return;
  await writeCredential(target,context,{action:'remove',acknowledged:false});
 }
 async function save(thenTest=false){const target=view.value,context=options.context();if(!target||!context||target.busy||target.journal||target.credentialPending||!editable.value||target.mode==='reference'||target.mode==='edit'&&!dirty.value||thenTest&&(!testAvailable.value||target.testUnknown))return;
  if(target.mode==='credential'){
   if(thenTest||!dirty.value)return;
   if(!target.draft.key.trim()||/[\r\n]/.test(target.draft.key)){
    target.fields={key:'Enter an API key without line breaks.'};
    await nextTick();
    if(view.value===target)options.focus('key');
    return;
   }
   await writeCredential(target,context,{action:'save',saved:null});
   return;
  }
  const fields=integrationErrors(target.draft,target.record);if(Object.keys(fields).length){target.fields=fields;await nextTick();if(view.value===target)options.focus(Object.keys(fields)[0] as IntegrationField);return;}
  const replacement=integrationReplacement(target.draft);if(target.mode==='edit'&&replacement&&context.host.integrations?.configure===false){target.fields={key:'Credential replacement is unavailable here. Leave blank to keep the saved credential.'};await nextTick();if(view.value===target)options.focus('key');return;}
  const create=target.mode==='create',createPayload=create?integrationCreatePayload(target.draft):null,updatePayload=!create?integrationUpdatePayload(target.record!,target.draft):null,expected:ExpectedMetadata={display_name:target.draft.name.trim(),description:target.record?.description||target.draft.name.trim(),base_url:target.draft.url,auth_header_name:target.draft.auth==='api_key'?target.draft.header:null,auth_scheme:target.draft.auth,slug:target.draft.slug};
  const journal:Journal={owner:target.owner,id:target.record?.id??null,slug:target.draft.slug,kind:create?'create':'edit',stage:create?'create':'metadata',unknown:false,metadataAccepted:false,credentialAccepted:false,hadSecret:Boolean(replacement),startRevision:target.record?.revision??null,expected,ack:null},version=generation,operation=request=new AbortController();target.journal=journal;target.busy=create?'create':'update';target.error='';target.message='';target.fields={};
  try{
   let saved:Integration;if(create){saved=await options.repository().createIntegration(context,createPayload!,operation.signal);journal.id=saved.id;journal.ack=saved;clearTestResult(target,saved.id);journal.unknown=false;journal.metadataAccepted=true;journal.credentialAccepted=Boolean(replacement);remember(journal);if(!current(target,version,operation.signal))return;if(saved.kind!=='custom_api'||!matches(saved,expected))throw new ToolsOperationError('Created integration details are unconfirmed.',202);target.record=saved;target.baseline=integrationMetadataKey(target.draft);target.draft.key='';}
   else{if(target.metadataFingerprint===fingerprint(expected)){saved=target.record!;journal.ack=saved;journal.metadataAccepted=true;}else{saved=await options.repository().updateIntegration(context,target.record!.id,updatePayload!,operation.signal);journal.ack=saved;clearTestResult(target,saved.id);journal.unknown=false;journal.metadataAccepted=true;remember(journal);if(!current(target,version,operation.signal))return;if(saved.kind!=='custom_api'||!matches(saved,expected))throw new ToolsOperationError('Saved metadata is unconfirmed.',202);target.record=saved;target.baseline=integrationMetadataKey(target.draft);target.metadataFingerprint=fingerprint(expected);}
    if(replacement){if(!current(target,version,operation.signal)||!editable.value)return;const latest=options.context();if(!latest||owner(latest)!==target.owner||latest.host.integrations?.configure===false){forget(journal);target.journal=null;target.draft.key='';target.error='Integration details were saved. This workspace doesn’t allow replacing credentials.';return;}journal.stage='configure';target.busy='configure';try{saved=await options.repository().configureIntegration(latest,saved.id,replacement,operation.signal);journal.ack=saved;clearTestResult(target,saved.id);journal.unknown=false;journal.credentialAccepted=true;remember(journal);if(!current(target,version,operation.signal))return;if(saved.kind!=='custom_api'||!matches(saved,expected))throw new ToolsOperationError('Credential outcome is unconfirmed.',202);target.record=saved;target.draft.key='';}catch(reason){if(!current(target,version,operation.signal))return;if(reason instanceof ToolsOperationError&&reason.status===202){journal.unknown=true;remember(journal);target.draft.key='';target.error='Integration details were saved. Refresh the integration to check whether the new credential was saved.';return;}forget(journal);target.journal=null;if(reason instanceof ToolsOperationError&&reason.status===403){target.draft.key='';target.readOnly=true;target.error='Integration details were saved. You don’t have permission to change credentials here.';}else target.error='Integration details were saved. The credential couldn’t be replaced. Retry to save the new credential.';return;}}
   }
   journal.stage='readback';remember(journal);target.draft.key='';try{await readBack(target,journal,context,version,operation.signal,thenTest);}catch(reason){if(current(target,version,operation.signal))target.error='Couldn’t confirm the saved changes. Refresh the integration to check before editing again.';}
  }catch(reason){if(!current(target,version,operation.signal))return;if(reason instanceof ToolsOperationError&&reason.status===202){journal.unknown=true;remember(journal);target.draft.key='';target.error='We couldn’t confirm the save. Refresh the integration before editing again.';}else{forget(journal);target.journal=null;target.error=reason instanceof Error?reason.message:'The integration could not be saved.';if(reason instanceof ToolsOperationError&&reason.status===403){target.draft.key='';target.readOnly=true;}}}
  finally{if(createPayload?.api_key)delete createPayload.api_key;if(replacement)replacement.credentials.api_key='';if(current(target,version,operation.signal))target.busy=null;}
 }
 async function refresh(){
  const target=view.value,context=options.context();if(!target||target.busy||!context)return;
  if(target.mode==='credential'&&target.credentialPending&&editable.value){
   const version=generation,operation=request=new AbortController();target.busy='refresh';target.error='';
   try{await checkCredential(target,context,version,operation.signal);}
   catch{if(current(target,version,operation.signal))target.error='Saved credential could not be verified. Check again.';}
   finally{if(current(target,version,operation.signal))target.busy=null;}
   return;
  }
  if(!target.journal){if(target.testUnknown)await refreshUnknownTest(target,context);else if(target.testResult?.readbackPending)await refreshTest();return;}
  const version=generation,operation=request=new AbortController();target.busy='refresh';target.error='';
  try{await readBack(target,target.journal,context,version,operation.signal);}catch(reason){if(current(target,version,operation.signal))target.error=reason instanceof Error?reason.message:'Saved integration could not be verified.';}finally{if(current(target,version,operation.signal))target.busy=null;}
 }
 async function testConnection(){
  const target=view.value,context=options.context();if(!target?.record||!context||target.busy||!canTest.value)return;
  const previouslyUnconfirmed=target.testUnconfirmed,previousRequest=target.testRequest,record=target.record,testKey=idKey(target.owner,record.id),savedKey=integrationSavedKey(record),version=generation,operation=request=new AbortController();
  target.busy='test';target.error='';target.message='';target.testResult=null;target.testUnconfirmed=true;target.testRequest={id:record.id,reference:record.slug??record.id,url:record.base_url,startedAt:new Date().toISOString()};target.testReviewed=false;testResults.delete(testKey);unconfirmedTests.set(testKey,target.testRequest);
  try{
   const result=await options.repository().testIntegration(context,record.id,operation.signal);unconfirmedTests.delete(testKey);reviewedTests.delete(testKey);
   if(!current(target,version,operation.signal)||!testAvailable.value||!target.record||integrationSavedKey(target.record)!==savedKey)return;
   target.testUnconfirmed=false;const outcome={key:savedKey,ok:result.ok,message:result.ok?'Connection successful.':record.kind==='custom_api'?'Connection failed. Check the API URL and authentication.':'Connection failed. Check the saved API key.',readbackPending:true};testResults.set(testKey,outcome);target.testResult=outcome;
   await readTestState(target,context,savedKey,version,operation.signal);
  }catch(reason){
   if(!current(target,version,operation.signal))return;
   if(target.mode==='credential'&&reason instanceof ToolsOperationError&&reason.status===409){
    unconfirmedTests.delete(testKey);
    reviewedTests.delete(testKey);
    target.testUnconfirmed=false;
    target.testRequest=null;
    target.record={...record,last_tested_at:null,last_test_error:null};
    try{
     const [latest]=await Promise.all([options.repository().retrieveIntegration(context,record.id,operation.signal),options.refresh()]);
     if(!current(target,version,operation.signal))return;
     target.record=latest;
     target.error='The saved key changed during the test. Test the current key again.';
    }catch{
     if(current(target,version,operation.signal))target.error='The saved key changed during the test. Reopen the integration before testing again.';
    }
    return;
   }
   if(reason instanceof ToolsOperationError&&reason.status===202){target.testUnknown=true;target.error='We couldn’t confirm the test result. Review the previous request before testing again.';}
   else{unconfirmedTests.delete(testKey);target.testUnconfirmed=previouslyUnconfirmed;target.testRequest=previousRequest;target.testResult={ok:false,message:"Couldn't test this connection. Try again."};testResults.set(testKey,{key:savedKey,...target.testResult});if(reason instanceof ToolsOperationError&&reason.status===403){target.draft.key='';target.readOnly=true;}}
  }finally{if(current(target,version,operation.signal))target.busy=null;}
 }
 async function readTestState(target:IntegrationEditorView,context:ToolsOperationContext,savedKey:string,version:number,signal:AbortSignal){
  if(!target.record)return;const id=target.record.id;
  try{
   const [record]=await Promise.all([options.repository().retrieveIntegration(context,id,signal),options.refresh()]);if(!current(target,version,signal))return;
   if(integrationSavedKey(record)!==savedKey){target.testResult=null;testResults.delete(idKey(target.owner,id));target.readOnly=true;target.error='The saved integration changed during the test. Reload its details before saving or testing again.';return;}
   target.record=record;if(target.testResult){target.testResult.readbackPending=false;target.testResult.connection=target.testResult.ok?'Passed this session':'Failed this session';testResults.set(idKey(target.owner,id),{key:savedKey,...target.testResult});}target.error='';
  }catch{if(current(target,version,signal))target.error='The test finished. Refresh the integration to confirm its saved settings.';}
 }
 async function refreshTest(){
  const target=view.value,context=options.context();if(!target?.record||target.busy||!context)return;const version=generation,operation=request=new AbortController();target.busy='refresh';target.error='';
  try{await readTestState(target,context,integrationSavedKey(target.record),version,operation.signal);}finally{if(current(target,version,operation.signal))target.busy=null;}
 }
 async function refreshUnknownTest(target:IntegrationEditorView,context:ToolsOperationContext){
  if(!target.record||!testAvailable.value)return;
  const before=integrationSavedKey(target.record),id=target.record.id;
  const version=generation,operation=request=new AbortController();
  target.busy='refresh';target.error='';
  try{
   const [saved]=await Promise.all([options.repository().retrieveIntegration(context,id,operation.signal),options.refresh()]);
   if(!current(target,version,operation.signal)||!testAvailable.value)return;
   if(integrationSavedKey(saved)!==before){
    target.readOnly=true;
    target.error='Saved settings changed. Close and reopen this integration before saving or testing. The previous test result is still unknown.';
    return;
   }
   target.record=saved;
   target.error='The test outcome is still unconfirmed. No test was sent.';
  }catch{
   if(current(target,version,operation.signal))target.error='Couldn’t read the saved integration. The test outcome is still unconfirmed.';
  }finally{
   if(current(target,version,operation.signal))target.busy=null;
  }
 }
 function reviewTest(reviewed:boolean){if(canResolveTest.value&&view.value)view.value.testReviewed=reviewed;}
 function resolveTest(){const target=view.value,context=options.context();if(!target?.record||!target.testRequest||!context||!canResolveTest.value||!target.testReviewed||contextOwner.value!==target.owner)return;const key=idKey(target.owner,target.record.id);reviewedTests.set(key,target.testRequest);unconfirmedTests.delete(key);target.testUnknown=false;target.testReviewed=false;target.testResult=null;target.error='';target.message='Previous request marked reviewed. No test was sent. You can start a new connection test.';}
 onBeforeUnmount(()=>{alive=false;invalidate();});
 return{view,connectionStatus,canCreate,editable,dirty,leaveOpen,leaveReturn,open,change,clear,close,decide,save,refresh,invalidate,canTest,testAvailable,canRemoveCredential,removeCredential,canResolveTest,reviewTest,resolveTest,test:testConnection};
}
