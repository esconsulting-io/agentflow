import { discoverTenants } from './standalone-access.ts';
import { hasSessionAuthorization, isLocalSession } from "./local-session.ts";
import { hostedTenantContext, readTenantAdmin } from "./hosted-tenant.ts";
import { parseBatchJob, parseBatchOutput } from "./responses/evaluations.ts";
import {
 getSettingsApiV1SettingsGet, getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet,
 getBatchStatusApiV1BatchesBatchIdGet, getBatchOutputApiV1BatchesBatchIdOutputGet,
} from '@es-agentflow/sdk';
import {coreSession,type WorkspaceSession} from './core-session.ts';
import {scopeSelectionHeaders,validateScopePath} from './scoped-sdk.ts';
import {KbAvailabilitySessionError,type KbAvailabilityWriteError,kbAvailabilityRecord,parseKbAvailabilitySnapshot} from './kb-availability.ts';
const retired=new WeakSet<WorkspaceSession>();
const identityText=(value:unknown):value is string=>typeof value==='string'&&Boolean(value)&&value===value.trim()&&!/[\u0000-\u001f\u007f]/.test(value);
export function retireSdkKbCatalogSession(session:WorkspaceSession){retired.add(session);}
/** One frozen original actor, tenant and scope for each metadata/source operation. */
export function createSdkKbCatalogSession(options:{client:WorkspaceSession;session:WorkspaceSession;providerId:string;scope:Parameters<typeof validateScopePath>[0]|null;fetch?:typeof fetch}){
 const scope=options.scope?validateScopePath(options.scope,options.providerId):null,tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,accepting=true,pending=0,owner:string|null=null;
 function retire(){accepting=false;live=false;lifetime.abort();}function detach(){accepting=false;if(pending===0)retire();}
 function active(signal:AbortSignal){if(!live||retired.has(options.session)||retired.has(options.client))throw new KbAvailabilitySessionError();signal.throwIfAborted();}
 async function track<T>(signal:AbortSignal,run:()=>Promise<T>):Promise<T>{active(signal);if(!accepting)throw new KbAvailabilitySessionError();pending++;try{return await run();}finally{pending--;if(!accepting&&pending===0)retire();}}
 async function operation(signal:AbortSignal){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);if(!hasSessionAuthorization(options.client, headers)||new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new KbAvailabilitySessionError();}
  let dispatched=false,rejection:KbAvailabilityWriteError['kind']|null=null;
  const fetcher:typeof fetch=async(input,init)=>{active(signal);const method=(init?.method??'GET').toUpperCase();const writing=!['GET','HEAD','OPTIONS'].includes(method);if(writing)dispatched=true;const response=await(options.fetch??fetch)(input,{...init,cache:'no-store',signal:AbortSignal.any([signal,lifetime.signal,...(init?.signal?[init.signal]:[])])});if(response.status===401){retire();throw new KbAvailabilitySessionError();}if(writing&&response.status>=400&&response.status<500&&![408,425,429].includes(response.status))rejection=response.status===403?'forbidden':response.status===409?'conflict':'rejected';active(signal);return response;};
  function forTenant(selected: string|null, scoped: boolean) {
   const fixed=new Headers(options.client.transport.extra_headers);
   for(const key of [...fixed.keys()]) if(key.startsWith('x-agentflow-scope-')||key==='x-agentflow-tenant')fixed.delete(key);
   if(selected!==null)fixed.set('x-agentflow-tenant',selected);
   if(scoped)Object.entries(scopeSelectionHeaders(scope)).forEach(([key,value])=>fixed.set(key,value));
   headers.forEach((value,key)=>fixed.set(key,value));
   return coreSession(options.client.endpoint,fixed,options.client.transport.timeout,AbortSignal.any([signal,lifetime.signal]),async req=>{
    const wireHeaders=new Headers(req.headers);
    const multipart=wireHeaders.get('content-type')?.startsWith('multipart/form-data');
    const body=multipart?await req.formData():req.body?await req.text():undefined;
    if(multipart)wireHeaders.delete('content-type');
    const response=await fetcher(req.url,{method:req.method,headers:wireHeaders,signal:req.signal,body});
    if(!response.ok)throw Object.assign(new Error('Knowledge base request failed.'),{status_code:response.status,body:await response.json().catch(()=>null),response});
    return response;
   });
  }
  async function listTenants():Promise<unknown>{
   const identity = new Headers(headers);
   for (const name of [...identity.keys()]) if (name === 'x-agentflow-tenant' || name.startsWith('x-agentflow-scope-')) identity.delete(name);
   return discoverTenants(path => fetcher(options.client.endpoint + '/api/v1' + path,
     {headers:identity, method:'GET', redirect:'error'}), signal);
  }
  const coreTenant=isLocalSession(options.client)||hostedTenantContext(options.client)!==null;
  const [settings,authority]:unknown[]=await Promise.all([
   getSettingsApiV1SettingsGet(forTenant(tenant,true)()).then(result=>result.data),
   coreTenant?readTenantAdmin(forTenant(tenant,false)()):listTenants(),
  ]);active(signal);
  if(!kbAvailabilityRecord(settings)||!identityText(settings.user_id)||!identityText(settings.tenant_name)){retire();throw new KbAvailabilitySessionError();}const identity=JSON.stringify([settings.tenant_name,settings.user_id]);if(tenant!==null&&settings.tenant_name!==tenant||owner!==null&&owner!==identity){retire();throw new KbAvailabilitySessionError();}owner=identity;
  const tenants=coreTenant?[{tenant:settings.tenant_name,role:authority===true?'admin':'member'}]:authority;
  if(!Array.isArray(tenants)||tenants.some(value=>!kbAvailabilityRecord(value)||!identityText(value.tenant)||!['admin','member'].includes(String(value.role)))||new Set(tenants.map(value=>value.tenant)).size!==tenants.length)throw Error('Current tenant authority could not be verified.');const admin=tenants.some(value=>value.tenant===settings.tenant_name&&value.role==='admin');
  const request=forTenant(settings.tenant_name,true);
  const batches={
   async retrieve(id:string){return parseBatchJob((await getBatchStatusApiV1BatchesBatchIdGet({...request(),path:{batch_id:id}})).data);},
   async output(id:string,query:{limit:number}){return parseBatchOutput((await getBatchOutputApiV1BatchesBatchIdOutputGet({...request(),path:{batch_id:id},query:{format:'json',offset:0,...query},parseAs:'json'})).data);},
  };
  const parse=(raw:unknown)=>{active(signal);const value=parseKbAvailabilitySnapshot(raw,identity,admin,scope);if(scope&&(value.ownerScope===null?value.scopeRelation!=='tenant':!scope.path.some(ref=>ref.provider===value.ownerScope?.provider&&ref.scope_type===value.ownerScope.scope_type&&ref.scope_id===value.ownerScope.scope_id))){retire();throw new KbAvailabilitySessionError();}return value;};
  const readRaw=async(id:string)=>{const raw:unknown=(await getKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdGet({...request(),path:{knowledge_base_id:id}})).data,value=parse(raw);if(value.id!==id)throw Error('Knowledge base identity did not match.');return{raw,value};};const read=async(id:string)=>(await readRaw(id)).value;return{request,batches,parse,read,readRaw,scope,assertActive:()=>active(signal),owner:identity,get outcome(){return rejection??(dispatched?'uncertain':'rejected');}};
 }
 async function run<T>(signal:AbortSignal,work:(captured:Awaited<ReturnType<typeof operation>>)=>Promise<T>):Promise<T>{return track(signal,async()=>{try{const result=await work(await operation(signal));active(signal);return result;}catch(error){active(signal);throw error;}});}
 return{key:crypto.randomUUID(),scope,active,run,detach,retire};
}
