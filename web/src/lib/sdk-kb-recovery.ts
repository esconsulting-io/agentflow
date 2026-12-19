import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import {coreSession} from './core-session.ts';
import {getSettingsApiV1SettingsGet} from '@es-agentflow/sdk';
import {scopeSelectionHeaders,validateScopePath} from './scoped-sdk.ts';
import {KbRecoverySessionError,KbRecoveryWriteError,kbRecoveryActions,kbRecoveryRecord,kbRecoveryTimestamp,parseKbRecoveryOperation,sameKbRecoveryBinding,sameKbRecoveryIdentity,type KbRecoveryRepository,type KbRecoveryOperation,type KbRecoveryAction,type KbRecoveryResult} from './kb-recovery.ts';
const retired=new WeakSet<WorkspaceSession>();
export function retireSdkKbRecoverySession(session:WorkspaceSession){retired.add(session);}
export function createSdkKbRecoveryRepository(options:{client:WorkspaceSession;session:WorkspaceSession;providerId:string;scope:ScopePath|null;fetch?:typeof fetch}):KbRecoveryRepository{
 const scope=options.scope?validateScopePath(options.scope,options.providerId):null,tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let live=true,accepting=true,pending=0,owner:string|null=null;
 function retire(){accepting=false;live=false;lifetime.abort();}
 function detach(){accepting=false;if(pending===0)retire();}
 async function track<T>(signal:AbortSignal,run:()=>Promise<T>):Promise<T>{active(signal);if(!accepting)throw new KbRecoverySessionError();pending++;try{return await run();}finally{pending--;if(!accepting&&pending===0)retire();}}
 function active(signal:AbortSignal){if(!live||retired.has(options.session)||retired.has(options.client))throw new KbRecoverySessionError();signal.throwIfAborted();}
 async function operation(signal:AbortSignal){
  active(signal);const headers=new Headers(await options.client.auth.headers());active(signal);if(!hasSessionAuthorization(options.client, headers)){retire();throw new KbRecoverySessionError();}if(new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new KbRecoverySessionError();}
  let dispatched=false,rejection:KbRecoveryWriteError['kind']|null=null;
  const fetcher:typeof fetch=async(input,init)=>{active(signal);const method=(init?.method??'GET').toUpperCase();if(method!=='GET')dispatched=true;const response=await(options.fetch??fetch)(input,{...init,cache:'no-store',signal:AbortSignal.any([signal,lifetime.signal,...(init?.signal?[init.signal]:[])])});if(response.status===401){retire();throw new KbRecoverySessionError();}if(method!=='GET'&&[400,403,404,409,413,415,422].includes(response.status))rejection=response.status===403?'forbidden':response.status===409?'conflict':'rejected';active(signal);return response;};
  const selectedHeaders=new Headers(Object.fromEntries(Object.entries(options.client.transport.extra_headers)
   .filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-'))));
  Object.entries(scopeSelectionHeaders(scope)).forEach(([key,value])=>selectedHeaders.set(key,value));
  headers.forEach((value,key)=>selectedHeaders.set(key,value));
  const request=coreSession(options.client.endpoint,selectedHeaders,options.client.transport.timeout,
   AbortSignal.any([signal,lifetime.signal]),async req=>fetcher(req.url,{
    method:req.method,headers:req.headers,signal:req.signal,body:req.body?await req.text():undefined,
   }));
  const sdk=request().client;
  const settings=(await getSettingsApiV1SettingsGet(request())).data;active(signal);if(!kbRecoveryRecord(settings)||typeof settings.user_id!=='string'||!settings.user_id||typeof settings.tenant_name!=='string'||!settings.tenant_name)throw Error('Creation ownership could not be verified.');const identity=JSON.stringify([settings.tenant_name,settings.user_id]);if(tenant!==null&&settings.tenant_name!==tenant||owner!==null&&owner!==identity){retire();throw new KbRecoverySessionError();}owner=identity;
  const parse=(value:unknown)=>{active(signal);return parseKbRecoveryOperation(value,identity,scope);};
  const readable=(raw:unknown)=>{const value=parse(raw),expected=scope?.scope??null,sameScope=value.ownerScope===null?expected===null:value.ownerScope.provider===expected?.provider&&value.ownerScope.scope_type===expected?.scope_type&&value.ownerScope.scope_id===expected?.scope_id,known=value.ownerProtocolVersion!==null&&value.ownerIntent!==null;if(value.ownerScope!==null&&!sameScope||known&&(!sameScope||value.ownerIntent!==(expected?expected.scope_type==='product'?'product_global':'selected_scope':null))){retire();throw new KbRecoverySessionError();}return value;};
  const read=async(id:string)=>{const value=readable((await sdk.get({...request(),url:'/api/v1/knowledge-base-operations/{id}',path:{id}})).data);if(value.id!==id)throw Error('Creation identity did not match.');return value;};
  return{sdk,request,parse,read,readable,owner:identity,get outcome(){return rejection??(dispatched?'uncertain':'rejected');}};
 }
 async function act(before:KbRecoveryOperation,action:KbRecoveryAction,key:string,signal:AbortSignal):Promise<KbRecoveryResult>{
  active(signal);if(!before.canAct||!kbRecoveryActions.includes(action)||!before.allowedActions.includes(action)||!key||key!==key.trim())throw new KbRecoveryWriteError('rejected');let op:Awaited<ReturnType<typeof operation>>|null=null;
  try{op=await operation(signal);if(op.owner!==before.owner){retire();throw new KbRecoverySessionError();}const current=await op.read(before.id);if(!current.canAct||!sameKbRecoveryIdentity(before,current)||current.version!==before.version||!current.allowedActions.includes(action))throw new KbRecoveryWriteError('conflict',current);
   const ack=op.parse((await op.sdk.post({...op.request(),url:'/api/v1/knowledge-base-operations/{id}/{action}',path:{id:before.id,action},headers:{'Idempotency-Key':key,'Content-Type':'application/json'},body:{expected_version:before.version}})).data);if(!ack.canAct||!sameKbRecoveryBinding(before,ack)||ack.version<before.version)throw new KbRecoveryWriteError('uncertain');
   let checked:KbRecoveryOperation|null=null,readbackError:string|null=null;try{checked=await op.read(before.id);if(checked.version<ack.version||!sameKbRecoveryBinding(ack,checked))throw Error('Unverified creation observation.');}catch{active(signal);checked=null;readbackError='Action accepted. The latest operation state could not be verified.';}active(signal);return{ack,current:checked,readbackError};
  }catch(error){active(signal);if(error instanceof KbRecoveryWriteError)throw error;throw new KbRecoveryWriteError(op?.outcome??'rejected');}
 }
 return{key:crypto.randomUUID(),retire,detach,act:(before,action,key,signal)=>track(signal,()=>act(before,action,key,signal)),async read(id,signal){return track(signal,async()=>{try{const op=await operation(signal);return await op.read(id);}catch(error){active(signal);throw error;}});},async list(cursor,signal){return track(signal,async()=>{try{const op=await operation(signal),raw:unknown=(await op.sdk.get({...op.request(),url:'/api/v1/knowledge-base-operations',query:{limit:25,...(cursor?{cursor}: {})}})).data;active(signal);if(!kbRecoveryRecord(raw)||!Array.isArray(raw.items))throw Error('Unverified creation activity list.');const items=raw.items.map(op.readable);if(new Set(items.map(item=>item.id)).size!==items.length)throw Error('Duplicate creation identity.');const nextCursor=raw.next_cursor==null?null:kbRecoveryTimestamp(raw.next_cursor);if(nextCursor!==null&&nextCursor===cursor)throw Error('Creation activity paging did not advance.');return{items,nextCursor,owner:op.owner};}catch(error){active(signal);throw error;}});}};
}
