import { availabilitySource } from './resource-availability.ts';
import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { ArtifactDetailsConflict, artifactDetailsBaseline, artifactDetailsFields, artifactDetailsMatch, canEditArtifactDetails } from './artifact-details.ts';
import { parseListedToolkit } from "./responses/toolkits.ts";
import { parseArtifactTypeSummary, parseArtifactTypeDetail, parseArtifact } from "./responses/artifacts.ts";
import { parseEffectiveConfig, parseScopedResourceBinding } from "./responses/resources/admin_scopes.ts";
import { AgentFlowError } from "./responses/errors.ts";
import type { EffectiveConfig } from "./responses/resources/admin_scopes.ts";
import type {ArtifactTypeRecord as ArtifactType} from './artifacts.ts';
import {toRaw} from 'vue';
import {ArtifactWriteError,artifactsContextKey,parseArtifactTypes} from './artifacts.ts';
import type {ArtifactsHost,ArtifactAvailabilityConfirmation} from './artifacts.ts';
import type {ArtifactsRepository} from './artifacts-repository.ts';
import {sameRef,validateContext} from './workspace-scope.ts';
import type {WorkspaceContext} from './workspace-scope.ts';
import { authoringAgents, authoringArtifacts, authoringConversation, authoringEvents } from './core-authoring.ts';
import type { WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import {
 getSettingsApiV1SettingsGet, listToolkitsApiV1ToolkitsGet, getEffectiveConfigApiV1AdminScopesEffectiveConfigGet,
 listArtifactTypesApiV1ArtifactTypesGet, getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet, updateArtifactTypeApiV1ArtifactTypesArtifactTypeIdPatch,
 deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete, putScopedResourceBindingApiV1AdminScopesResourceBindingsPut, getArtifactApiV1ArtifactsArtifactIdGet,
 updateArtifactContentApiV1ArtifactsArtifactIdContentPatch, createArtifactTypeFromDraftApiV1ArtifactTypesFromDraftPost,
 listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet, assignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdPut,
} from '@es-agentflow/sdk';
import {findResourceAuthor} from './resource-author.ts';
import type {ArtifactAuthoringIntent,ArtifactAuthoringRequest,ArtifactDraftOccurrence,ArtifactRendererLiteral} from './artifact-authoring';
import {artifactDraftContent,artifactDraftMatches,artifactRevision,artifactSavedId,readArtifactDraft} from './artifact-drafts.ts';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';

export interface SdkArtifactsOptions{client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;authorityCache?:SessionAuthorityCache;}
const retired=new WeakSet<object>();
interface RecoveryEntry{change:ArtifactAvailabilityConfirmation;verify(signal:AbortSignal):Promise<ArtifactType>;}
interface RecoverySession{principal:string|null;manage:boolean;sequence:number;observed:number;entries:Map<string,RecoveryEntry>;}
const recoverySessions=new WeakMap<object,RecoverySession>(),sessionClients=new WeakMap<object,Set<object>>();
export function retireSdkArtifactsSession(session:object){retired.add(session);for(const client of sessionClients.get(session)??[]){retired.add(client);recoverySessions.delete(client);}sessionClients.delete(session);recoverySessions.delete(session);}
const object=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim());
class ArtifactGenerationError extends Error{}

export function createSdkArtifactsRepository(options:SdkArtifactsOptions):ArtifactsRepository{
 const context:WorkspaceContext={provider:structuredClone(toRaw(options.context.provider)),path:options.context.path?structuredClone(toRaw(options.context.path)):null};
 if(context.path)validateContext(context.provider,context.path);
 const key=artifactsContextKey(context),tenantHeader=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant');
 const listeners=new Set<(host:ArtifactsHost)=>void>();
 const recoverySession=recoverySessions.get(options.client)??{principal:null,manage:false,sequence:0,observed:0,entries:new Map<string,RecoveryEntry>()};recoverySessions.set(options.client,recoverySession);
 const session=options.session??options.client,clients=sessionClients.get(session)??new Set<object>();clients.add(options.client);sessionClients.set(session,clients);
 let acceptedIdentity:string|null=null,observedIdentity:string|null=null,currentHost:ArtifactsHost|null=null,observed=0,cacheVersion=0,revoked=false;
 let cachedTypeList:{identity:string;manage:boolean;cacheVersion:number;rows:ArtifactType[]}|null=null;
 const warmFlight=createWarmFlight<{host:ArtifactsHost;types?:ArtifactType[];listError?:unknown}>();
 function clearCaches(){cacheVersion++;cachedTypeList=null;}
 function isRetired(){return retired.has(options.client)||retired.has(session);}
 function active(signal:AbortSignal){signal.throwIfAborted();if(isRetired())throw Error('The Artifacts session ended.');}
 function publish(host:ArtifactsHost,identity:string,order:number,isRevocation=false){if(order<observed||order<recoverySession.observed)return;observed=order;recoverySession.observed=order;revoked=isRevocation;if(observedIdentity!==identity||currentHost?.canManage!==host.canManage||host.state!=='ready'||isRevocation)clearCaches();observedIdentity=identity;currentHost=host;recoverySession.principal=identity;recoverySession.manage=host.canManage===true;for(const listener of listeners)listener({...host});}
 function revoke(order:number){warmFlight.cancel();clearCaches();if(currentHost&&observedIdentity)publish({...currentHost,canManage:false,canCreate:false,canSetAvailability:false},observedIdentity,order,true);else revoked=true;}
 function checkKey(value:string){if(value!==key)throw Error('Artifacts workspace changed. Reopen the original workspace.');}
 async function operation(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const order=++recoverySession.sequence,headers={...await options.client.auth.headers()};active(signal);
  if(!hasSessionAuthorization(options.client, new Headers(headers)))throw Error('Sign in before opening Artifacts.');
  let attempted=false,acknowledged=false,rejected=false,authorizing=false,allowed:(()=>boolean)|null=null,fence=()=>true;
  const raw=new Map<string,unknown>();
  const baseFetch=options.fetch??fetch;
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(baseFetch,()=>allowAuthorityCache):baseFetch;
  const capture:typeof fetch=async(input,init)=>{
   active(signal);if(!fence())throw Error('Artifact request was cancelled.');const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=(init?.method??'GET').toUpperCase();
   const mutation=method!=='GET'&&!path.endsWith('/effective-config')&&!path.endsWith('/effective-config/resolve');
   if(mutation){if(!allowed?.())throw Error('Artifacts access changed before this request.');attempted=true;}
   const response=await transportFetch(input,{...init,signal:AbortSignal.any([signal,...(init?.signal?[init.signal]:[])])});
   if(mutation){acknowledged ||= response.ok;rejected ||= response.status>=400&&response.status<500&&response.status!==408;}
   if(response.status===401||(response.status===403&&!(authorizing&&method==='GET'&&path==='/api/v1/toolkits')))revoke(order);
   if(response.ok&&response.status!==204&&!response.headers.get('content-type')?.includes('text/event-stream'))raw.set(method+' '+path,await response.clone().json());
   active(signal);if(!fence())throw Error('Artifact request was cancelled.');return response;
  };
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([name])=>!name.toLowerCase().startsWith('x-agentflow-scope-')));
  const session:WorkspaceSession={endpoint:options.client.endpoint,transport:{timeout:options.client.transport.timeout,extra_headers},
   auth:{headers:async()=>({...headers}),refresh:async()=>{revoke(order);throw Error('The Artifacts session changed.');}}};
  const request=scopedCoreSession(session,null,capture)(signal);
  const scoped=scopedCoreSession(session,context.path,capture)(signal);
  async function authorize(){
   authorizing=true;
   const [settingsResult,toolkitsResult,agentsResult]=await Promise.allSettled([
    getSettingsApiV1SettingsGet(request()),
    listToolkitsApiV1ToolkitsGet(request()).then(result=>result.data.map(item=>parseListedToolkit(item))),
    authoringAgents(request),
   ]);
   authorizing=false;
   if(settingsResult.status==='rejected')throw settingsResult.reason;
   const facts=raw.get('GET /api/v1/settings');
   if(!object(facts)||!text(facts.tenant_name)||!text(facts.user_id)||tenantHeader!==null&&facts.tenant_name!==tenantHeader)throw Error('Artifact workspace identity could not be verified.');
   const identity=JSON.stringify([facts.tenant_name,facts.user_id]);
   let manage=true;
   if(toolkitsResult.status==='rejected'){
    const error=toolkitsResult.reason;
    if(error instanceof AgentFlowError&&error.status_code===403)manage=false;
    else throw error;
   }else if(!Array.isArray(raw.get('GET /api/v1/toolkits')))throw Error('Invalid administrative access response.');
   if(agentsResult.status==='rejected')throw agentsResult.reason;
   const agents=agentsResult.value,main=agents.find(agent=>agent.name==='MainAgent');
   const host:ArtifactsHost={state:'ready',canManage:manage,canCreate:manage&&Boolean(main&&findResourceAuthor(agents)),canSetAvailability:manage,tenantId:facts.tenant_name,mainAgentId:main?.id??null};
   if(order<recoverySession.observed&&(identity!==recoverySession.principal||manage!==recoverySession.manage))throw Error('Artifact identity request was superseded.');publish(host,identity,order);return{host,identity};
  }
  return{session,request,scoped,capture,raw,authorize,allow(value:()=>boolean){allowed=value;},guard(value:()=>boolean){const previous=fence;fence=()=>previous()&&value();},current:()=>fence(),get attempted(){return attempted;},get definite(){return !attempted||rejected&&!acknowledged;}};
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function run<T>(contextKey:string,signal:AbortSignal,write:boolean,action:(op:Operation,host:ArtifactsHost)=>Promise<T>):Promise<T>{
  let op:Operation|null=null;const expected=acceptedIdentity;
  try{
   if(write){warmFlight.cancel();clearCaches();}
   checkKey(contextKey);op=await operation(signal);const verified=await op.authorize();
   if(!expected||expected!==verified.identity||expected!==observedIdentity||expected!==recoverySession.principal)throw Error('Artifact identity changed. Reopen the workspace.');
   op.guard(()=>acceptedIdentity===expected&&recoverySession.principal===expected);
   if(write){if(verified.host.canManage!==true)throw Error('Artifact management access is unavailable.');
    const resolved=await createSessionScopeDirectory(options.client, op.session,op.capture).resolve(context.provider,context.path?.scope??null,signal);
    if(artifactsContextKey(resolved)!==key)throw Error('Artifact scope ancestry changed.');
   }
   op.allow(()=>acceptedIdentity===expected&&observedIdentity===expected&&recoverySession.principal===expected&&recoverySession.manage&&currentHost?.canManage===true&&!retired.has(options.session??options.client));
   const result=await action(op,verified.host);active(signal);if(!op.current())throw Error('The original artifact request is no longer current.');if(write)clearCaches();return result;
  }catch(error){if(write){clearCaches();const failure=new ArtifactWriteError((op?.definite??true)||error instanceof AgentFlowError&&error.status_code===501);failure.cause=error;throw failure;}throw error;}
 }
 async function effective(op:Operation):Promise<EffectiveConfig|null>{
  if(!context.path)return null;
  const value=parseEffectiveConfig((await getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...op.request(),query:{provider_id:context.provider.provider_id,scope_type:context.path.scope.scope_type,scope_id:context.path.scope.scope_id}})).data);
  if(value.provider_id!==context.provider.provider_id||value.path.length!==context.path.path.length||value.path.some((ref,index)=>!sameRef(ref,context.path!.path[index]!)))throw Error('Artifact effective scope changed.');
  return value;
 }
 function availability(type:ArtifactType,config:EffectiveConfig|null):ArtifactType{
  if(!config)return type;
  type={...type,availabilitySource:availabilitySource(context.path,config,'artifact_type',[type.id],type.available,type.owner_scope)};
  const decisions=config.resource_decisions.filter(item=>item.resource_type==='artifact_type'&&item.resource_id===type.id&&item.enabled!==null);
  if(decisions.length>1)throw Error('Conflicting artifact availability decisions.');
  if(decisions[0])return{...type,available:decisions[0].enabled!};
  const bindings=config.resource_bindings.filter(item=>item.resource_type==='artifact_type'&&item.resource_id===type.id&&context.path!.path.some(ref=>sameRef(ref,item)));
  bindings.sort((a,b)=>context.path!.path.findIndex(ref=>sameRef(ref,a))-context.path!.path.findIndex(ref=>sameRef(ref,b)));
  const binding=bindings.at(-1);return binding?{...type,available:typeof binding.binding_document.enabled==='boolean'?binding.binding_document.enabled:binding.binding_action==='add'}:type;
 }
 function strictTypes(raw:unknown){if(!Array.isArray(raw)||raw.some(type=>!object(type)||typeof type.available!=='boolean'))throw Error('Artifact availability could not be verified.');return parseArtifactTypes(raw);}
 async function loadType(op:Operation,id:string){
  return parseArtifactTypeDetail((await getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet({...op.request(),path:{artifact_type_id:id}})).data);
 }
 async function assignedTypes(op:Operation,agentId:string){
  const {data}=await listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet({...op.request(),path:{agent_id:agentId},query:{include_unavailable:true}});
  return data.map(row=>parseArtifactTypeSummary(row));
 }
 async function type(op:Operation,id:string){const [,config]=await Promise.all([loadType(op,id),effective(op)]);const record=strictTypes([op.raw.get('GET /api/v1/artifact-types/'+encodeURIComponent(id))])[0]!;if(record.id!==id)throw Error('Artifact type identity changed.');return availability(record,config);}
 async function fetchTypes(op:Operation):Promise<ArtifactType[]>{
  const [,config]=await Promise.all([listArtifactTypesApiV1ArtifactTypesGet({...op.request(),query:{include_unavailable:true}}).then(result=>result.data.map(row=>parseArtifactTypeSummary(row))),effective(op)]);
  const records=strictTypes(op.raw.get('GET /api/v1/artifact-types'));
  return records.map(type=>availability(type,config));
 }
 async function executeHostAndTypes(contextKey:string,signal:AbortSignal){
  checkKey(contextKey);
  const op=await operation(signal,true),verified=await op.authorize();
  acceptedIdentity=verified.identity;
  if(verified.host.state!=='ready'||(context.path&&!context.path.resolved))return{host:verified.host};
  const expected=verified.identity,startedCacheVersion=cacheVersion;
  op.guard(()=>acceptedIdentity===expected&&recoverySession.principal===expected);
  try{
   const rows=await fetchTypes(op);
   active(signal);
   if(!op.current())throw Error('The original artifact request is no longer current.');
   if(!isRetired()&&!revoked&&cacheVersion===startedCacheVersion&&observedIdentity===expected&&currentHost?.state==='ready'){
    cachedTypeList={identity:expected,manage:verified.host.canManage===true,cacheVersion:startedCacheVersion,rows:structuredClone(rows)};
   }
   return{host:verified.host,types:rows};
  }catch(listError){
   if(signal.aborted||isRetired()||!op.current())throw listError;
   return{host:currentHost&&observedIdentity===expected?{...currentHost}:verified.host,listError};
  }
 }
 const repository:ArtifactsRepository={
  mode:'live',recovery:{
   get current(){return recoverySession.principal?recoverySession.entries.get(recoverySession.principal)?.change??null:null;},
   set current(change){if(!acceptedIdentity)return;if(change){const identity=acceptedIdentity;recoverySession.entries.set(identity,{change,verify:signal=>{if(acceptedIdentity!==identity)throw Error('Original artifact identity changed.');return repository.retrieveType(change.command.context,change.command.id,signal);}});}else recoverySession.entries.delete(acceptedIdentity);},
   async verify(change,signal){const entry=recoverySession.principal?recoverySession.entries.get(recoverySession.principal):null;if(!entry||entry.change.command.context!==change.command.context||entry.change.command.id!==change.command.id)throw Error('Original artifact operation is unavailable.');return entry.verify(signal);},
  },subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  cachedHost(contextKey){
   if(isRetired()||revoked||contextKey!==key||!acceptedIdentity||acceptedIdentity!==observedIdentity||acceptedIdentity!==recoverySession.principal||currentHost?.state!=='ready')return null;
   return structuredClone(currentHost);
  },
  cachedTypes(contextKey){
   if(isRetired()||revoked||contextKey!==key||!acceptedIdentity||acceptedIdentity!==observedIdentity||acceptedIdentity!==recoverySession.principal||currentHost?.state!=='ready'||!cachedTypeList||cachedTypeList.identity!==acceptedIdentity||cachedTypeList.cacheVersion!==cacheVersion||cachedTypeList.manage!==(currentHost.canManage===true))return null;
   return structuredClone(cachedTypeList.rows);
  },
  async host(contextKey,signal){warmFlight.cancel();checkKey(contextKey);const op=await operation(signal,false),verified=await op.authorize();acceptedIdentity=verified.identity;return verified.host;},
  hostAndTypes(contextKey,signal){
   checkKey(contextKey);
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
   return executeHostAndTypes(contextKey,signal);
  },
  warmUp(){
   if(isRetired()||revoked||cachedTypeList!==null)return;
   warmFlight.start(s=>executeHostAndTypes(key,s));
  },
  retire(){warmFlight.cancel();clearCaches();listeners.clear();},
  listTypes(contextKey,signal){
   let startedCacheVersion=0,expectedIdentity:string|null=null,expectedManage=false;
   return run(contextKey,signal,false,async(op,host)=>{
    startedCacheVersion=cacheVersion;expectedIdentity=acceptedIdentity;expectedManage=host.canManage===true;
    return fetchTypes(op);
   }).then(rows=>{
    if(!isRetired()&&!revoked&&expectedIdentity&&cacheVersion===startedCacheVersion&&acceptedIdentity===expectedIdentity&&observedIdentity===expectedIdentity&&currentHost?.state==='ready'&&currentHost.canManage===expectedManage){
     cachedTypeList={identity:expectedIdentity,manage:expectedManage,cacheVersion:startedCacheVersion,rows:structuredClone(rows)};
    }
    return rows;
   });
  },
  retrieveType(contextKey,id,signal){return run(contextKey,signal,false,op=>type(op,id));},
  updateDetails(command, signal) {
   return run(command.context, signal, true, async op => {
    if (context.path) throw Error('Artifact details can only be changed at tenant level.');
    const saved = await type(op, command.id);
    if (!canEditArtifactDetails(saved)) throw Error('This artifact type is read only.');
    const current = artifactDetailsFields(saved);
    const expected = artifactDetailsBaseline(command);
    if (!artifactDetailsMatch(current, expected)) throw new ArtifactDetailsConflict('Artifact details changed.');
    parseArtifactTypeDetail((await updateArtifactTypeApiV1ArtifactTypesArtifactTypeIdPatch({...op.request(),path:{artifact_type_id:command.id},body:command.changes})).data);
    const verified = await type(op, command.id);
    if (!artifactDetailsMatch(artifactDetailsFields(verified), command.changes)) throw Error('Artifact details update could not be confirmed.');
    return verified;
   });
  },
  setAvailability(command,signal){return run(command.context,signal,true,async op=>{
   if(command.reset&&!context.path||command.mode!==(context.path?'scope':'tenant'))throw Error('Artifact availability target changed.');
   if(context.path){const binding=command.binding,path=context.path;
    if(binding.provider_id!==context.provider.provider_id||binding.scope_type!==path.scope.scope_type||binding.scope_id!==path.scope.scope_id||JSON.stringify(binding.path)!==JSON.stringify(path.path)||binding.resource_type!=='artifact_type'||binding.resource_id!==command.id||binding.binding_action!==(command.available?'add':'remove')||binding.binding_document.enabled!==command.available)throw Error('Artifact binding identity changed.');
    if(command.reset){
     const current=await type(op,command.id);
     if(!current.availabilitySource?.local)throw Error('No artifact override to reset.');
     await deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete({...op.request(),query:{
      provider_id:binding.provider_id,scope_type:binding.scope_type,scope_id:path.scope.scope_id,
      path:path.path.map(ref=>ref.scope_type+':'+ref.scope_id),resource_type:'artifact_type',resource_id:command.id,
     }});
    }else parseScopedResourceBinding((await putScopedResourceBindingApiV1AdminScopesResourceBindingsPut({...op.request(),body:{...binding,scope_id:path.scope.scope_id,path:path.path}})).data);
   }else parseArtifactTypeDetail((await updateArtifactTypeApiV1ArtifactTypesArtifactTypeIdPatch({...op.request(),path:{artifact_type_id:command.id},body:{available:command.available}})).data);
   return type(op,command.id);
  });},
 };
 const intentOwners=new Map<string,string>(),mainAgents=new Map<string,string>(),createdTypes=new Map<string,{id:string;name:string}>();
 const draftUnknown=new Map<string,ArtifactRendererLiteral>(),finalizeUnknown=new Set<string>();
 const sent=new Map<string,Promise<{conversationId:string}>>(),conversationOwners=new Map<string,string>();
 const occurrences=new Map<string,ArtifactDraftOccurrence>();
 function intentKey(intent:ArtifactAuthoringIntent){return JSON.stringify([intent.id,intent.contextKey,intent.tenantId]);}
 function checkIntent(intent:ArtifactAuthoringIntent,request:ArtifactAuthoringRequest){
  if(request.cancelled)throw Error('Artifact authoring was cancelled.');checkKey(intent.contextKey);
  if(artifactsContextKey(intent.context)!==key||intent.tenantId!==currentHost?.tenantId||!acceptedIdentity)throw Error('Artifact authoring target changed.');
  const id=intentKey(intent),owner=intentOwners.get(id);if(owner&&owner!==acceptedIdentity)throw Error('Artifact authoring belongs to another session.');intentOwners.set(id,acceptedIdentity);
 }
 const requestSignal=(request:ArtifactAuthoringRequest)=>request.signal??new AbortController().signal;
 const instanceKey=(intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence)=>JSON.stringify([intentKey(intent),occurrence.artifactId,occurrence.conversationId]);
 async function acceptedDraft(op:Operation,host:ArtifactsHost,intent:ArtifactAuthoringIntent,occurrence:ArtifactDraftOccurrence){
  const artifact=parseArtifact((await getArtifactApiV1ArtifactsArtifactIdGet({...op.request(),path:{artifact_id:occurrence.artifactId}})).data),known=createdTypes.get(instanceKey(intent,occurrence)),savedId=artifactSavedId(artifact)??known?.id;
  const saved=savedId?await loadType(op,savedId):null;
  if(savedId&&(saved?.id!==savedId||known&&saved.name!==known.name))throw Error('Saved artifact type identity changed.');
  if(saved)createdTypes.set(instanceKey(intent,occurrence),{id:saved.id,name:saved.name});
  return readArtifactDraft(artifact,occurrence,{edit:host.canManage===true,save:host.canManage===true},saved?{id:saved.id,name:saved.name}:null);
 }
 repository.authoring={
  send(intent,conversationId,message,publish,request){
   checkIntent(intent,request);
   const draftKey=intentKey(intent);
   if(conversationId!==null&&conversationOwners.get(conversationId)!==draftKey)
    return Promise.reject(new ArtifactGenerationError('This conversation belongs to a different artifact draft. Start a new artifact design.'));
   const sendKey=JSON.stringify([draftKey,message.id]),previous=sent.get(sendKey);if(previous)return previous;
   const result=run(intent.contextKey,requestSignal(request),true,async(op,host)=>{
    checkIntent(intent,request);op.guard(()=>!request.cancelled);const agents=await authoringAgents(op.scoped);
    const main=agents.find(agent=>agent.name==='MainAgent'&&agent.id===(intent.preferredAgentId??host.mainAgentId));if(!main)throw Error('The authoring main agent is unavailable.');mainAgents.set(intentKey(intent),main.id);
    const author=findResourceAuthor(agents);if(!author)throw new ArtifactGenerationError('Resource Author is unavailable for Artifacts authoring. Reopen Artifacts after access is restored.');
    const origin_metadata={surface:'artifacts_settings',custom_artifact_authoring:{available:true,label:intent.seed.label,description:intent.seed.description},artifact_intent_id:intent.id};
    const conversation=await authoringConversation(op.scoped,author.id,conversationId,{origin_type:'user_chat',origin_metadata});
    if(!conversation.id||conversation.agent_id!==author.id||conversationId!==null&&conversation.id!==conversationId)
     throw new ArtifactGenerationError('The artifact conversation could not be verified. Start a new artifact design.');
    const owner=conversationOwners.get(conversation.id);
    if(owner&&owner!==draftKey)throw new ArtifactGenerationError('This conversation belongs to a different artifact draft. Start a new artifact design.');
    if(request.cancelled)throw Error('Artifact authoring was cancelled.');
    conversationOwners.set(conversation.id,draftKey);
    publish({kind:'conversation',conversationId:conversation.id});
    let transcript='',complete=false,attemptId=message.id;
    for await(const event of authoringEvents(op.scoped,author.id,conversation.id,message.text,message.id,{origin_type:'user_chat',origin_metadata})){
     if(request.cancelled||!op.current())throw Error('Artifact authoring was cancelled or its original session changed.');
     const root=event.parent_call_id===null&&(event.root_call_id===null||event.root_call_id===event.call_id);
     if(root&&text(event.call_id))attemptId=event.root_call_id??event.call_id;
     if(root&&event.type==='text_delta'&&typeof event.text==='string'){transcript+=event.text;publish({kind:'text',text:transcript,complete:false});}
     if(root&&(event.type==='error'||event.type==='run_cancelled'))throw Error('Artifact generation did not complete. Check the conversation before sending again.');
     if(root&&event.type==='final_response'){if(typeof event.text==='string'&&event.text)transcript=event.text;complete=true;publish({kind:'text',text:transcript,complete:true});}
    }
    if(!complete)throw Error('Artifact generation outcome could not be confirmed. Check the conversation before sending again.');
    const artifacts=await authoringArtifacts(op.scoped,conversation.id);
    const drafts=artifacts.filter(artifact=>artifact.artifact_type==='draft_artifact_renderer');
    if(!drafts.length&&artifacts.length)throw new ArtifactGenerationError('The response did not produce an editable artifact draft. Ask for a custom artifact draft in this conversation.');
    for(const artifact of drafts){
     const occurrenceId=conversation.id+':'+artifact.id,previous=occurrences.get(intent.id+':'+occurrenceId);
     const occurrence=previous?.revision===artifactRevision(artifact)?previous:readArtifactDraft(artifact,{artifactId:artifact.id,conversationId:conversation.id,attemptId,occurrenceId},{edit:host.canManage===true,save:host.canManage===true});occurrences.set(intent.id+':'+occurrenceId,occurrence);
     if(!request.cancelled)publish({kind:'occurrence',occurrence});
    }
    return{conversationId:conversation.id};
   }).catch(error=>{if(error instanceof ArtifactWriteError&&error.cause instanceof ArtifactGenerationError)throw error.cause;throw error;});sent.set(sendKey,result);return result;
  },
  async read(intent,occurrence,request){checkIntent(intent,request);return run(intent.contextKey,requestSignal(request),false,async(op,host)=>{
   op.guard(()=>!request.cancelled);const saved=await acceptedDraft(op,host,intent,occurrence),id=instanceKey(intent,occurrence);
   const attempted=draftUnknown.get(id);
   if(attempted&&!artifactDraftMatches(saved.draft,attempted))throw Error('Saved draft state does not match these edits yet. Your edits are retained; check again.');
   if(finalizeUnknown.has(id)&&!saved.savedType)throw Error('Artifact finalization is still unconfirmed. Check saved artifact state before saving again.');
   draftUnknown.delete(id);if(saved.savedType)finalizeUnknown.delete(id);return saved;
  });},
  async save(intent,occurrence,draft,request){
   checkIntent(intent,request);const id=instanceKey(intent,occurrence);
   if(draftUnknown.has(id))return{status:'unknown',message:'Check saved draft state before saving again.'};
   try{return await run(intent.contextKey,requestSignal(request),true,async(op,host)=>{
    op.guard(()=>!request.cancelled);const current=await acceptedDraft(op,host,intent,occurrence);if(current.revision!==occurrence.revision)return{status:'conflict' as const,message:'The saved draft changed. Reload current values before saving.'};
    if(current.finalized||!current.canEdit)return{status:'rejected' as const,message:'This artifact draft is read only.'};
    const content=artifactDraftContent(current.content,draft);
    if(!current.updatedAt)throw Error('The saved draft timestamp is unavailable.');parseArtifact((await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({...op.request(),path:{artifact_id:current.artifactId},body:{content,expectedUpdatedAt:current.updatedAt}})).data);
    const saved=await acceptedDraft(op,host,intent,current);
    if(!artifactDraftMatches(saved.draft,draft))throw Error('Saved draft values were not confirmed.');
    return{status:'saved' as const,occurrence:saved};
   });}catch(error){if(error instanceof ArtifactWriteError&&error.definite&&error.cause instanceof AgentFlowError){if(error.cause.status_code===409)return{status:'conflict',message:'The saved draft changed. Reload current values before saving.'};if(error.cause.status_code===501)return{status:'rejected',message:'The current client or service cannot update an artifact draft. Your edits are retained.'};}if(error instanceof ArtifactWriteError&&!error.definite){draftUnknown.set(id,{...draft});return{status:'unknown',message:'The draft may have saved. Check saved draft state before saving again.'};}return{status:'rejected',message:'Could not save the artifact draft. Your edits are retained.'};}
  },
  async finalize(intent,occurrence,request){
   checkIntent(intent,request);const id=instanceKey(intent,occurrence),known=createdTypes.get(id);
   if(finalizeUnknown.has(id))return{status:'unknown',message:'Check saved artifact state before saving again.'};
   try{return await run(intent.contextKey,requestSignal(request),true,async(op,host)=>{
    op.guard(()=>!request.cancelled);const current=await acceptedDraft(op,host,intent,occurrence),saved=current.savedType??known;
    if(saved)return{status:'saved' as const,type:saved,occurrence:{...current,savedType:saved,finalized:true,canEdit:false,canSave:false}};
    if(current.finalized)return{status:'unknown' as const,message:'This draft is saved, but its artifact type identity could not be verified.'};
    if(current.revision!==occurrence.revision)return{status:'rejected' as const,message:'The saved draft changed. Reload current values before saving.'};
    const type=parseArtifactTypeDetail((await createArtifactTypeFromDraftApiV1ArtifactTypesFromDraftPost({...op.request(),body:{draft_id:current.artifactId}})).data);createdTypes.set(id,{id:type.id,name:type.name});
    const verified=await loadType(op,type.id);if(verified.id!==type.id||verified.name!==type.name)throw Error('Saved artifact identity could not be confirmed.');
    const accepted=await acceptedDraft(op,host,intent,current);return{status:'saved' as const,type:{id:type.id,name:type.name},occurrence:{...accepted,savedType:{id:type.id,name:type.name},finalized:true,canEdit:false,canSave:false}};
   });}catch(error){if(error instanceof ArtifactWriteError&&!error.definite){finalizeUnknown.add(id);return{status:'unknown',message:'The artifact may have saved. Check saved artifact state before saving again.'};}return{status:'rejected',message:'Could not save the artifact type. Try again.'};}
  },
  async assign(intent,type,request){
   checkIntent(intent,request);
   try{return await run(intent.contextKey,requestSignal(request),true,async(op,host)=>{
    op.guard(()=>!request.cancelled);const savedType=await loadType(op,type.id);if(savedType.id!==type.id||savedType.name!==type.name)throw Error('Saved type identity changed.');
    const main=mainAgents.get(intentKey(intent))??intent.preferredAgentId??host.mainAgentId;if(!main||main!==host.mainAgentId)throw Error('The authoring main agent is unavailable.');mainAgents.set(intentKey(intent),main);
    const membership=await assignedTypes(op,main);if(membership.some(item=>item.id===type.id))return{status:'assigned' as const};
    parseArtifactTypeSummary((await assignAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesArtifactTypeIdPut({...op.request(),path:{agent_id:main,artifact_type_id:type.id}})).data);
    const saved=await assignedTypes(op,main);if(!saved.some(item=>item.id===type.id)||membership.some(item=>!saved.some(current=>current.id===item.id)))throw Error('Artifact assignment could not be confirmed.');return{status:'assigned' as const};
   });}catch(error){if(error instanceof ArtifactWriteError&&!error.definite)return{status:'unknown',message:'The artifact is saved. Check its agent assignment before trying again.'};return{status:'rejected',message:'The artifact is saved, but its agent assignment failed.'};}
  },
 };
 return repository;
}
