import {
  createMentionTypeApiV1MentionTypesPost, deleteMentionTypeApiV1MentionTypesMentionTypeIdDelete,
  getMentionTypeDetailApiV1MentionTypesMentionTypeIdGet, getSettingsApiV1SettingsGet,
  listMentionTypeCatalogApiV1MentionTypesGet, listMentionTypeProvidersApiV1MentionTypesProvidersGet,
  searchMentionTypeOptionsApiV1MentionTypesMentionTypeIdSearchGet, updateMentionTypeApiV1MentionTypesMentionTypeIdPatch,
} from '@es-agentflow/sdk';
import type { WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import {jsonObject} from './json-values.ts';
import { parseMentionTypeProvider, parseMentionOption, parseMentionTypeSummary, parseMentionTypeDetail } from "./responses/mentions.ts";
import { AuthenticationError, AgentFlowError } from "./responses/errors.ts";
import {toRaw} from 'vue';
import {readScopeSelection,sameRef,validateContext,type WorkspaceContext} from './workspace-scope.ts';
import {validateScopePath} from './scoped-sdk.ts';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';
import {mentionsContextKey,parseMentionTypes,parseMentionDetail,parseMentionProviders,parseMentionSearchOptions,
 MentionSaveRejected,MentionAvailabilityRejected,MentionDeleteRejected,MentionCreateRejected,
 type MentionsRepository,type MentionsHost,type MentionUpdateInput} from './mentions-repository.ts';

export interface SdkMentionsOptions {client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;authorityCache?:SessionAuthorityCache}
export interface SdkMentionsRepository extends MentionsRepository {readonly mode:'sdk';retire():void}
const retired=new WeakSet<object>();let serial=0;
export function retireSdkMentionsSession(session:object){retired.add(session);}
const object=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim())&&value===value.trim();
const configs=['source_config','display_config','drawer_config','hover_config','enrichment_config','ref_config'];
function wireRecord(value:unknown,complete=false){
 const item=complete?parseMentionTypeDetail(value):parseMentionTypeSummary(value);
 return {...item,key:item.name,is_enabled:item.available,locked:!item.editable,is_system:item.source==='system'};
}
function principalHint(headers:Headers){try{const token=headers.get('authorization')?.split(' ')[1]?.split('.')[1];if(!token)return null;const base=token.replaceAll('-','+').replaceAll('_','/'),value=JSON.parse(atob(base+'='.repeat((4-base.length%4)%4)));return object(value)&&text(value.iss)&&text(value.sub)?JSON.stringify([value.iss,value.sub,value.org_id??null]):null;}catch{return null;}}
function fields(value:MentionUpdateInput){
 const keys=['label','description','trigger','icon','icon_color','provider_key',...configs.filter(key=>key!=='ref_config')];
 if(!object(value)||Object.keys(value).some(key=>!keys.includes(key))||!text(value.label)||typeof value.description!=='string'||!['@','#','/'].includes(value.trigger)||!text(value.provider_key)||typeof value.icon!=='string'||typeof value.icon_color!=='string'||configs.filter(key=>key!=='ref_config').some(key=>!object(value[key])))throw Error('Invalid mention fields.');
 return {...value,source_config:jsonObject(value.source_config),display_config:jsonObject(value.display_config),drawer_config:jsonObject(value.drawer_config),hover_config:jsonObject(value.hover_config),enrichment_config:jsonObject(value.enrichment_config)};
}

export function createSdkMentionsRepository(options:SdkMentionsOptions):SdkMentionsRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});
 if(context.path)context.path=validateContext(context.provider,context.path);
 const targetKey=mentionsContextKey(context),contextKey=JSON.stringify(['sdk-mentions',++serial,targetKey]),session=options.session??options.client;
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),listeners=new Set<(host:MentionsHost)=>void>(),receipts=new Map<string,{key:string;id:string}>(),creationAttempts=new Set<string>();
 let live=true,identity:string|null=null,epoch=0,cacheVersion=0,sequence=0,observed=0,current:MentionsHost|null=null;
 let cachedList:{epoch:number;cacheVersion:number;identity:string;rows:ReturnType<typeof parseMentionTypes>}|null=null;
 let cachedProviders:{epoch:number;cacheVersion:number;identity:string;providers:ReturnType<typeof parseMentionProviders>}|null=null;
 const warmFlight=createWarmFlight<{host:MentionsHost;records?:ReturnType<typeof parseMentionTypes>;providers?:ReturnType<typeof parseMentionProviders>;listError?:unknown;providersError?:unknown}>();
 function clearCaches(){cacheVersion++;cachedList=null;cachedProviders=null;}
 function isEnded(){return !live||retired.has(session)||retired.has(options.client);}
 function active(signal:AbortSignal){signal.throwIfAborted();if(isEnded())throw new AuthenticationError('The Mentions session ended.',{status_code:401});}
 function publish(host:MentionsHost,order:number){
  if(order<observed){if(JSON.stringify(host)!==JSON.stringify(current))throw Error('Mention access verification was superseded.');return;}
  observed=order;if(host.state!=='ready')clearCaches();if(JSON.stringify(host)!==JSON.stringify(current)){epoch++;clearCaches();current=host;for(const listener of listeners)listener(structuredClone(host));}
 }
 function revoke(order:number,authentication=false){warmFlight.cancel();clearCaches();publish({state:authentication?'verification-error':'ready',canManageTenant:authentication?null:false,canUpdate:false,canSearch:!authentication,canSetEnabled:false,canDelete:false,canCreate:false},order);}
 async function operation(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const order=++sequence,fixed=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, fixed))throw new AuthenticationError('Sign in to open Mentions.',{status_code:401});
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenant)throw Error('The Mentions tenant changed.');
  const raw=new Map<string,unknown>();let attempted=false,acknowledged=false,rejected=false,allowed:(()=>boolean)|null=null;
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(options.fetch??fetch,()=>allowAuthorityCache):(options.fetch??fetch);
  const capture:typeof fetch=async(input,init)=>{
   active(signal);const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=(init?.method??'GET').toUpperCase(),mutation=!['GET','HEAD'].includes(method)&&!(method==='POST'&&path==='/api/v1/admin/scopes/effective-config');
   if(mutation){if(!allowed?.()||new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant')!==tenant)throw Error('Mention authority changed before dispatch.');attempted=true;}
   const response=await transportFetch(input,{...init,signal:AbortSignal.any([signal,...(init?.signal?[init.signal]:[])])});
   if(mutation){acknowledged ||= response.ok;rejected ||= response.status>=400&&response.status<500&&response.status!==408||response.status===501;}
   if(response.status===401)revoke(order,true);else if(response.status===403&&(mutation||url.searchParams.get('include_source_config')==='true'))revoke(order);
   if(response.ok&&response.status!==204)raw.set(method+' '+path,await response.clone().json());
   active(signal);return response;
  };
  const session:WorkspaceSession={endpoint:options.client.endpoint,transport:{timeout:options.client.transport.timeout,extra_headers},auth:{headers:async()=>Object.fromEntries(fixed),refresh:async()=>{revoke(order,true);throw new AuthenticationError('The Mentions authentication changed.',{status_code:401});}}};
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
   if(!object(facts)||!object(facts.settings)||!text(facts.tenant_name)||!text(facts.user_id)&&!hint||facts.user_id!==null&&!text(facts.user_id)||tenant!==null&&facts.tenant_name!==tenant)throw Error('Mention identity could not be verified.');
   const owner=JSON.stringify([facts.tenant_name,facts.user_id,hint]);if(identity&&identity!==owner){revoke(order,true);throw Error('The original Mentions actor changed.');}
   let manage=true;
   try{
    if(providersResult.status==='rejected')throw providersResult.reason;
    const provider=providersResult.value.find(value=>value.provider_id===context.provider.provider_id);if(!provider)throw Error('The Mentions provider is unavailable.');
    if(selectionResult.status==='rejected')throw selectionResult.reason;
    const {rawPath,effective}=selectionResult.value;
    const resolvedPath=context.path?validateContext(provider,validateScopePath(rawPath!,provider.provider_id,context.path.scope)):null;
    const expectedPath=resolvedPath?.path??[];
    if(effective.provider_id!==provider.provider_id||effective.path.length!==expectedPath.length||effective.path.some((ref,index)=>!sameRef(ref,expectedPath[index]!)))throw Error('The effective workspace context did not match the selection.');
    if(mentionsContextKey({provider,path:resolvedPath})!==targetKey)throw Error('The authorized Mentions ancestry changed.');
   }
   catch(error){if(error instanceof AgentFlowError&&error.status_code===403)manage=false;else throw error;}
   active(signal);identity??=owner;publish({state:'ready',canManageTenant:manage,canUpdate:manage,canSearch:true,canSetEnabled:manage,canDelete:manage,canCreate:manage},order);return owner;
  }
  return{request,raw,order,authorize,allow(check:()=>boolean){allowed=check;},get definite(){return !attempted||rejected&&!acknowledged;}};
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function run<T>(signal:AbortSignal,write:boolean,work:(op:Operation)=>Promise<T>):Promise<T>{
  const expected=identity,started=epoch;let op:Operation|null=null,authorized=false;
  try{
   if(write&&(!expected||current?.canManageTenant!==true))throw Error('Management permission is required.');
   op=await operation(signal);const owner=await op.authorize();authorized=true;if(expected&&owner!==expected||expected&&started!==epoch)throw Error('Mention authority changed.');
   if(write&&current?.canManageTenant!==true)throw Error('Management permission is required.');const authorizedEpoch=epoch;
   op.allow(()=>live&&!retired.has(session)&&!retired.has(options.client)&&identity===owner&&current?.canManageTenant===true&&epoch===authorizedEpoch);
   const value=await work(op);active(signal);if(identity!==owner||epoch!==authorizedEpoch)throw Error('Mention ownership changed during the request.');return value;
  }catch(error){if(!authorized&&!signal.aborted&&live&&op)revoke(op.order,true);if(write)throw{cause:error,definite:op?.definite!==false};throw error;}
 }
 async function write<T>(signal:AbortSignal,Rejected:new(message:string)=>Error,work:(op:Operation)=>Promise<T>):Promise<T>{warmFlight.cancel();clearCaches();try{return await run(signal,true,work);}catch(error){if(object(error)&&error.definite===true){const failure=new Rejected('The mention change was rejected. Review the saved definition and try again.');failure.cause=error.cause;throw failure;}throw error;}finally{clearCaches();}}
 async function fetchList(op:Operation){
  await listMentionTypeCatalogApiV1MentionTypesGet({...op.request(),query:{include_unavailable:true}});
  const raw=op.raw.get('GET /api/v1/mention-types');
  if(!Array.isArray(raw))throw Error('Invalid mention inventory.');
  return parseMentionTypes(raw.map(value=>wireRecord(value)));
 }
 async function fetchProviders(op:Operation){
  await listMentionTypeProvidersApiV1MentionTypesProvidersGet(op.request());
  const raw=op.raw.get('GET /api/v1/mention-types/providers');
  if(!Array.isArray(raw)||raw.some(value=>!object(value)||typeof value.generic_search_available!=='boolean'||typeof value.generic_hydration_available!=='boolean'||!object(value.config_schema)))throw Error('Mention providers could not be verified.');
  raw.forEach(value=>parseMentionTypeProvider(value));
  return parseMentionProviders(raw);
 }
 async function retrieve(op:Operation,id:string,complete:boolean){
  if(!text(id))throw Error('Invalid mention identity.');parseMentionTypeDetail((await getMentionTypeDetailApiV1MentionTypesMentionTypeIdGet({...op.request(),path:{mention_type_id:id}})).data);const raw=wireRecord(op.raw.get('GET /api/v1/mention-types/'+encodeURIComponent(id)),complete);return parseMentionDetail(raw,id);
 }
 async function target(op:Operation,value:{id:string;key:string;operationId:string},editable:boolean){
  if(!text(value.operationId)||!text(value.key))throw Error('Invalid mention operation.');const saved=await retrieve(op,value.id,editable);if(saved.key!==value.key||editable&&saved.locked)throw Error('The saved mention target changed or is locked.');return saved;
 }
 async function executeHostAndSnapshot(signal:AbortSignal){
  let op:Operation|null=null,authorized=false;
  try{
   op=await operation(signal,true);const owner=await op.authorize();authorized=true;
   const host=structuredClone(current!);
   if(host.state!=='ready')return{host};
   const authorizedEpoch=epoch,startedCacheVersion=cacheVersion;
   const [listResult,providersResult]=await Promise.allSettled([fetchList(op),fetchProviders(op)]);
   active(signal);
   if(identity!==owner||epoch!==authorizedEpoch)throw Error('Mention ownership changed during the request.');
   const records=listResult.status==='fulfilled'?listResult.value:undefined;
   const providers=providersResult.status==='fulfilled'?providersResult.value:undefined;
   if(cacheVersion===startedCacheVersion){
    if(records!==undefined)cachedList={epoch,cacheVersion:startedCacheVersion,identity:owner,rows:structuredClone(records)};
    if(providers!==undefined)cachedProviders={epoch,cacheVersion:startedCacheVersion,identity:owner,providers:structuredClone(providers)};
   }
   return{
    host:structuredClone(current!),
    ...(records!==undefined?{records}:{}),
    ...(providers!==undefined?{providers}:{}),
    ...(listResult.status==='rejected'?{listError:listResult.reason}:{}),
    ...(providersResult.status==='rejected'?{providersError:providersResult.reason}:{}),
   };
  }catch{if(!authorized&&op&&!signal.aborted&&live)revoke(op.order,true);throw Error('Couldn’t verify Mentions access.');}
 }
 return{mode:'sdk',contextKey,retire(){live=false;warmFlight.cancel();epoch++;clearCaches();listeners.clear();},subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  cachedHost(){if(isEnded()||!identity||current?.state!=='ready')return null;return structuredClone(current);},
  cachedSnapshot(){if(isEnded()||!identity||current?.state!=='ready'||!cachedList||!cachedProviders||cachedList.epoch!==epoch||cachedList.cacheVersion!==cacheVersion||cachedList.identity!==identity||cachedProviders.epoch!==epoch||cachedProviders.cacheVersion!==cacheVersion||cachedProviders.identity!==identity)return null;return{records:structuredClone(cachedList.rows),providers:structuredClone(cachedProviders.providers)};},
  async host(signal){warmFlight.cancel();let op:Operation|null=null;try{op=await operation(signal,false);await op.authorize();return structuredClone(current!);}catch{if(op&&!signal.aborted&&live)revoke(op.order,true);throw Error('Couldn’t verify Mentions access.');}},
  hostAndSnapshot(signal){
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
   return executeHostAndSnapshot(signal);
  },
  warmUp(){
   if(isEnded()||cachedList&&cachedProviders&&current?.state==='ready')return;
   warmFlight.start(s=>executeHostAndSnapshot(s));
  },
  list:(options,signal)=>{
   let startedEpoch=0,startedCacheVersion=0,startedOwner:string|null=null;
   return run(signal,false,async op=>{if(options.enabledOnly!==false)throw Error('A complete mention inventory is required.');startedEpoch=epoch;startedCacheVersion=cacheVersion;startedOwner=identity;return fetchList(op);}).then(rows=>{
    if(!isEnded()&&startedOwner&&identity===startedOwner&&epoch===startedEpoch&&cacheVersion===startedCacheVersion&&current?.state==='ready'){
     cachedList={epoch:startedEpoch,cacheVersion:startedCacheVersion,identity:startedOwner,rows:structuredClone(rows)};
    }
    return rows;
   });
  },
  providers:signal=>{
   let startedEpoch=0,startedCacheVersion=0,startedOwner:string|null=null;
   return run(signal,false,async op=>{startedEpoch=epoch;startedCacheVersion=cacheVersion;startedOwner=identity;return fetchProviders(op);}).then(rows=>{
    if(!isEnded()&&startedOwner&&identity===startedOwner&&epoch===startedEpoch&&cacheVersion===startedCacheVersion&&current?.state==='ready'){
     cachedProviders={epoch:startedEpoch,cacheVersion:startedCacheVersion,identity:startedOwner,providers:structuredClone(rows)};
    }
    return rows;
   });
  },
  retrieve:(id,options,signal)=>run(signal,false,op=>retrieve(op,id,options.includeSourceConfig&&current?.canManageTenant===true)),
  search:(id,query,options,signal)=>run(signal,false,async op=>{if(options.limit!==5)throw Error('Invalid mention search limit.');if(typeof query!=='string'||query.length>256)throw Error('Invalid mention search query.');const result=await searchMentionTypeOptionsApiV1MentionTypesMentionTypeIdSearchGet({...op.request(),path:{mention_type_id:id},query:{q:query,limit:5}});result.data.forEach(value=>parseMentionOption(value));return parseMentionSearchOptions(op.raw.get('GET /api/v1/mention-types/'+encodeURIComponent(id)+'/search'));}),
  update:(value,input,signal)=>write(signal,MentionSaveRejected,async op=>{const payload=fields(input);await target(op,value,true);parseMentionTypeDetail((await updateMentionTypeApiV1MentionTypesMentionTypeIdPatch({...op.request(),path:{mention_type_id:value.id},body:payload})).data);const record=parseMentionDetail(wireRecord(op.raw.get('PATCH /api/v1/mention-types/'+encodeURIComponent(value.id)),true),value.id);if(record.key!==value.key)throw Error('Wrong saved mention key.');return{outcome:'accepted',record};}),
  setEnabled:(value,enabled,signal)=>write(signal,MentionAvailabilityRejected,async op=>{if(typeof enabled!=='boolean')throw Error('Invalid availability.');await target(op,value,false);parseMentionTypeDetail((await updateMentionTypeApiV1MentionTypesMentionTypeIdPatch({...op.request(),path:{mention_type_id:value.id},body:{available:enabled}})).data);}),
  delete:(value,signal)=>write(signal,MentionDeleteRejected,async op=>{const saved=await target(op,value,true);if(saved.isSystem)throw Error('System mentions cannot be deleted.');await deleteMentionTypeApiV1MentionTypesMentionTypeIdDelete({...op.request(),path:{mention_type_id:value.id}});}),
  create:async(value,input,signal)=>{
   if(creationAttempts.has(value.operationId))throw Error('The original creation needs an independent check.');
   return write(signal,MentionCreateRejected,async op=>{
   const {key,is_enabled,...rest}=input,payload=fields(rest);if(!text(value.operationId)||!text(key)||! /^[a-z][a-z0-9_]*$/.test(key)||is_enabled!==true||payload.provider_key!=='static'||receipts.has(value.operationId))throw Error('Invalid manual mention creation.');
   creationAttempts.add(value.operationId);
   try{parseMentionTypeDetail((await createMentionTypeApiV1MentionTypesPost({...op.request(),body:{name:key,...payload}})).data);}finally{const raw=op.raw.get('POST /api/v1/mention-types');if(object(raw)&&text(raw.id)&&raw.name===key)receipts.set(value.operationId,{id:raw.id,key});}
   const saved=wireRecord(op.raw.get('POST /api/v1/mention-types'),true);if(saved.key!==key||saved.provider_key!=='static')throw Error('Wrong created mention identity.');return{id:String(saved.id)};
   });
  },
  creationOutcome:(value,signal)=>run(signal,false,async()=>{const receipt=receipts.get(value.operationId);return receipt?.key===value.key?{status:'created',id:receipt.id}:{status:'unconfirmed'};}),
 };
}
