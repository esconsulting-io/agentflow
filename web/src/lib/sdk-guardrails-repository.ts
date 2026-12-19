import {
  getSettingsApiV1SettingsGet, listGuardrailsApiV1GuardrailsGet, getGuardrailApiV1GuardrailsGuardrailIdGet,
  postGuardrailApiV1GuardrailsPost, updateGuardrailApiV1GuardrailsGuardrailIdPatch, getGuardrailModelsApiV1GuardrailsModelsGet,
  getLlmModelOptionsApiV1LlmConfigModelOptionsGet, getEffectiveConfigApiV1AdminScopesEffectiveConfigGet,
  deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete, putScopedResourceBindingApiV1AdminScopesResourceBindingsPut,
} from '@es-agentflow/sdk';
import type { WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { parseGuardrailSummary, parseGuardrailDetail } from "./responses/guardrails.ts";
import { parseLlmAdminModelOptions } from "./responses/models.ts";
import { parseEffectiveConfig, parseScopedResourceBinding, parseDeleteResult } from "./responses/resources/admin_scopes.ts";
import { AgentFlowError, AuthenticationError } from "./responses/errors.ts";
import type { GuardrailCreateRequest } from '@es-agentflow/sdk';
import type {TenantGuardrailUpdate} from './guardrails.ts';
import {toRaw} from 'vue';
import {guardrailsContextKey,isRecord,parseGuardrails} from './guardrails.ts';
import type {GuardrailsHost,GuardrailsRepository} from './guardrails.ts';
import {parseGuardrailEffective} from './guardrail-scope.ts';
import {GuardrailWriteError} from './guardrail-tenant-mutations.ts';
import {readScopeSelection,validateContext,sameRef} from './workspace-scope.ts';
import type {WorkspaceContext} from './workspace-scope';
import {validateScopePath} from './scoped-sdk.ts';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';
import type {GuardrailEffective} from './guardrail-scope.ts';
import type {GuardrailModel,GuardrailRecord} from './guardrails.ts';

export interface SdkGuardrailsOptions {client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;authorityCache?:SessionAuthorityCache}
const retired=new WeakSet<object>();let serial=0;
export function retireSdkGuardrailsSession(session:object){retired.add(session);}
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim())&&value===value.trim();
function records(value:unknown){
 if(!isRecord(value)||!Array.isArray(value.guardrails))throw Error('Guardrail records could not be verified.');
 return parseGuardrails({guardrails:value.guardrails.map(raw=>{const item=parseGuardrailDetail(raw);return{...item,label:item.name,enabled:item.available,allowed_models:item.available_models,is_custom:item.source==='custom'};})});
}
function principalHint(headers:Headers){try{
 const payload=headers.get('authorization')?.split(' ')[1]?.split('.')[1];if(!payload)return null;
 const base=payload.replaceAll('-','+').replaceAll('_','/'),value=JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(base+'='.repeat((4-base.length%4)%4)),c=>c.charCodeAt(0))));
 return isRecord(value)&&text(value.iss)&&text(value.sub)?JSON.stringify([value.iss,value.sub,value.org_id??null]):null;
 }catch{return null;}}
function updatePayload(value:TenantGuardrailUpdate){
 if(!isRecord(value)||Object.keys(value).some(key=>!['policy','model','replacement_message','config','cadence','enabled'].includes(key))||value.policy!==null&&typeof value.policy!=='string'||value.model!==null&&typeof value.model!=='string'||typeof value.replacement_message!=='string'||!isRecord(value.config)||!['every_turn','first_message'].includes(value.cadence)||value.enabled!==undefined&&typeof value.enabled!=='boolean')throw new GuardrailWriteError('rejected');
 return structuredClone(value);
}

export function createSdkGuardrailsRepository(options:SdkGuardrailsOptions):GuardrailsRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});
 if(context.path)context.path=validateContext(context.provider,context.path);
 const key=guardrailsContextKey(context),instance='guardrails-sdk-'+ ++serial,session=options.session??options.client;
 const tenantHeader=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),listeners=new Set<(host:GuardrailsHost)=>void>();
 let current:GuardrailsHost|null=null,live=true,sequence=0,observed=0,epoch=0,cacheVersion=0;
 let cachedData:{epoch:number;cacheVersion:number;identity:string;records:GuardrailRecord[];models:GuardrailModel[];effective:GuardrailEffective|null}|null=null;
 const warmFlight=createWarmFlight<{host:GuardrailsHost;records?:GuardrailRecord[];models?:GuardrailModel[];effective?:GuardrailEffective;listError?:unknown}>();
 function clearCaches(){cacheVersion++;cachedData=null;}
 function isEnded(){return !live||retired.has(session)||retired.has(options.client);}
 const signature=(host:GuardrailsHost|null)=>JSON.stringify([host?.identity,host?.state,host?.canManageTenant,host?.list,host?.update,host?.scopeWrite]);
 function active(signal:AbortSignal){signal.throwIfAborted();if(isEnded())throw new AuthenticationError('The Guardrails session ended.',{status_code:401});}
 function checkContext(target:WorkspaceContext){if(guardrailsContextKey(target)!==key)throw Error('The Guardrails target changed.');}
 function publish(host:GuardrailsHost,order:number){
  if(order<observed){if(signature(host)!==signature(current))throw Error('Guardrail access verification was superseded.');return current!;}
  observed=order;if(host.state!=='ready')clearCaches();if(signature(host)!==signature(current)){epoch++;clearCaches();current=host;for(const listener of listeners)listener(host);}return current!;
 }
 function revoke(order:number,authentication=false){warmFlight.cancel();clearCaches();if(current&&order>=observed)publish({...current,canManageTenant:authentication?null:false,state:authentication?'verification-error':'ready',update:false,scopeWrite:false},order);}
 async function operation(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const order=++sequence,fixed=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, fixed))throw new AuthenticationError('Sign in to open Guardrails.',{status_code:401});
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([name])=>!name.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenantHeader)throw Error('The selected Guardrails tenant changed.');
  const raw=new Map<string,unknown>();let attempted=false,acknowledged=false,rejected=false,allowed:(()=>boolean)|null=null;
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(options.fetch??fetch,()=>allowAuthorityCache):(options.fetch??fetch);
  const capture:typeof fetch=async(input,init)=>{
   active(signal);const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=(init?.method??'GET').toUpperCase();
   const mutation=method!=='GET'&&method!=='HEAD'&&!(method==='POST'&&path==='/api/v1/admin/scopes/effective-config');
   if(mutation){if(!allowed?.())throw Error('Guardrail access changed before dispatch.');attempted=true;}
   const response=await transportFetch(input,{...init,signal:AbortSignal.any([signal,...(init?.signal?[init.signal]:[])])});
   if(mutation){acknowledged ||= response.ok;rejected ||= response.status>=400&&response.status<500&&response.status!==408||response.status===501;}
   if(response.status===401)revoke(order,true);
   else if(response.status===403&&(mutation||path==='/api/v1/guardrails'))revoke(order);
   if(response.ok&&response.status!==204)raw.set(method+' '+path,await response.clone().json());
   active(signal);return response;
  };
  const session:WorkspaceSession={endpoint:options.client.endpoint,transport:{timeout:options.client.transport.timeout,extra_headers},auth:{headers:async()=>Object.fromEntries(fixed),refresh:async()=>{revoke(order,true);throw new AuthenticationError('The Guardrails authentication changed.',{status_code:401});}}};
  const request=scopedCoreSession(session,null,capture)(signal);
  async function authorize(){
   const directory=createSessionScopeDirectory(options.client, session,capture);
   const [settingsResult,providersResult,selectionResult]=await Promise.allSettled([
    getSettingsApiV1SettingsGet(request()),
    directory.providers(signal),
    readScopeSelection(request,context.provider.provider_id,context.path?.scope??null),
   ]);
   if(settingsResult.status==='rejected')throw settingsResult.reason;
   const facts=raw.get('GET /api/v1/settings'),hint=principalHint(fixed);
   if(!isRecord(facts)||!isRecord(facts.settings)||!text(facts.tenant_name)||!text(facts.user_id)&&!hint||facts.user_id!==null&&!text(facts.user_id)||tenantHeader!==null&&facts.tenant_name!==tenantHeader)throw Error('Guardrails identity could not be verified.');
   const identity=JSON.stringify([instance,facts.tenant_name,facts.user_id,hint]);let manage=true,validatedEffective:GuardrailEffective|null=null;
   try{
    if(providersResult.status==='rejected')throw providersResult.reason;
    const provider=providersResult.value.find(value=>value.provider_id===context.provider.provider_id);if(!provider)throw Error('The Guardrails provider is unavailable.');
    if(selectionResult.status==='rejected')throw selectionResult.reason;
    const {rawPath,effective}=selectionResult.value;
    const resolvedPath=context.path?validateContext(provider,validateScopePath(rawPath!,provider.provider_id,context.path.scope)):null;
    const expectedPath=resolvedPath?.path??[];
    if(effective.provider_id!==provider.provider_id||effective.path.length!==expectedPath.length||effective.path.some((ref,index)=>!sameRef(ref,expectedPath[index]!)))throw Error('The effective workspace context did not match the selection.');
    if(guardrailsContextKey({provider,path:resolvedPath})!==key)throw Error('The authorized Guardrails ancestry changed.');
    if(context.path)validatedEffective=parseGuardrailEffective(raw.get('GET /api/v1/admin/scopes/effective-config'));
   }catch(error){if(error instanceof AgentFlowError&&error.status_code===403)manage=false;else throw error;}
   active(signal);return {host:publish({identity,state:'ready',canManageTenant:manage,list:true,update:manage,scopeWrite:manage},order),validatedEffective};
  }
  return {request,raw,order,authorize,allow(check:()=>boolean){allowed=check;},get definite(){return !attempted||rejected&&!acknowledged;}};
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function run<T>(target:WorkspaceContext,signal:AbortSignal,write:boolean,work:(op:Operation)=>Promise<T>):Promise<T>{
  let op:Operation|null=null,authorized=false;const expected=current?.identity,started=epoch;
  try{
   if(write){warmFlight.cancel();clearCaches();}
   checkContext(target);if(write&&(!expected||current?.canManageTenant!==true))throw new GuardrailWriteError('rejected');
   op=await operation(signal);const {host:access}=await op.authorize();authorized=true;
   if(expected&&access.identity!==expected||expected&&started!==epoch)throw Error('The Guardrails owner or authority changed.');
   if(write&&access.canManageTenant!==true)throw new GuardrailWriteError('rejected');
   const owner=access.identity,authorizedEpoch=epoch;
   op.allow(()=>live&&!retired.has(session)&&!retired.has(options.client)&&current?.identity===owner&&current.canManageTenant===true&&epoch===authorizedEpoch);
   const result=await work(op);active(signal);if(current?.identity!==owner||epoch!==authorizedEpoch)throw Error('The Guardrails owner changed during the request.');if(write)clearCaches();return result;
  }catch(error){if(write)clearCaches();if(!authorized&&!signal.aborted&&live&&current&&op)revoke(op.order,true);if(write){const failure=new GuardrailWriteError(op?.definite===false?'uncertain':'rejected');failure.cause=error;throw failure;}throw error;}
 }
 async function fetchList(op:Operation){
  const rows=(await listGuardrailsApiV1GuardrailsGet({...op.request(),query:{include_unavailable:true}})).data.map(value=>parseGuardrailSummary(value));
  const rawRows=op.raw.get('GET /api/v1/guardrails');
  const listItems=Array.isArray(rawRows)?rawRows:null;
  const details=await Promise.all(rows.map((row,index)=>{const rawRow=listItems?.[index];if(isRecord(rawRow)&&rawRow.id===row.id){try{records({guardrails:[rawRow]});return rawRow;}catch{}}return getGuardrailApiV1GuardrailsGuardrailIdGet({...op.request(),path:{guardrail_id:row.id}}).then(result=>parseGuardrailDetail(result.data));}));
  return records({guardrails:details});
 }
 async function fetchModels(op:Operation){
  const catalog=parseLlmAdminModelOptions((await getLlmModelOptionsApiV1LlmConfigModelOptionsGet(op.request())).data),raw=op.raw.get('GET /api/v1/llm/config/model-options');
  if(!isRecord(raw)||!Array.isArray(raw.agentflow_catalog_models)||!Array.isArray(raw.byo_credential_models))throw Error('Guardrail model metadata is unavailable.');
  return [...catalog.agentflow_catalog_models,...catalog.byo_credential_models].filter(model=>model.category==='chat').map(model=>({id:model.id,label:model.name,provider:model.provider,disabled:!model.available||model.provider_accessible===false,disabledReason:model.availability_reason??model.provider_access_reason??undefined}));
 }
 async function fetchEffective(op:Operation){
  if(!context.path)throw Error('Choose a scoped Guardrails context.');
  const value=parseEffectiveConfig((await getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...op.request(),query:{provider_id:context.provider.provider_id,scope_type:context.path.scope.scope_type,scope_id:context.path.scope.scope_id}})).data);
  if(value.provider_id!==context.provider.provider_id||value.path.length!==context.path.path.length||value.path.some((ref,index)=>!sameRef(ref,context.path!.path[index]!)))throw Error('Guardrails effective context changed.');
  return parseGuardrailEffective(op.raw.get('GET /api/v1/admin/scopes/effective-config'));
 }
 async function executeHostAndSnapshot(target:WorkspaceContext,signal:AbortSignal,allowAuthorityCache:boolean){
  checkContext(target);let op:Operation|null=null,authorized=false;
  try{
   op=await operation(signal,allowAuthorityCache);const {host:access,validatedEffective}=await op.authorize();authorized=true;
   const owner=access.identity,authorizedEpoch=epoch,startedCacheVersion=cacheVersion;
   if(access.state!=='ready'||!access.list)return{host:access};
   const effectivePromise=context.path?(validatedEffective!==null?Promise.resolve(validatedEffective):fetchEffective(op)):Promise.resolve(null);
   const [listResult,modelsResult,effectiveResult]=await Promise.allSettled([fetchList(op),fetchModels(op),effectivePromise]);
   active(signal);
   if(current?.identity!==owner||epoch!==authorizedEpoch)throw Error('The Guardrails owner changed during the request.');
   const loadedRecords=listResult.status==='fulfilled'?listResult.value:undefined;
   const loadedModels=modelsResult.status==='fulfilled'?modelsResult.value:undefined;
   const loadedEffective=effectiveResult.status==='fulfilled'?effectiveResult.value:undefined;
   const listError=listResult.status==='rejected'?listResult.reason:effectiveResult.status==='rejected'?effectiveResult.reason:undefined;
   if(cacheVersion===startedCacheVersion&&loadedRecords!==undefined&&(!context.path||loadedEffective!==undefined)){
    cachedData={epoch,cacheVersion:startedCacheVersion,identity:owner,records:structuredClone(loadedRecords),models:structuredClone(loadedModels??cachedData?.models??[]),effective:loadedEffective?structuredClone(loadedEffective):null};
   }
   return{
    host:current,
    ...(loadedRecords!==undefined?{records:loadedRecords}:{}),
    ...(loadedModels!==undefined?{models:loadedModels}:{}),
    ...(loadedEffective!=null?{effective:loadedEffective}:{}),
    ...(listError!==undefined?{listError}:{}),
   };
  }catch(error){if(!authorized&&!signal.aborted&&live&&current&&op)revoke(op.order,true);throw error;}
 }
 return {
  mode:'live',key,retire(){live=false;warmFlight.cancel();epoch++;clearCaches();listeners.clear();},subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  cachedHost(target){
   if(isEnded()||guardrailsContextKey(target)!==key||current?.state!=='ready')return null;
   return structuredClone(current);
  },
  cachedSnapshot(target){
   if(isEnded()||guardrailsContextKey(target)!==key||current?.state!=='ready'||!cachedData||cachedData.epoch!==epoch||cachedData.cacheVersion!==cacheVersion||cachedData.identity!==current.identity)return null;
   return structuredClone({records:cachedData.records,models:cachedData.models,effective:cachedData.effective});
  },
  async host(target,signal){warmFlight.cancel();checkContext(target);let op:Operation|null=null;try{op=await operation(signal,false);return (await op.authorize()).host;}catch(error){if(!signal.aborted&&live&&current&&op)revoke(op.order,true);throw error;}},
  hostAndSnapshot(target,signal,callOptions){
   checkContext(target);
   if(callOptions?.force){
    warmFlight.cancel();
    return executeHostAndSnapshot(target,signal,false);
   }
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
   return executeHostAndSnapshot(target,signal,true);
  },
  warmUp(){
   if(isEnded()||cachedData!==null)return;
   warmFlight.start(s=>executeHostAndSnapshot(context,s,true));
  },
  list(target,signal){return run(target,signal,false,op=>fetchList(op));},
  models(target,signal){return run(target,signal,false,op=>fetchModels(op));},
  createModels(target,signal){return run(target,signal,false,async op=>{
   if(context.path)throw new GuardrailWriteError('rejected');
   const ids=(await getGuardrailModelsApiV1GuardrailsModelsGet(op.request())).data;
   if(!Array.isArray(ids)||ids.some(id=>!text(id)))throw Error('Guardrail models could not be verified.');
   return [...new Set(ids)].map(id=>({id,label:id,provider:id.split('/')[0]??''}));
  });},
  create(target,request:GuardrailCreateRequest,signal){return run(target,signal,true,async op=>{
   if(context.path)throw new GuardrailWriteError('rejected');
   const created=(await postGuardrailApiV1GuardrailsPost({...op.request(),body:request})).data,item=parseGuardrailDetail(created);
   return records({guardrails:[{...item,label:item.name,enabled:item.available,allowed_models:item.available_models,is_custom:item.source==='custom'}]})[0]!;
  });},
  update(target,id,update,signal){return run(target,signal,true,async op=>{
   if(context.path||!text(id))throw new GuardrailWriteError('rejected');
   const {enabled,...fields}=updatePayload(update);const result=(await updateGuardrailApiV1GuardrailsGuardrailIdPatch({...op.request(),path:{guardrail_id:id},body:{...fields,...(enabled===undefined?{}:{available:enabled})}})).data;
   const row=records({guardrails:[result]})[0];if(row.id!==id)throw Error('Guardrail acknowledgement identity changed.');return row;
  });},
  effective(target,signal){return run(target,signal,false,op=>fetchEffective(op));},
  binding(target,id,enabled,signal){return run(target,signal,true,async op=>{
   const scope=context.path?.scope;if(!scope||!text(id)||enabled!==null&&typeof enabled!=='boolean')throw new GuardrailWriteError('rejected');
   const binding={provider_id:context.provider.provider_id,scope_type:scope.scope_type,scope_id:scope.scope_id,path:context.path!.path,resource_type:'guardrail',resource_id:id} as const;
   if(enabled===null)parseDeleteResult((await deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete({...op.request(),query:{...binding,path:binding.path.map(ref=>ref.scope_type+':'+ref.scope_id)}})).data);
   else parseScopedResourceBinding((await putScopedResourceBindingApiV1AdminScopesResourceBindingsPut({...op.request(),body:{...binding,binding_action:enabled?'add':'remove',binding_document:{enabled}}})).data);
  });},
 };
}
