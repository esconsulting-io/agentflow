import { legacyHierarchy } from "./standalone-access.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import {
 createMemoryEndpointApiV1MemoriesPost, deleteMemoryEndpointApiV1MemoriesMemoryIdDelete,
 getMemoryEndpointApiV1MemoriesMemoryIdGet, getSettingsApiV1SettingsGet, listMemoriesApiV1MemoriesGet,
} from '@es-agentflow/sdk';
import {coreSession,type WorkspaceSession} from './core-session.ts';
import {readFailure,readResponseError} from './read-recovery.ts';
import {toRaw} from 'vue';
import {scopedHeaders} from './scoped-sdk.ts';
import {validateContext,type WorkspaceContext} from './workspace-scope.ts';
import {MemoryCatalogSessionError,MemoryDeleteError,parseSavedMemory,parseMemoryPage,type MemoryCatalogRepository} from './memory-catalog.ts';
import {MemoryCreationError,memoryCreationValidation} from './memory-creation.ts';
import type {SavedMemory} from './memory-catalog.ts';
const retiredSessions=new WeakSet<object>();
export function retireSdkMemoryCatalogSession(session:object){retiredSessions.add(session);}
export function createSdkMemoryCatalogRepository(options:{client:WorkspaceSession;session:object;context:WorkspaceContext;fetch?:typeof fetch}):MemoryCatalogRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});if(context.path)context.path=validateContext(context.provider,context.path);
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,owner:string|null=null,retirementError=new MemoryCatalogSessionError();
 function retire(error=new MemoryCatalogSessionError()){live=false;retirementError=error;lifetime.abort();}
 function active(signal:AbortSignal){signal.throwIfAborted();if(!live)throw retirementError;if(retiredSessions.has(options.session)||retiredSessions.has(options.client))throw new MemoryCatalogSessionError();}
 async function operation(signal:AbortSignal){
  active(signal);const fixed={...await options.client.auth.headers()},extra_headers={...options.client.transport.extra_headers};active(signal);
  if(!hasSessionAuthorization(options.client, new Headers(fixed))||new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw retirementError;}
  let dispatched=false;
  const headers=new Headers(scopedHeaders(extra_headers,context.path));
  for(const [name,value] of Object.entries(fixed))headers.set(name,value);
  const request=coreSession(options.client.endpoint,headers,options.client.transport.timeout,AbortSignal.any([signal,lifetime.signal]), async req=>{
   const body=req.body?await req.text():undefined;
   active(signal);
   if(req.method==='DELETE'||req.method==='POST')dispatched=true;
   const response=await (options.fetch??fetch)(req.url,{method:req.method,headers:req.headers,body,cache:'no-store',signal:req.signal});
   active(signal);
   if(response.status===401||response.status===403){
    const body:unknown=response.status===403?await response.json().catch(()=>null):null;
    const required=new URL(req.url).pathname.includes('/api/v1/memories')&&body&&typeof body==='object'&&'detail'in body&&body.detail==='A verified selected scope is required for personal Wiki and Memory.';
    retire(new MemoryCatalogSessionError(required?'scope-required':'session',legacyHierarchy(context.provider)));throw retirementError;
   }
   if(!response.ok)throw readResponseError('The memory request failed.',response);
   return response;
  });
  const {data:facts}=await getSettingsApiV1SettingsGet(request()).catch(error=>{active(signal);throw error;});
  active(signal);
  if(facts&&typeof facts==='object'&&'user_id'in facts&&facts.user_id===null){retire(new MemoryCatalogSessionError('shared'));throw retirementError;}
  if(!facts||typeof facts!=='object'||!('user_id'in facts)||typeof facts.user_id!=='string'||!facts.user_id||!('tenant_name'in facts)||typeof facts.tenant_name!=='string'||!facts.tenant_name||tenant!==null&&facts.tenant_name!==tenant){retire();throw retirementError;}
  const identity=JSON.stringify([facts.tenant_name,facts.user_id]);if(owner!==null&&identity!==owner){retire();throw retirementError;}owner=identity;
  return{request,get dispatched(){return dispatched;}};
 }
 return{key:crypto.randomUUID(),retire,
  async list(filter,cursor,signal){const op=await operation(signal);try{const {data}=await listMemoriesApiV1MemoriesGet({...op.request(),query:{scope:filter.scope,kind:filter.kind??undefined,limit:25,...(cursor===null?{}:{after:cursor})}});active(signal);return parseMemoryPage(data,filter,cursor);}catch(error){active(signal);throw error;}},
  async read(id,signal){if(!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id))throw Error('Invalid memory identity.');const op=await operation(signal);try{const {data}=await getMemoryEndpointApiV1MemoriesMemoryIdGet({...op.request(),path:{memory_id:id}});active(signal);const memory=parseSavedMemory(data);if(memory.id!==id)throw Error('The selected memory identity changed.');return memory;}catch(error){active(signal);if(readFailure(error).status===404)return null;throw error;}},
  async create(draft,signal){
   const request=Object.freeze({...draft});if(memoryCreationValidation(request))throw new MemoryCreationError('not-started');let op:Awaited<ReturnType<typeof operation>>|null=null,receipt:SavedMemory|null=null;
   try{const access=await operation(signal);const catalog=await listMemoriesApiV1MemoriesGet({...access.request(),query:{scope:'user',limit:1}});active(signal);parseMemoryPage(catalog.data,{scope:'user',kind:null},null,1);op=await operation(signal);const {data}=await createMemoryEndpointApiV1MemoriesPost({...op.request(),body:{kind:request.kind,content:request.content}});active(signal);const ack=parseSavedMemory(data);if(ack.scope!=='user'||ack.agent_id!==null||ack.source_conversation_id!==null||ack.valid_until!==null||ack.kind!==request.kind||ack.content!==request.content)throw new MemoryCreationError('uncertain');receipt=ack;const current=await this.read(receipt.id,signal);if(current&&(current.scope!=='user'||current.agent_id!==null))throw new MemoryCreationError('uncertain',receipt);return{receipt,current};}
   catch(error){active(signal);if(error instanceof MemoryCatalogSessionError)throw error;if(!op?.dispatched)throw new MemoryCreationError('not-started');const rejected=!receipt&&[400,404,409,422].includes(readFailure(error).status??0);throw new MemoryCreationError(rejected?'rejected':'uncertain',receipt);}
  },
  async remove(before,signal){
   let op:Awaited<ReturnType<typeof operation>>|null=null;let acknowledged=false;
   try{const current=await this.read(before.id,signal);if(!current)return{state:'absent'};if(JSON.stringify(current)!==JSON.stringify(before))return{state:'changed',memory:current};op=await operation(signal);await deleteMemoryEndpointApiV1MemoriesMemoryIdDelete({...op.request(),path:{memory_id:before.id}});active(signal);acknowledged=true;const memory=await this.read(before.id,signal);return memory?{state:'present',memory}:{state:'absent'};}
   catch(error){active(signal);if(error instanceof MemoryCatalogSessionError)throw error;if(!op?.dispatched)throw new MemoryDeleteError('not-started');const rejected=!acknowledged&&[400,404,409,422].includes(readFailure(error).status??0);throw new MemoryDeleteError(rejected?'rejected':'uncertain');}
  },
 };
}
