import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { parseScopePath, parseEffectiveConfig } from "./responses/resources/admin_scopes.ts";
import { AgentFlowError, AuthenticationError, PermissionDeniedError } from "./responses/errors.ts";
import {toRaw} from 'vue';
import type {CostHost,CostRepository} from './cost';
import type {WorkspaceContext} from './workspace-scope';
import {sameRef,usesPooledBudgets,validateContext} from './workspace-scope.ts';
import {getSettingsApiV1SettingsGet,getScopePathApiV1AdminScopesPathGet,getEffectiveConfigApiV1AdminScopesEffectiveConfigGet,postEffectiveConfigApiV1AdminScopesEffectiveConfigPost} from '@es-agentflow/sdk';
import {scopedCoreSession} from './scoped-core-session.ts';
import type {WorkspaceSession} from './core-session.ts';
import {scopedHeaders,validateScopePath} from './scoped-sdk.ts';
import {costAuthorityKey,costSessionKey,retireCostSessionOperations} from './cost-operations.ts';
import {costContextKey,parseCostHost} from './cost.ts';
import {costSdkServerIdentity} from './cost-sdk-data.ts';
import {createSdkCostOwnerRepository} from './sdk-cost-owner-repository.ts';
import {CostMutationError} from './cost-mutations.ts';
import type {CostSdkOperation,CostSdkRun} from './sdk-cost-owner-repository';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';

type Identity={key:string;tenantId:string;userId:string|null;epoch:number};
type Snapshot=CostSdkOperation&{base:WorkspaceSession;fetcher:typeof fetch;transportFetch:typeof fetch;allowAuthorityCache:boolean;authKey:string;hint:string|null;tenant:string|null;readonly wrote:boolean};
const epochs=new WeakMap<object,Map<string,number>>(),retired=new WeakSet<object>();
export function retireSdkCostSession(client:object){retired.add(client);retireCostSessionOperations(costSessionKey(client));}

export interface SdkCostOptions {client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;clock?:()=>string;authorityCache?:SessionAuthorityCache}

function tokenHint(headers:Headers):string|null{
 try{
  const token=headers.get('authorization')?.match(/^Bearer (\S+)$/i)?.[1],part=token?.split('.')[1];if(!part)return null;
  const encoded=part.replaceAll('-','+').replaceAll('_','/'),bytes=Uint8Array.from(atob(encoded+'='.repeat((4-encoded.length%4)%4)),value=>value.charCodeAt(0));
  const raw=JSON.parse(new TextDecoder().decode(bytes));
  if(typeof raw.iss!=='string'||!raw.iss||typeof raw.sub!=='string'||!raw.sub||raw.org_id!=null&&typeof raw.org_id!=='string')return null;
  return JSON.stringify([raw.iss,raw.sub,raw.org_id??null]);
 }catch{return null;}
}

export function createSdkCostRepository(options:SdkCostOptions):CostRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});if(context.path)context.path=validateContext(context.provider,context.path);
 const session=options.session??options.client,contextKey=costContextKey(context),sessionKey=costSessionKey(session),selectedTenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),key=JSON.stringify(['sdk-cost',sessionKey,selectedTenant,contextKey]);
 const clock=options.clock??(()=>new Date().toISOString()),fetcher=options.fetch??fetch;
 const knownHosts=new WeakMap<CostHost,Identity>(),bound=new Map<string,CostRepository>(),listeners=new Set<(host:CostHost)=>void>();
 type SettingsFlight={controller:AbortController;consumers:Set<symbol>;promise:Promise<Identity>;settled:boolean};
 const settingsFlights=new Map<string,SettingsFlight>();
 const warmFlight=createWarmFlight<CostHost>();
 let hostGeneration=0,currentHost:CostHost|null=null;
 function ended(){return retired.has(session)||retired.has(options.client);}
 function ensureActive(signal:AbortSignal){signal.throwIfAborted();if(ended()){warmFlight.cancel();throw new AuthenticationError('The Cost session ended. Sign in again.',{status_code:401});}}
 async function snapshot(signal:AbortSignal,canWrite?:()=>boolean,allowAuthorityCache=false):Promise<Snapshot>{
  ensureActive(signal);const headers=new Headers(await options.client.auth.headers());ensureActive(signal);
  if(!hasSessionAuthorization(options.client, headers))throw new AuthenticationError('An authenticated Cost session is required.',{status_code:401});
  const fixed=Object.fromEntries(headers),extra_headers={...options.client.transport.extra_headers},tenant=new Headers(extra_headers).get('x-agentflow-tenant'),responses=new Map<string,unknown>();let wrote=false;
  if(tenant!==null&&(!tenant.trim()||tenant!==tenant.trim()))throw new PermissionDeniedError('The selected Cost tenant could not be verified.',{status_code:403,code:'cost_tenant_mismatch'});
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(fetcher,()=>allowAuthorityCache):fetcher;
  const capture:typeof fetch=async(input,init)=>{
   ensureActive(signal);const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),start=url.pathname.indexOf('/api/v1/'),method=(init?.method??'GET').toUpperCase();
   if(['PUT','PATCH','DELETE'].includes(method)){
    if(canWrite&&!canWrite())throw new PermissionDeniedError('The Cost workspace changed before the update was sent. Reload before saving.',{status_code:403,code:'cost_owner_changed'});
    wrote=true;
   }
   const response=await transportFetch(input,init);if(response.ok&&start>=0)responses.set(method+' '+url.pathname.slice(start),await response.clone().json());return response;
  };
  const base:WorkspaceSession={endpoint:options.client.endpoint,transport:{timeout:options.client.transport.timeout,extra_headers},auth:{headers:async()=>fixed,refresh:async()=>{throw new AuthenticationError('Cost authentication changed. Reload before another request.',{status_code:401});}}};
  const request=scopedCoreSession(base,context.path,capture)(signal);
  const normalizeHeaders=(entries:Record<string,string>)=>Object.entries(entries).filter(([name])=>!name.toLowerCase().startsWith('x-agentflow-scope-')).map(([name,value])=>[name.toLowerCase(),value] as const).sort((a,b)=>a[0].localeCompare(b[0]));
  const authKey=JSON.stringify([options.client.endpoint,normalizeHeaders(fixed),normalizeHeaders(extra_headers)]);
  return {base,request,headers:new Headers(scopedHeaders(extra_headers,context.path)),fetcher:capture,transportFetch,allowAuthorityCache,authKey,tenant,hint:tokenHint(headers),get wrote(){return wrote;},response(method,path){const id=method.toUpperCase()+' '+path;if(!responses.has(id))throw new Error('The Cost response could not be verified.');return responses.get(id);}};
 }
 async function identify(operation:Snapshot,signal:AbortSignal):Promise<Identity>{
  ensureActive(signal);
  const flightKey=JSON.stringify([operation.authKey,operation.allowAuthorityCache]);
  let flight=settingsFlights.get(flightKey);
  if(!flight||flight.controller.signal.aborted){
   const controller=new AbortController();
   const created:SettingsFlight={controller,consumers:new Set(),settled:false,promise:null!};
   created.promise=(async()=>{
    let rawSettings:unknown;
    const captureSettings:typeof fetch=async(input,init)=>{
     ensureActive(controller.signal);
     const response=await operation.transportFetch(input,init);
     if(response.ok)rawSettings=await response.clone().json();
     return response;
    };
    const settingsRequest=scopedCoreSession(operation.base,context.path,captureSettings)(controller.signal);
    await getSettingsApiV1SettingsGet(settingsRequest());
    ensureActive(controller.signal);
    const facts=costSdkServerIdentity(rawSettings);
    if(operation.tenant!==null&&facts.tenantId!==operation.tenant)throw new PermissionDeniedError('The returned Cost tenant did not match the selected tenant.',{status_code:403,code:'cost_tenant_mismatch'});
    if(facts.userId===null&&operation.hint===null)throw new AuthenticationError('The Cost principal could not be verified.',{status_code:401});
    const identityKey=JSON.stringify([facts.tenantId,facts.userId,operation.hint]);let clientEpochs=epochs.get(session);if(!clientEpochs){clientEpochs=new Map();epochs.set(session,clientEpochs);}let epoch=clientEpochs.get(identityKey);if(!epoch){epoch=clientEpochs.size+1;clientEpochs.set(identityKey,epoch);}
    return {key:identityKey,...facts,epoch};
   })().finally(()=>{created.settled=true;if(settingsFlights.get(flightKey)===created)settingsFlights.delete(flightKey);});
   settingsFlights.set(flightKey,created);
   flight=created;
  }
  const activeFlight=flight,consumer=Symbol();
  activeFlight.consumers.add(consumer);
  return new Promise<Identity>((resolve,reject)=>{
   function cleanup(){
    signal.removeEventListener('abort',onAbort);
    activeFlight.consumers.delete(consumer);
    if(!activeFlight.settled&&!activeFlight.consumers.size)activeFlight.controller.abort();
   }
   function onAbort(){cleanup();reject(signal.reason??new DOMException('Aborted','AbortError'));}
   signal.addEventListener('abort',onAbort,{once:true});
   activeFlight.promise.then(
    value=>{cleanup();try{ensureActive(signal);resolve(value);}catch(err){reject(err);}},
    reason=>{cleanup();try{ensureActive(signal);}catch(err){reject(err);return;}reject(reason);},
   );
  });
 }
 async function authorize(operation:Snapshot,signal:AbortSignal):Promise<boolean>{
  const directory=createSessionScopeDirectory(options.client, operation.base,operation.fetcher);
  const request=scopedCoreSession(operation.base,null,operation.fetcher)(signal);
  const provider_id=context.provider.provider_id;
  const query=context.path ? {provider_id,scope_type:context.path.scope.scope_type,scope_id:context.path.scope.scope_id} : null;
  const [providersResult,pathResult,effectiveResult]=await Promise.allSettled([
   directory.providers(signal),
   query?getScopePathApiV1AdminScopesPathGet({...request(),query}).then(result=>parseScopePath(result.data)):Promise.resolve(null),
   (query?getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...request(),query}):postEffectiveConfigApiV1AdminScopesEffectiveConfigPost({...request(),body:{provider_id,path:[]}})).then(result=>parseEffectiveConfig(result.data)),
  ]);
  if(providersResult.status==='rejected'){
   const reason=providersResult.reason;
   if(reason instanceof AgentFlowError&&reason.status_code===403)return false;
   throw reason;
  }
  const provider=providersResult.value.find(row=>row.provider_id===context.provider.provider_id);if(!provider)throw new Error('The Cost provider is no longer available.');
  if(pathResult.status==='rejected')throw pathResult.reason;
  if(effectiveResult.status==='rejected')throw effectiveResult.reason;
  const resolvedPath=context.path?validateContext(provider,validateScopePath(pathResult.value!,provider.provider_id,context.path.scope)):null;
  const expectedPath=resolvedPath?.path??[];
  const effective=effectiveResult.value;
  if(effective.provider_id!==provider.provider_id||effective.path.length!==expectedPath.length||effective.path.some((ref,index)=>!sameRef(ref,expectedPath[index]!)))throw new Error('The effective workspace context did not match the selection.');
  ensureActive(signal);
  if(costContextKey({provider,path:resolvedPath})!==contextKey)throw new Error('The accepted Cost ancestry changed.');return true;
 }
 function hostFor(identity:Identity|null,state:CostHost['state'],canManageTenant:boolean|null):CostHost{
  const pooledBudgets=usesPooledBudgets(context.provider),presentation=context.path||pooledBudgets?'scoped':'package';
  const root=pooledBudgets&&(!context.path||context.path.scope.scope_type==='product');
  const target=root&&identity?{provider:context.provider.provider_id,subject_type:'tenant',subject_id:identity.tenantId}:context.path?{provider:context.path.scope.provider,subject_type:context.path.scope.scope_type,subject_id:context.path.scope.scope_id}:null;
  const ready=state==='ready'&&canManageTenant===true,capabilities=ready?['summary','budget']:[];
  if(ready){if(presentation==='package')capabilities.push('enforcement','userDetail','userBudget','setTenantCap','setUserCap');else{capabilities.push('reporting');if(target?.subject_type==='tenant')capabilities.push('setTenantCap');else capabilities.push('policy','setScopedCap');if(pooledBudgets&&target?.subject_type==='tenant')capabilities.push('template','setTemplate');if(pooledBudgets&&['hq_pool','account'].includes(target?.subject_type??''))capabilities.push('setPartition');if(!pooledBudgets)capabilities.push('userBudget','setUserCap');}}
  const host=parseCostHost({enabled:true,state,canManageTenant,canManageBudget:ready,target,presentation,pooledBudgets,clock:clock(),tenantId:identity?.tenantId??'',authEpoch:identity?.epoch??0,capabilities});
  if(identity)knownHosts.set(host,identity);return host;
 }
 function publish(host:CostHost){if(host.state!=='ready'||host.canManageTenant!==true)warmFlight.cancel();currentHost=host;for(const listener of listeners)listener(host);}
 async function readHost(signal:AbortSignal,allowAuthorityCache=false):Promise<CostHost>{
  if(!allowAuthorityCache)warmFlight.cancel();
  const generation=++hostGeneration;let identity:Identity|null=null,next:CostHost;
  try{
   const operation=await snapshot(signal,undefined,allowAuthorityCache);
   const [identityResult,adminResult]=await Promise.allSettled([identify(operation,signal),authorize(operation,signal)]);
   if(identityResult.status==='rejected')throw identityResult.reason;
   identity=identityResult.value;
   if(adminResult.status==='rejected')throw adminResult.reason;
   next=hostFor(identity,'ready',adminResult.value);
  }
  catch(reason){if(signal.aborted)throw reason;next=hostFor(identity,'verification-error',null);}
  if(generation===hostGeneration)currentHost=next;return next;
 }
 function forHost(host:CostHost):CostRepository{
  const identity=knownHosts.get(host);if(!identity||host.state!=='ready'||host.canManageTenant!==true)return repository;
  const authority=costAuthorityKey(host),fingerprint=JSON.stringify([authority,host.enabled,host.canManageTenant,host.canManageBudget,[...host.capabilities].sort()]);
  let accepted=bound.get(fingerprint);if(accepted)return accepted;
  const run:CostSdkRun=async(signal,work)=>{
   const generation=hostGeneration,relevant=()=>generation===hostGeneration&&currentHost!==null&&costAuthorityKey(currentHost)===authority;
   let operation:Snapshot|null=null;
   try{
    operation=await snapshot(signal,()=>currentHost!==null&&costAuthorityKey(currentHost)===authority&&currentHost.state==='ready'&&currentHost.canManageTenant===true&&currentHost.canManageBudget!==false);const actual=await identify(operation,signal);
    if(actual.key!==identity.key){if(relevant())publish(hostFor(actual,'verification-error',null));throw new PermissionDeniedError('Cost request belongs to another authenticated owner.',{status_code:403,code:'cost_owner_changed'});}
    const result=await work(operation);signal.throwIfAborted();if(ended()){if(operation.wrote)throw new CostMutationError('unknown','The Cost session ended before saved settings could be confirmed.');throw new AuthenticationError('The Cost session ended.',{status_code:401});}return result;
   }catch(reason){
    if(!signal.aborted&&relevant()&&reason instanceof AgentFlowError&&reason.code!=='cost_owner_changed'&&[401,403].includes(reason.status_code??0)){
     if(reason.status_code===401||reason.code==='cost_tenant_mismatch')publish(hostFor(identity,'verification-error',null));
     else if(operation){try{if(!await authorize(operation,signal)&&relevant())publish(hostFor(identity,'ready',false));}catch{if(!signal.aborted&&relevant())publish(hostFor(identity,'verification-error',null));}}
    }
    throw reason;
   }
  };
  accepted=createSdkCostOwnerRepository({context,host,sessionKey,run,readHost:async signal=>{const generation=hostGeneration,current=currentHost,next=await readHost(signal);if(generation+1===hostGeneration&&current&&costAuthorityKey(current)===authority&&(costAuthorityKey(next)!==authority||next.state!=='ready'||next.canManageTenant!==true))publish(next);return next;}});
  bound.set(fingerprint,accepted);return accepted;
 }
 const unavailable=async()=>{throw new Error('Verify the Cost workspace before reading or saving settings.');};
 const repository:CostRepository={mode:'live',key,sessionKey,host:signal=>readHost(signal,false),
  hostInitial(signal){
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
   return readHost(signal,true);
  },
  warmUp(){
   if(ended()||currentHost?.state==='ready')return;
   warmFlight.start(s=>readHost(s,true));
  },
  retire(){
   warmFlight.cancel();
   listeners.clear();
  },
  forHost,
  cachedHost(){
   if(ended()||!currentHost||currentHost.state!=='ready'||currentHost.canManageTenant!==true)return null;
   const identity=knownHosts.get(currentHost);
   if(!identity)return null;
   const copy=structuredClone(currentHost);
   knownHosts.set(copy,identity);
   return copy;
  },
  subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},summary:unavailable,budget:unavailable,enforcement:unavailable,reporting:unavailable,policy:unavailable,template:unavailable,setTemplate:unavailable,setPartition:unavailable,userDetail:unavailable,setCap:unavailable,userBudget:unavailable,setUserCap:unavailable};
 return repository;
}
