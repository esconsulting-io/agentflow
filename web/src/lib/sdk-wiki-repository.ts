import { legacyHierarchy } from './standalone-access.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import {
 deleteWikiPageEndpointApiV1WikiPageDelete, getSettingsApiV1SettingsGet, getWikiPageEndpointApiV1WikiPageGet,
 listWikiTreeEndpointApiV1WikiTreeGet, saveWikiPageEndpointApiV1WikiPagePut, searchWikiEndpointApiV1WikiSearchGet,
} from '@es-agentflow/sdk';
import { parseWikiPage, parseWikiTreeList, parseWikiSearchResult } from "./responses/wiki.ts";
import {coreSession,type WorkspaceSession} from './core-session.ts';
import {readFailure,readResponseError} from './read-recovery.ts';
import {toRaw} from 'vue';
import {scopedHeaders} from './scoped-sdk.ts';
import {validateContext,type WorkspaceContext} from './workspace-scope.ts';
import {WikiSessionChangedError,WikiWriteError,type WikiPage,type WikiRepository} from './wiki.ts';

const retiredSessions=new WeakSet<object>();
export function retireSdkWikiSession(session:object){retiredSessions.add(session);}
export function createSdkWikiRepository(options:{client:WorkspaceSession;session:object;context:WorkspaceContext;fetch?:typeof fetch}):WikiRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});if(context.path)context.path=validateContext(context.provider,context.path);
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let retired=false,owner:string|null=null,retirementError=new WikiSessionChangedError();
 function retire(reason=new WikiSessionChangedError()){retired=true;retirementError=reason;lifetime.abort();}
 function active(signal:AbortSignal){if(retired)throw retirementError;if(retiredSessions.has(options.session))throw new WikiSessionChangedError();signal.throwIfAborted();}
 async function checked<T>(signal:AbortSignal,operation:()=>Promise<T>):Promise<T>{active(signal);try{const value=await operation();active(signal);return value;}catch(error){active(signal);throw error;}}
 async function client(signal:AbortSignal){
  active(signal);const auth=await options.client.auth.headers();active(signal);const fixed={...auth},extra_headers={...options.client.transport.extra_headers};
  if(!hasSessionAuthorization(options.client, new Headers(fixed))||new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new WikiSessionChangedError();}
  const capture:typeof fetch=async(input,init)=>{
   active(signal);const response=await(options.fetch??fetch)(input,{...init,cache:'no-store',signal:AbortSignal.any([signal,lifetime.signal,...(init?.signal?[init.signal]:[])])});active(signal);
   const path=new URL(typeof input==='string'?input:input instanceof URL?input:input.url).pathname;
   if(response.status===401||response.status===403){
    const body:unknown=response.status===403&&path.includes('/api/v1/wiki/')?await response.clone().json().catch(()=>null):null;
    const selectedScopeRequired=Boolean(body&&typeof body==='object'&&'detail'in body&&body.detail==='A verified selected scope is required for personal Wiki and Memory.');
    retire(new WikiSessionChangedError(selectedScopeRequired?'scope-required':'session-ended',legacyHierarchy(context.provider)));throw retirementError;
   }
   if(response.ok&&path.endsWith('/api/v1/wiki/page')&&(init?.method??'GET')!=='DELETE'){
    const data=await response.clone().json();
    if(!data||typeof data!=='object'||typeof data.path!=='string'||typeof data.content!=='string'||typeof data.created_at!=='string'||!data.created_at.includes('T')||!Number.isFinite(Date.parse(data.created_at))||typeof data.updated_at!=='string'||!data.updated_at.includes('T')||!Number.isFinite(Date.parse(data.updated_at)))throw Error('Invalid Wiki page response.');
   }
   return response;
  };
  const headers=new Headers(scopedHeaders(extra_headers,context.path));
  for(const [name,value] of Object.entries(fixed))headers.set(name,value);
  const request=coreSession(options.client.endpoint,headers,options.client.transport.timeout,signal,async req=>{
   const response=await capture(req.url,{headers:req.headers,method:req.method,signal:req.signal,body:req.body?await req.text():undefined});
   if(!response.ok)throw readResponseError('The Wiki request failed.',response);
   return response;
  });
  const {data:facts}=await checked(signal,()=>getSettingsApiV1SettingsGet(request()));
  if(!facts||typeof facts!=='object'||!('user_id'in facts)||typeof facts.user_id!=='string'||!facts.user_id||!('tenant_name'in facts)||typeof facts.tenant_name!=='string'||!facts.tenant_name||tenant!==null&&facts.tenant_name!==tenant){retire();throw new WikiSessionChangedError();}
  const identity=JSON.stringify([facts.tenant_name,facts.user_id]);if(owner!==null&&identity!==owner){retire();throw new WikiSessionChangedError();}owner=identity;return request;
 }
 function writeError(error:unknown):never{if(error instanceof WikiSessionChangedError)throw error;const status=readFailure(error).status;if(status&&[400,404,409,422].includes(status))throw new WikiWriteError(status===409?'conflict':'rejected');throw new WikiWriteError('uncertain');}
 async function writeClient(signal:AbortSignal){try{return await client(signal);}catch(error){if(error instanceof WikiSessionChangedError)throw error;throw new WikiWriteError('rejected');}}
 async function readWith(request:ReturnType<typeof coreSession>,path:string,signal:AbortSignal):Promise<WikiPage|null>{
  try{const value=parseWikiPage((await checked(signal,()=>getWikiPageEndpointApiV1WikiPageGet({...request(),query:{path}}))).data);if(value.path!==path)throw Error('Wiki page identity changed.');return{path:value.path,content:value.content,created_at:value.created_at,updated_at:value.updated_at};}
  catch(error){if(readFailure(error).status===404)return null;throw error;}
 }
 return{key:crypto.randomUUID(),retire,
  async list(query,cursor,signal){const request=await client(signal);
   if(query.trim()){const page=parseWikiSearchResult((await checked(signal,()=>searchWikiEndpointApiV1WikiSearchGet({...request(),query:{query,cursor:cursor??undefined,limit:25}}))).data);if(page.has_more&&page.next_cursor===cursor)throw Error('Wiki search did not advance.');return{entries:page.matches.map((item,index)=>({key:JSON.stringify([cursor,item.path,item.line_number,item.match_type,index]),path:item.path,updated_at:null,snippet:item.snippet})),nextCursor:page.next_cursor};}
   const page=parseWikiTreeList((await checked(signal,()=>listWikiTreeEndpointApiV1WikiTreeGet({...request(),query:{cursor:cursor??undefined,limit:25}}))).data);if(page.has_more&&page.next_cursor===cursor)throw Error('Wiki catalog did not advance.');if(new Set(page.entries.map(item=>item.path)).size!==page.entries.length)throw Error('Wiki catalog contains duplicate paths.');return{entries:page.entries.map(item=>({key:item.path,path:item.path,updated_at:item.kind==='page'?item.updated_at:null})),nextCursor:page.next_cursor};
  },
  async read(path,signal){return readWith(await client(signal),path,signal);},
  async save(before,draft,signal){const request=await writeClient(signal);if(before&&before.path!==draft.path)throw new WikiWriteError('rejected');try{const saved=parseWikiPage((await checked(signal,()=>saveWikiPageEndpointApiV1WikiPagePut({...request(),body:{path:draft.path,content:draft.content,...(before?{expected_updated_at:before.updated_at}:{})}}))).data);if(saved.path!==draft.path)throw Error('Wiki save identity changed.');}catch(error){writeError(error);}},
  async remove(page,signal){const request=await writeClient(signal);try{await checked(signal,()=>deleteWikiPageEndpointApiV1WikiPageDelete({...request(),query:{path:page.path,expected_updated_at:page.updated_at}}));}catch(error){writeError(error);}},
 };
}
