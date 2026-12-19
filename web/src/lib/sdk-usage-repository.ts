import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { readFailure, retryRead } from './read-recovery.ts';
import { parseToolSummary } from "./responses/tools.ts";
import { parseScopePath, parseEffectiveConfig } from "./responses/resources/admin_scopes.ts";
import { AgentFlowError, AuthenticationError, PermissionDeniedError } from "./responses/errors.ts";
import{toRaw}from'vue';
import {
 getUsageMetricsApiV1AdminUsageMetricsGet,getUsageMetricsComparisonApiV1AdminUsageMetricsComparisonGet,
 listCatalogToolsApiV1ToolsGet,getSettingsApiV1SettingsGet,getScopePathApiV1AdminScopesPathGet,
 getEffectiveConfigApiV1AdminScopesEffectiveConfigGet,postEffectiveConfigApiV1AdminScopesEffectiveConfigPost,
} from '@es-agentflow/sdk';
import type {WorkspaceSession} from './core-session.ts';
import {scopedCoreSession} from './scoped-core-session.ts';
import{validateScopePath}from'./scoped-sdk.ts';
import{sameRef,usesPooledBudgets,validateContext,type WorkspaceContext}from'./workspace-scope.ts';
import{createUsageCache}from'./usage-lifecycle.ts';
import{parseUsageComparison,parseUsageMetrics,type UsageHost,type UsageMetrics,type UsageRange,type UsageRepository}from'./usage.ts';
import{usageTools,type UsageTool}from'./usage-tables.ts';
import type{SessionAuthorityCache}from'./session-authority-cache.ts';
import{createWarmFlight}from'./in-flight-warmup.ts';
const retired=new WeakSet<object>(),sessions=new WeakMap<object,string>();let serial=0;
export function retireSdkUsageSession(session:object){retired.add(session);}
function contextKey(context:WorkspaceContext){return JSON.stringify([context.provider.provider_id,context.path?.path??[]]);}
function object(value:unknown):Record<string,unknown>{if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('Usage server identity is invalid.');return value as Record<string,unknown>;}
function principalHint(headers:Headers){try{const payload=headers.get('authorization')?.split(' ')[1]?.split('.')[1];if(!payload)return null;const base=payload.replaceAll('-','+').replaceAll('_','/'),raw=object(JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(base+'='.repeat((4-base.length%4)%4)),c=>c.charCodeAt(0)))));return typeof raw.iss==='string'&&raw.iss&&typeof raw.sub==='string'&&raw.sub?JSON.stringify([raw.iss,raw.sub,raw.org_id??null]):null;}catch{return null;}}
function sessionExpired(reason:unknown){
 if(readFailure(reason).status===401)return true;
 const code=reason instanceof Error&&'error' in reason?reason.error:null;
 return code==='login_required'||code==='interaction_required'||code==='missing_refresh_token'||code==='invalid_grant';
}
export function createSdkUsageRepository(options:{client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;clock?:()=>number;authorityCache?:SessionAuthorityCache}):UsageRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});if(context.path)context.path=validateContext(context.provider,context.path);
 const session=options.session??options.client;let sessionKey=sessions.get(session);if(!sessionKey){sessionKey='usage-session-'+ ++serial;sessions.set(session,sessionKey);}
 const selected=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),ownerContext=contextKey(context),key=JSON.stringify([sessionKey,selected,ownerContext]),cache=createUsageCache(key,options.clock),listeners=new Set<(host:UsageHost)=>void>(),fetcher=options.fetch??fetch;
 let current:UsageHost|null=null,revision=0,hostGeneration=0,alive=true;
 const latestMetrics=new Map<UsageRange,{revision:number;identityKey:string;value:UsageMetrics}>();
 let latestTools:{revision:number;identityKey:string;value:UsageTool[]}|null=null;
 const warmFlight=createWarmFlight<{host:UsageHost;metrics?:UsageMetrics;tools?:UsageTool[];metricsError?:unknown}>();
 const presentation=context.path||usesPooledBudgets(context.provider)?'scoped':'package';
 function clearSnapshots(){latestMetrics.clear();latestTools=null;}
 function isEnded(){return !alive||retired.has(session)||retired.has(options.client);}
 function active(signal:AbortSignal){signal.throwIfAborted();if(isEnded()){warmFlight.cancel();cache.clear();clearSnapshots();throw new AuthenticationError('The Usage session ended.',{status_code:401});}}
 function host(identityKey:string|undefined,state:UsageHost['state'],admin:boolean|null,metricsAvailable=true):UsageHost{return{enabled:true,state,canManageTenant:admin,presentation,identityKey,metricsAvailable};}
 function accept(value:UsageHost,publish=false){const changedIdentity=current!==null&&current.identityKey!==undefined&&current.identityKey!==value.identityKey;const unusable=value.state!=='ready'||value.canManageTenant!==true||value.metricsAvailable===false;if(current?.identityKey!==value.identityKey||unusable){if(publish||changedIdentity||unusable)warmFlight.cancel();revision++;clearSnapshots();}current=value;cache.accept(value);if(publish)for(const listener of listeners)listener(value);return value;}
 async function snapshot(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);if(!hasSessionAuthorization(options.client, headers))throw new AuthenticationError('Sign in to view Usage.',{status_code:401});
  const fixed=Object.fromEntries(headers),extra_headers={...options.client.transport.extra_headers},tenant=new Headers(extra_headers).get('x-agentflow-tenant');
  if(tenant!==selected||tenant!==null&&(!tenant.trim()||tenant!==tenant.trim()))throw new PermissionDeniedError('The Usage tenant changed.',{status_code:403});
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(fetcher,()=>allowAuthorityCache):fetcher;
  const boundSession:WorkspaceSession = {endpoint:options.client.endpoint,transport:{extra_headers,timeout:options.client.transport.timeout},
   auth:{headers:async()=>fixed,refresh:async()=>{throw new AuthenticationError('Usage authentication changed.',{status_code:401});}}};
  const send:typeof fetch=async(input,init)=>{active(init?.signal??signal);return transportFetch(input,init);};
  const scoped=scopedCoreSession(boundSession,context.path,send),tenantScoped=scopedCoreSession(boundSession,null,send);
  function bindClient(boundSignal:AbortSignal){
   return {request:scoped(boundSignal),tenantRequest:tenantScoped(boundSignal),session:boundSession,capture:send};
  }
  const bound=bindClient(signal);
  return{...bound,hint:principalHint(headers),withSignal:bindClient};
 }
 type Operation=Awaited<ReturnType<typeof snapshot>>;
 async function verify(operation:Operation,signal:AbortSignal){
  const directory=createSessionScopeDirectory(options.client, operation.session,operation.capture);
  const provider_id=context.provider.provider_id;
  const query=context.path ? {provider_id,scope_type:context.path.scope.scope_type,scope_id:context.path.scope.scope_id} : null;
  const [settingsResult,providersResult,pathResult,effectiveResult]=await Promise.allSettled([
   getSettingsApiV1SettingsGet(operation.request()),
   directory.providers(signal),
   query?getScopePathApiV1AdminScopesPathGet({...operation.tenantRequest(),query}).then(result=>parseScopePath(result.data)):Promise.resolve(null),
   (query?getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...operation.tenantRequest(),query}):
    postEffectiveConfigApiV1AdminScopesEffectiveConfigPost({...operation.tenantRequest(),body:{provider_id,path:[]}})).then(result=>parseEffectiveConfig(result.data)),
  ]);
  active(signal);
  if(settingsResult.status==='rejected')throw settingsResult.reason;
  const facts=object(settingsResult.value.data);
  if(typeof facts.tenant_name!=='string'||!facts.tenant_name||facts.user_id!==null&&typeof facts.user_id!=='string'||!facts.user_id&&!operation.hint)throw new Error('Usage identity could not be verified.');
  if(selected!==null&&facts.tenant_name!==selected)throw new PermissionDeniedError('The returned Usage tenant changed.',{status_code:403});
  const identityKey=JSON.stringify([key,facts.tenant_name,facts.user_id,operation.hint]);
  if(providersResult.status==='rejected'){
   const reason=providersResult.reason;
   if(reason instanceof AgentFlowError&&reason.status_code===403)return host(identityKey,'ready',false);
   throw reason;
  }
  const provider=providersResult.value.find(p=>p.provider_id===context.provider.provider_id);if(!provider)throw new Error('The Usage provider is no longer available.');
  if(pathResult.status==='rejected')throw pathResult.reason;
  if(effectiveResult.status==='rejected')throw effectiveResult.reason;
  const resolvedPath=context.path?validateContext(provider,validateScopePath(pathResult.value!,provider.provider_id,context.path.scope)):null;
  const expectedPath=resolvedPath?.path??[];
  const effective=effectiveResult.value;
  if(effective.provider_id!==provider.provider_id||effective.path.length!==expectedPath.length||effective.path.some((ref,index)=>!sameRef(ref,expectedPath[index]!)))throw new Error('The effective workspace context did not match the selection.');
  active(signal);if(contextKey({provider,path:resolvedPath})!==ownerContext)throw new Error('The authorized Usage ancestry changed.');
  return host(identityKey,'ready',true,current?.identityKey===identityKey?current.metricsAvailable!==false:true);
 }
 async function readHost(signal:AbortSignal){
  warmFlight.cancel();
  const generation=++hostGeneration;
  let next:UsageHost;
  try{next=await retryRead(async attempt=>verify(await snapshot(attempt,false),attempt),signal);}
  catch(reason){
   signal.throwIfAborted();
   const state=sessionExpired(reason)?'session-expired':'verification-error';
   next=host(undefined,state,null);
  }
  active(signal);
  if(generation===hostGeneration)accept(next);
  return next;
 }
 async function run<T>(signal:AbortSignal,work:(operation:Operation)=>Promise<T>,kind:'metrics'|'comparison'|'tools'='metrics'):Promise<T>{
  const expected=current?.identityKey,generation=revision;if(!expected||current?.state!=='ready'||current.canManageTenant!==true||current.metricsAvailable===false)throw new Error('Verify Usage access before loading data.');
  try{const operation=await snapshot(signal),fresh=await verify(operation,signal);if(revision!==generation)throw new Error('The Usage workspace changed.');
   if(fresh.identityKey!==expected||fresh.canManageTenant!==true){accept(fresh,true);throw new Error('Usage access changed.');}
   const result=await work(operation);active(signal);if(revision!==generation||current?.identityKey!==expected)throw new Error('The Usage workspace changed.');return result;
  }catch(reason){
   if(!signal.aborted&&revision===generation){
    if(sessionExpired(reason))accept(host(expected,'session-expired',null),true);
    else if(reason instanceof AgentFlowError&&kind!=='tools'){
     if(reason.status_code===403)accept(host(expected,'ready',false),true);
     else if(kind==='metrics'&&[404,501].includes(reason.status_code??0))accept(host(expected,'ready',true,false),true);
    }
   }
   throw reason;
  }
 }
 async function readMetrics(operation:Operation,range:UsageRange,signal:AbortSignal,expectedIdentity:string,expectedRevision:number,force=false){
  const result=await cache.read(range,signal,async shared=>{
   const result=await getUsageMetricsApiV1AdminUsageMetricsGet({...operation.withSignal(shared).request(),query:{range,include_comparison:false}});
   return parseUsageMetrics(result.data,range);
  },force);
  if(!isEnded()&&revision===expectedRevision&&current?.identityKey===expectedIdentity&&current.state==='ready'&&current.canManageTenant===true&&current.metricsAvailable!==false){
   latestMetrics.set(range,{revision:expectedRevision,identityKey:expectedIdentity,value:structuredClone(result)});
  }
  return result;
 }
 async function readTools(operation:Operation,expectedIdentity:string,expectedRevision:number){
  const {data}=await listCatalogToolsApiV1ToolsGet({...operation.request(),query:{include_unavailable:presentation==='package'?true:undefined}});
  const tools=Array.isArray(data)?data.map(parseToolSummary):[];
  const result=usageTools(tools);
  if(!isEnded()&&revision===expectedRevision&&current?.identityKey===expectedIdentity&&current.state==='ready'&&current.canManageTenant===true&&current.metricsAvailable!==false){
   latestTools={revision:expectedRevision,identityKey:expectedIdentity,value:structuredClone(result)};
  }
  return result;
 }
 async function executeHostAndInitial(range:UsageRange,signal:AbortSignal){
  const generation=++hostGeneration;
  let op:Operation|null=null,next:UsageHost;
  try{
   const verified=await retryRead(async attempt=>{
    const attemptOp=await snapshot(attempt,true);
    const attemptHost=await verify(attemptOp,attempt);
    return{op:attemptOp,host:attemptHost};
   },signal);
   op=verified.op;next=verified.host;
  }catch(reason){
   signal.throwIfAborted();
   const state=sessionExpired(reason)?'session-expired':'verification-error';
   next=host(undefined,state,null);
  }
  active(signal);
  if(generation===hostGeneration)accept(next);
  if(!op||!next.enabled||next.state!=='ready'||next.canManageTenant!==true||next.metricsAvailable===false||generation!==hostGeneration||!next.identityKey)return{host:next};
  const expected=next.identityKey,startRevision=revision;
  const activeOp=op;
  const [metricsResult,toolsResult]=await Promise.allSettled([
   retryRead(attempt=>readMetrics(activeOp,range,attempt,expected,startRevision,false),signal),
   retryRead(attempt=>readTools(activeOp.withSignal(attempt) as Operation,expected,startRevision),signal),
  ]);
  active(signal);
  if(revision!==startRevision||current?.identityKey!==expected)return{host:current??next};
  if(metricsResult.status==='rejected'){
   const reason=metricsResult.reason;
   if(!signal.aborted&&revision===startRevision){
    if(sessionExpired(reason))accept(host(expected,'session-expired',null),true);
    else if(reason instanceof AgentFlowError){
     if(reason.status_code===403)accept(host(expected,'ready',false),true);
     else if([404,501].includes(reason.status_code??0))accept(host(expected,'ready',true,false),true);
    }
   }
   return{host:current??next,metricsError:reason,...(toolsResult.status==='fulfilled'?{tools:toolsResult.value}:{})};
  }
  return{host:current??next,metrics:metricsResult.value,...(toolsResult.status==='fulfilled'?{tools:toolsResult.value}:{})};
 }
 function hostAndInitial(range:UsageRange,signal:AbortSignal){
  if(range==='30d'){
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
  }else{
   warmFlight.cancel();
  }
  return executeHostAndInitial(range,signal);
 }
 return{mode:'live',key,host:readHost,hostAndInitial,
  warmUp(){
   if(isEnded())return;
   if(current?.state==='ready'&&(current.canManageTenant===false||current.metricsAvailable===false||latestMetrics.has('30d')))return;
   warmFlight.start(s=>executeHostAndInitial('30d',s));
  },
  retire(){alive=false;warmFlight.cancel();cache.clear();clearSnapshots();listeners.clear();},
  isFresh:cache.fresh,subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  cachedHost(){if(isEnded()||!current||current.state!=='ready')return null;return structuredClone(current);},
  cachedSnapshot(range){
   if(isEnded()||!current?.identityKey||current.state!=='ready'||current.canManageTenant!==true||current.metricsAvailable===false)return null;
   const entry=latestMetrics.get(range);
   if(!entry||entry.revision!==revision||entry.identityKey!==current.identityKey)return null;
   const tools=latestTools&&latestTools.revision===revision&&latestTools.identityKey===current.identityKey?structuredClone(latestTools.value):undefined;
   return{metrics:structuredClone(entry.value),...(tools!==undefined?{tools}:{})};
  },
  metrics(range:UsageRange,signal,readOptions){return run(signal,operation=>readMetrics(operation,range,signal,current!.identityKey!,revision,readOptions?.force));},
  comparison(window,signal){
   return run(signal,async op=>{
    const result=await getUsageMetricsComparisonApiV1AdminUsageMetricsComparisonGet({...op.request(),query:{range:window.range,since:window.since}});
    return parseUsageComparison(result.data,window);
   },'comparison');
  },
  tools(signal){return run(signal,operation=>readTools(operation,current!.identityKey!,revision),'tools');}
 };
}
