import { availabilitySource } from './resource-availability.ts';
import {
  listAgentsApiV1AgentsGet, listToolkitsApiV1ToolkitsGet, getSettingsApiV1SettingsGet, listCatalogSkillsApiV1SkillsGet,
  createSkillApiV1SkillsPost, previewSkillApiV1SkillsPreviewPost, deleteSkillApiV1SkillsSkillIdDelete,
  getSkillDetailApiV1SkillsSkillIdGet, updateSkillApiV1SkillsSkillIdPatch,
  deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete, getEffectiveConfigApiV1AdminScopesEffectiveConfigGet, putScopedResourceBindingApiV1AdminScopesResourceBindingsPut,
} from '@es-agentflow/sdk';
import type { coreSession, WorkspaceSession } from './core-session.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import { parseAgent } from "./responses/agents.ts";
import { parseSkill, parseSkillFileContent, parseSkillDetail, parseSkillDraft } from "./responses/skills.ts";
import { parseListedToolkit } from "./responses/toolkits.ts";
import { parseScopedResourceBinding, parseEffectiveConfig } from "./responses/resources/admin_scopes.ts";
import { AgentFlowError, AuthenticationError } from "./responses/errors.ts";
import type { Skill } from "./responses/skills.ts";
import {toRaw} from 'vue';
import type {SkillsRepository} from './skills-repository.ts';
import type {SkillsDetail,SkillsRecord} from './skills.ts';
import {skillsContextKey} from './skills.ts';
import {parseSkillsDetail} from './skills-preview.ts';
import {parseSkillsImportPreview} from './skills-import.ts';
import {SkillsSaveError} from './skills-save.ts';
import {skillsNameValid} from './skills-draft.ts';
import {skillsFilePathError} from './skills-files.ts';
import {SkillsDeleteError} from './skills-delete.ts';
import {applySkillsAvailability,skillsAvailabilityTarget,skillsAvailabilityPolicy,SkillsAvailabilityError} from './skills-availability.ts';
import {noSkillsPermissions} from './skills-access.ts';
import type {SkillsAccess,SkillsPermissions} from './skills-access.ts';
import {readScopeSelection,sameRef,validateContext} from './workspace-scope.ts';
import type {WorkspaceContext} from './workspace-scope.ts';
import {validateScopePath} from './scoped-sdk.ts';
import {findResourceAuthor} from './resource-author.ts';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';

export interface SdkSkillsOptions{client:WorkspaceSession;session?:object;context:WorkspaceContext;fetch?:typeof fetch;authorityCache?:SessionAuthorityCache}
type Permission=keyof SkillsPermissions;
export interface SkillsSdkOperation{readonly resourceAuthorId?:string;request:ReturnType<typeof coreSession>;scoped:ReturnType<typeof coreSession>;raw:Map<string,unknown>}
export interface SdkSkillsRepository extends SkillsRepository{
 readonly mode:'sdk';readonly context:WorkspaceContext;
 readAccess(signal:AbortSignal):Promise<SkillsAccess>;
 withSdk<T>(signal:AbortSignal,permission:Permission,work:(operation:SkillsSdkOperation)=>Promise<T>):Promise<T>;
}
const retired=new WeakSet<object>();let serial=0;
export function retireSdkSkillsSession(session:object){retired.add(session);}
export const skillsObject=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim());
const strings=(value:unknown):value is string[]=>Array.isArray(value)&&value.every(item=>typeof item==='string');
const encoded=encodeURIComponent;
function principalHint(headers:Headers){try{const payload=headers.get('authorization')?.split(' ')[1]?.split('.')[1];if(!payload)return null;const base=payload.replaceAll('-','+').replaceAll('_','/'),value=JSON.parse(atob(base+'='.repeat((4-base.length%4)%4)));return skillsObject(value)&&text(value.iss)&&text(value.sub)?JSON.stringify([value.iss,value.sub,value.org_id??null]):null;}catch{return null;}}
function validateSkill(raw:unknown,detail=false){
 if(!skillsObject(raw)||!text(raw.id)||!text(raw.name)||typeof raw.description!=='string'||!strings(raw.tags)||!strings(raw.required_tools)||!Array.isArray(raw.agents)||raw.agents.some(agent=>!skillsObject(agent)||!text(agent.id)||!text(agent.name))||typeof raw.available!=='boolean'||typeof raw.available!=='boolean'||!Number.isSafeInteger(raw.revision)||Number(raw.revision)<0||raw.origin!==null&&raw.origin!==undefined&&typeof raw.origin!=='string'||raw.editable!==null&&raw.editable!==undefined&&typeof raw.editable!=='boolean'||raw.managed!==null&&raw.managed!==undefined&&typeof raw.managed!=='boolean')throw Error('Skill identity or saved facts could not be verified.');
 if(detail&&(typeof raw.body!=='string'||!Array.isArray(raw.files)||raw.files.some(file=>!skillsObject(file)||!text(file.path)||!Number.isSafeInteger(file.size)||Number(file.size)<0)||new Set((raw.files as {path:string}[]).map(file=>file.path)).size!==(raw.files as unknown[]).length))throw Error('Skill detail or file facts could not be verified.');
 return raw;
}
function record(value:Skill,raw:unknown):SkillsRecord{
 validateSkill(raw);const source=value.source==='custom'?'User':'System';return{ownerScope:value.owner_scope,id:value.id,name:value.name,description:value.description,source,tags:[...value.tags],agents:value.agents.map(agent=>agent.id),available:value.available,updatedAt:value.updated_at?.toISOString()};
}
function saved(value:ReturnType<typeof parseSkillDetail>,raw:unknown):SkillsDetail{
 validateSkill(raw,true);return parseSkillsDetail({...record(value,raw),body:value.body,files:value.files,revision:value.revision,editable:value.managed===true?false:value.editable,required_tools:value.required_tools});
}

export function createSdkSkillsRepository(options:SdkSkillsOptions):SdkSkillsRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});
 if(context.path)context.path=validateContext(context.provider,context.path);
 const contextKey=skillsContextKey(context),key=JSON.stringify(['sdk-skills',++serial,contextKey]),session=options.session??options.client;
 const tenantHeader=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),listeners=new Set<(access:SkillsAccess)=>void>();
 let alive=true,sequence=0,observed=0,principal:string|null=null,access:SkillsAccess={state:'checking',permissions:noSkillsPermissions()},epoch=0,cacheVersion=0;
 let cachedRows:{epoch:number;cacheVersion:number;principal:string;rows:SkillsRecord[]}|null=null;
 let initialRows:{epoch:number;cacheVersion:number;principal:string;at:number;rows:SkillsRecord[]}|null=null;
 const warmFlight=createWarmFlight<{access:SkillsAccess;rows?:SkillsRecord[];listError?:unknown}>();
 function clearCaches(){cacheVersion++;cachedRows=null;initialRows=null;}
 function active(signal:AbortSignal){signal.throwIfAborted();if(!alive||retired.has(session)||retired.has(options.client))throw new AuthenticationError('The Skills session ended.',{status_code:401});}
 function publish(value:SkillsAccess,order:number){if(order<observed)return;observed=order;if(value.state!=='ready')clearCaches();if(JSON.stringify(value)!==JSON.stringify(access)){epoch++;clearCaches();access=structuredClone(value);for(const listener of listeners)listener(structuredClone(access));}}
 function deny(order:number){warmFlight.cancel();clearCaches();publish({state:'denied',permissions:noSkillsPermissions()},order);}
 async function operation(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const order=++sequence,fixed=new Headers(await options.client.auth.headers());active(signal);
  if(!hasSessionAuthorization(options.client, fixed))throw new AuthenticationError('Sign in to open Skills.',{status_code:401});
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([name])=>!name.toLowerCase().startsWith('x-agentflow-scope-')));
  if(new Headers(extra_headers).get('x-agentflow-tenant')!==tenantHeader)throw Error('The selected Skills tenant changed.');
  const raw=new Map<string,unknown>();let attempted=false,acknowledged=false,rejected=false,verifying=false,allowed:(()=>boolean)|null=null,guard=()=>true;
  const baseFetch=options.fetch??fetch;
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(baseFetch,()=>allowAuthorityCache):baseFetch;
  const capture:typeof fetch=async(input,init)=>{
   active(signal);if(!guard())throw Error('The original Skills authority changed.');
   const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=(init?.method??'GET').toUpperCase();
   const mutation=!['GET','HEAD'].includes(method)&&!['/api/v1/admin/scopes/effective-config','/api/v1/skills/preview'].includes(path);
   if(mutation){if(!allowed?.())throw Error('Skills access changed before dispatch.');attempted=true;}
   const response=await transportFetch(input,{...init,signal:AbortSignal.any([signal,...(init?.signal?[init.signal]:[])])});
   if(mutation){acknowledged ||= response.ok;rejected ||= response.status>=400&&response.status<500&&response.status!==408||response.status===501;}
   if(response.status===401||response.status===403&&path!=='/api/v1/toolkits'&&!(verifying&&(path==='/api/v1/agents'||path==='/api/v1/admin/scopes/path'||path==='/api/v1/admin/scopes/effective-config')))deny(order);
   if(response.ok&&response.status!==204&&!response.headers.get('content-type')?.includes('text/event-stream'))raw.set(method+' '+path,await response.clone().json());
   active(signal);if(!guard())throw Error('The original Skills authority changed.');return response;
  };
  const session:WorkspaceSession={endpoint:options.client.endpoint,transport:{timeout:options.client.transport.timeout,extra_headers},auth:{
   headers:async()=>Object.fromEntries(fixed),refresh:async()=>{deny(order);throw new AuthenticationError('The Skills authentication changed.',{status_code:401});}
  }};
  const request=scopedCoreSession(session,null,capture)(signal);
  const scoped=scopedCoreSession(session,context.path,capture)(signal);
  let resourceAuthorId:string|undefined;
  async function verify(){
   const directory=createSessionScopeDirectory(options.client,session,capture);
   verifying=true;
   const [settingsResult,toolkitsResult,providersResult,agentsResult,selectionResult]=await Promise.allSettled([
    getSettingsApiV1SettingsGet(request()),
    listToolkitsApiV1ToolkitsGet(request()).then(result=>result.data.map(value=>parseListedToolkit(value))),
    directory.providers(signal),
    listAgentsApiV1AgentsGet(scoped()).then(result=>result.data.map(value=>parseAgent(value))),
    readScopeSelection(request,context.provider.provider_id,context.path?.scope??null),
   ]);
   verifying=false;
   if(settingsResult.status==='rejected')throw settingsResult.reason;
   const facts=raw.get('GET /api/v1/settings'),hint=principalHint(fixed);
   if(!skillsObject(facts)||!skillsObject(facts.settings)||!text(facts.tenant_name)||!text(facts.user_id)&&!hint||facts.user_id!==null&&!text(facts.user_id)||tenantHeader!==null&&facts.tenant_name!==tenantHeader)throw Error('Skills tenant and principal could not be verified.');
   const identity=JSON.stringify([facts.tenant_name,facts.user_id,hint]);if(principal&&principal!==identity){deny(order);throw Error('The original Skills principal changed. Reopen the workspace.');}
   let manage=true;
   if(toolkitsResult.status==='rejected'){
    const error=toolkitsResult.reason;
    if(error instanceof AgentFlowError&&error.status_code===403)manage=false;
    else throw error;
   }else if(!Array.isArray(raw.get('GET /api/v1/toolkits')))throw Error('Administrative access could not be verified.');
   if(providersResult.status==='rejected')throw providersResult.reason;
   const provider=providersResult.value.find(value=>value.provider_id===context.provider.provider_id);if(!provider)throw Error('The Skills provider is unavailable.');
   if(selectionResult.status==='rejected'){
    if(selectionResult.reason instanceof AgentFlowError&&[401,403].includes(selectionResult.reason.status_code??0))deny(order);
    throw selectionResult.reason;
   }
   const {rawPath,effective}=selectionResult.value;
   const resolvedPath=context.path?validateContext(provider,validateScopePath(rawPath!,provider.provider_id,context.path.scope)):null;
   const expectedPath=resolvedPath?.path??[];
   if(effective.provider_id!==provider.provider_id||effective.path.length!==expectedPath.length||effective.path.some((ref,index)=>!sameRef(ref,expectedPath[index]!)))throw Error('The effective workspace context did not match the selection.');
   if(skillsContextKey({provider,path:resolvedPath})!==contextKey)throw Error('The original Skills scope ancestry changed.');
   let authors:ReturnType<typeof parseAgent>[]=[];
   if(manage){
    if(agentsResult.status==='rejected'){
     if(agentsResult.reason instanceof AgentFlowError&&(agentsResult.reason.status_code===401||agentsResult.reason.status_code===403))deny(order);
     throw agentsResult.reason;
    }
    authors=agentsResult.value;
   }
   resourceAuthorId=findResourceAuthor(authors)?.id;
   const verifiedAccess:SkillsAccess={state:'ready',permissions:{read:true,create:manage,update:manage,delete:manage,availability:manage,authoring:manage&&Boolean(resourceAuthorId)}};
   if(order<observed&&(identity!==principal||JSON.stringify(verifiedAccess)!==JSON.stringify(access)))throw Error('Skills access verification was superseded.');
   return{identity,access:verifiedAccess};
  }
  return{request,scoped,raw,order,verify,get resourceAuthorId(){return resourceAuthorId;},allow(value:()=>boolean){allowed=value;guard=value;},get definite(){return !attempted||rejected&&!acknowledged;}};
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function run<T>(signal:AbortSignal,permission:Permission,work:(op:Operation)=>Promise<T>):Promise<T>{
  const expected=principal,started=epoch;if(!expected||!access.permissions[permission])throw Error('Skills permission is unavailable. Check the original workspace.');
  const op=await operation(signal),verified=await op.verify();if(verified.identity!==expected||epoch!==started)throw Error('The Skills owner or authority changed.');publish(verified.access,op.order);
  if(!access.permissions[permission])throw Error('You do not have permission for this Skills action.');
  const version=epoch;op.allow(()=>alive&&principal===expected&&epoch===version&&access.permissions[permission]&&!retired.has(session));
  const result=await work(op);active(signal);if(principal!==expected||epoch!==version)throw Error('The Skills authority changed before readback.');return result;
 }
 function applyPolicy<T extends Pick<SkillsRecord,'id'|'name'|'available'|'ownerScope'>>(rawEffective:unknown,rows:T[]):T[]{
  if(!context.path)return rows;const target=skillsAvailabilityTarget(context);
  const effective=skillsAvailabilityPolicy(rawEffective,target);
  return applySkillsAvailability(rows,effective,target,context.provider.levels).map((item,index)=>{
   const original=rows[index]!;
   const row={...item,availabilitySource:availabilitySource(context.path,effective,'skill',[item.id,item.name],original.available,original.ownerScope)};
   const decisions=effective.resource_decisions.filter(value=>value.resource_type==='skill'&&(value.resource_id===row.id||value.resource_id===row.name)&&value.enabled!==null);if(decisions.length>1)throw Error('Conflicting Skills availability decisions.');return decisions[0]?{...row,available:decisions[0].enabled!}:row;});
 }
 async function policy<T extends Pick<SkillsRecord,'id'|'name'|'available'|'ownerScope'>>(op:Operation,rows:T[]):Promise<T[]>{
  if(!context.path)return rows;const target=skillsAvailabilityTarget(context);
  parseEffectiveConfig((await getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...op.request(),query:{provider_id:target.provider_id,scope_type:target.scope_type,scope_id:target.scope_id}})).data);
  return applyPolicy(op.raw.get('GET /api/v1/admin/scopes/effective-config'),rows);
 }
 async function catalog(op:Operation){
  const result=await listCatalogSkillsApiV1SkillsGet({...op.request(),query:{include_unavailable:true,include_files:true}});
  return result.data.map(row=>parseSkill(row));
 }
 async function retrieve(op:Operation,id:string){const value=parseSkillDetail((await getSkillDetailApiV1SkillsSkillIdGet({...op.request(),path:{skill_id:id}})).data);if(value.id!==id&&value.name!==id)throw Error('The saved skill identity changed.');return(await policy(op,[saved(value,op.raw.get('GET /api/v1/skills/'+encoded(id)))]))[0]!;}
 async function editable(op:Operation,id:string){const row=await retrieve(op,id);if(row.source!=='User'||row.editable===false)throw Error('This skill is read-only.');return row;}
 async function write<T>(signal:AbortSignal,permission:Permission,kind:'save'|'delete'|'availability',work:(op:Operation)=>Promise<T>):Promise<T>{
  warmFlight.cancel();
  clearCaches();
  const original:{operation:Operation|null}={operation:null};
  try{return await run(signal,permission,op=>{original.operation=op;return work(op);});}
  catch(error){const rejected=original.operation?.definite??true,status=error instanceof AgentFlowError?error.status_code??null:null,outcome=rejected?'rejected':'unknown';
   if(kind==='delete')throw new SkillsDeleteError('Skill deletion '+(rejected?'was rejected.':'is not confirmed.'),outcome);
   if(kind==='availability')throw new SkillsAvailabilityError('Skills availability '+(rejected?'was rejected.':'is not confirmed.'),outcome);
   throw new SkillsSaveError(status===409?'The skill revision changed. Reload current values.':rejected?'Unable to save skill. Your draft is retained.':'The skill save is not confirmed.',status,outcome);
  }finally{clearCaches();}
 }
 function payload(value:Parameters<SkillsRepository['create']>[0],create:boolean){
  if(create&&(!value.name||!skillsNameValid(value.name))||typeof value.description!=='string'||typeof value.body!=='string'||!strings(value.tags)||!strings(value.required_tools)||!skillsObject(value.files)||Object.entries(value.files).some(([path,content])=>skillsFilePathError(path)||typeof content!=='string')||value.delete_files?.some(path=>Boolean(skillsFilePathError(path)))||!create&&!Number.isSafeInteger(value.expected_revision))throw new SkillsSaveError('Invalid skill fields or revision.',422);
  return structuredClone(value);
 }
 async function executeOpen(signal:AbortSignal){
  let op:Operation|null=null;
  try{
   op=await operation(signal,true);
   const verified=await op.verify();
   active(signal);
   principal??=verified.identity;
   publish(verified.access,op.order);
   const currentAccess=structuredClone(access);
   if(currentAccess.state!=='ready'||principal!==verified.identity)return{access:currentAccess};
   const startedEpoch=epoch,startedCacheVersion=cacheVersion;
   try{
    const values=await catalog(op),raw=op.raw.get('GET /api/v1/skills');
    if(!Array.isArray(raw)||raw.length!==values.length)throw Error('Invalid Skills catalog.');
    const rows=values.map((value,index)=>record(value,raw[index]));
    if(new Set(rows.map(row=>row.id)).size!==rows.length)throw Error('Duplicate Skills identity.');
    const resolvedRows=applyPolicy(op.raw.get('GET /api/v1/admin/scopes/effective-config'),rows);
    active(signal);
    if(op.order>=observed&&access.state==='ready'&&principal===verified.identity&&epoch===startedEpoch&&cacheVersion===startedCacheVersion){
     const snapshot=structuredClone(resolvedRows);
     cachedRows={epoch:startedEpoch,cacheVersion:startedCacheVersion,principal:verified.identity,rows:snapshot};
     initialRows={epoch:startedEpoch,cacheVersion:startedCacheVersion,principal:verified.identity,at:Date.now(),rows:structuredClone(snapshot)};
    }
    return{access:structuredClone(access),rows:resolvedRows};
   }catch(listError){
    if(signal.aborted)throw listError;
    if(listError instanceof AgentFlowError&&[401,403].includes(listError.status_code??0)){
     deny(op.order);
     throw listError;
    }
    return{access:structuredClone(access),listError};
   }
  }catch(error){
   if(!signal.aborted&&alive)publish({state:error instanceof AgentFlowError&&[401,403].includes(error.status_code??0)?'denied':'unavailable',permissions:noSkillsPermissions()},op?.order??sequence);
   throw error;
  }
 }
 const repository:SdkSkillsRepository={mode:'sdk',key,context,
  async readAccess(signal){warmFlight.cancel();let op:Operation|null=null;try{op=await operation(signal,false);const verified=await op.verify();const startedCacheVersion=cacheVersion;const values=await catalog(op),raw=op.raw.get('GET /api/v1/skills');if(!Array.isArray(raw)||raw.length!==values.length)throw Error('Invalid Skills catalog.');const rows=values.map((value,index)=>record(value,raw[index]));if(new Set(rows.map(row=>row.id)).size!==rows.length)throw Error('Duplicate Skills identity.');const resolvedRows=applyPolicy(op.raw.get('GET /api/v1/admin/scopes/effective-config'),rows);active(signal);principal??=verified.identity;publish(verified.access,op.order);if(op.order>=observed&&access.state==='ready'&&principal===verified.identity&&cacheVersion===startedCacheVersion){const snapshot=structuredClone(resolvedRows);cachedRows={epoch,cacheVersion:startedCacheVersion,principal:verified.identity,rows:snapshot};initialRows={epoch,cacheVersion:startedCacheVersion,principal:verified.identity,at:Date.now(),rows:structuredClone(snapshot)};}return structuredClone(access);}catch(error){if(!signal.aborted&&alive)publish({state:error instanceof AgentFlowError&&[401,403].includes(error.status_code??0)?'denied':'unavailable',permissions:noSkillsPermissions()},op?.order??sequence);throw error;}},
  openWorkspace(signal){
   const adopted=warmFlight.adopt(signal);
   if(adopted)return adopted;
   return executeOpen(signal);
  },
  warmUp(){
   if(!alive||retired.has(session)||retired.has(options.client)||cachedRows!==null)return;
   warmFlight.start(s=>executeOpen(s));
  },
  cachedAccess(){if(!alive||retired.has(session)||retired.has(options.client)||!principal||access.state!=='ready')return null;return structuredClone(access);},
  cachedList(){if(!alive||retired.has(session)||retired.has(options.client)||!principal||access.state!=='ready'||!cachedRows||cachedRows.epoch!==epoch||cachedRows.cacheVersion!==cacheVersion||cachedRows.principal!==principal)return null;return structuredClone(cachedRows.rows);},
  consumeInitialList(){if(!alive||retired.has(session)||retired.has(options.client)||!principal||access.state!=='ready'||!initialRows||initialRows.epoch!==epoch||initialRows.cacheVersion!==cacheVersion||initialRows.principal!==principal||Date.now()-initialRows.at>5000){initialRows=null;return null;}const rows=structuredClone(initialRows.rows);initialRows=null;return rows;},
  subscribeAccess(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  retire(){alive=false;warmFlight.cancel();epoch++;clearCaches();listeners.clear();},
  withSdk:(signal,permission,work)=>run(signal,permission,work),
  list:signal=>{
   let startedEpoch=0,startedCacheVersion=0,startedPrincipal:string|null=null;
   return run(signal,'read',async op=>{
    startedEpoch=epoch;startedCacheVersion=cacheVersion;startedPrincipal=principal;
    const values=await catalog(op),raw=op.raw.get('GET /api/v1/skills');if(!Array.isArray(raw)||raw.length!==values.length)throw Error('Invalid Skills catalog.');const rows=values.map((value,index)=>record(value,raw[index]));if(new Set(rows.map(row=>row.id)).size!==rows.length)throw Error('Duplicate Skills identity.');return policy(op,rows);
   }).then(resolvedRows=>{
    if(alive&&!retired.has(session)&&!retired.has(options.client)&&startedPrincipal&&principal===startedPrincipal&&epoch===startedEpoch&&cacheVersion===startedCacheVersion&&access.state==='ready'){
     cachedRows={epoch:startedEpoch,cacheVersion:startedCacheVersion,principal:startedPrincipal,rows:structuredClone(resolvedRows)};
     initialRows=null;
    }
    return resolvedRows;
   });
  },
  retrieve:(id,signal)=>run(signal,'read',op=>retrieve(op,id)),
  findByName:(name,signal)=>run(signal,'read',op=>retrieve(op,name)),
  content:(id,path,signal)=>run(signal,'read',async op=>{const value=parseSkillFileContent((await op.request().client.get({...op.request(),url:'/api/v1/skills/'+encoded(id)+'/files/'+path.split('/').map(encoded).join('/')})).data),raw=op.raw.get('GET /api/v1/skills/'+encoded(id)+'/files/'+path.split('/').map(encoded).join('/'));if(!skillsObject(raw)||raw.path!==path||typeof raw.content!=='string'||value.path!==path)throw Error('Skill file identity or content could not be verified.');return value.content;}),
  importPreview:(files,signal)=>run(signal,'create',async op=>{if(!Object.keys(files).length)throw Error('At least one skill file is required');parseSkillDraft((await previewSkillApiV1SkillsPreviewPost({...op.request(),body:{files}})).data);return parseSkillsImportPreview(op.raw.get('POST /api/v1/skills/preview'));}),
  create:(value,signal)=>write(signal,'create','save',async op=>{const fields=payload(value,true),result=parseSkillDetail((await createSkillApiV1SkillsPost({...op.request(),body:{...fields,name:fields.name!}})).data);return saved(result,op.raw.get('POST /api/v1/skills'));}),
  update:(id,value,signal)=>write(signal,'update','save',async op=>{const fields=payload(value,false),current=await editable(op,id);if(fields.expected_revision!==current.revision)throw new AgentFlowError('The skill revision changed.',{status_code:409});const result=parseSkillDetail((await updateSkillApiV1SkillsSkillIdPatch({...op.request(),path:{skill_id:id},body:{description:fields.description,body:fields.body,tags:fields.tags,required_tools:fields.required_tools,files:fields.files,delete_files:fields.delete_files,expected_revision:fields.expected_revision}})).data);if(result.id!==id)throw Error('Wrong saved skill identity.');return saved(result,op.raw.get('PATCH /api/v1/skills/'+encoded(id)));}),
  delete:(id,signal)=>write(signal,'delete','delete',async op=>{await editable(op,id);await deleteSkillApiV1SkillsSkillIdDelete({...op.request(),path:{skill_id:id}});}),
  exists:(id,signal)=>run(signal,'read',async op=>{try{await retrieve(op,id);return true;}catch(error){if(error instanceof AgentFlowError&&error.status_code===404)return false;throw error;}}),
  setEnabled:(id,enabled,signal)=>write(signal,'availability','availability',async op=>{if(context.path||typeof enabled!=='boolean')throw Error('Tenant availability requires the original tenant target.');parseSkillDetail((await updateSkillApiV1SkillsSkillIdPatch({...op.request(),path:{skill_id:id},body:{available:enabled}})).data);}),
  resetAvailability:(id,signal)=>write(signal,'availability','availability',async op=>{
   const target=skillsAvailabilityTarget(context);
   if(!target.path.length||!id)throw Error('A scoped skill is required.');
   await deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete({...op.request(),query:{
    ...target,path:target.path.map(ref=>ref.scope_type+':'+ref.scope_id),resource_type:'skill',resource_id:id,
   }});
  }),
  upsertBinding:(binding,signal)=>write(signal,'availability','availability',async op=>{const target=skillsAvailabilityTarget(context);if(!target.path.length||binding.provider_id!==target.provider_id||binding.provider!==target.provider_id||binding.scope_type!==target.scope_type||binding.scope_id!==target.scope_id||JSON.stringify(binding.path)!==JSON.stringify(target.path)||binding.resource_type!=='skill'||!text(binding.resource_id)||typeof binding.binding_document.enabled!=='boolean'||binding.binding_action!==(binding.binding_document.enabled?'add':'remove'))throw Error('The Skills availability target changed.');parseScopedResourceBinding((await putScopedResourceBindingApiV1AdminScopesResourceBindingsPut({...op.request(),body:{provider_id:target.provider_id,scope_type:target.scope_type,scope_id:target.scope_id,path:target.path,resource_type:'skill',resource_id:binding.resource_id,binding_action:binding.binding_action,binding_document:binding.binding_document}})).data);}),
 };
 return repository;
}
