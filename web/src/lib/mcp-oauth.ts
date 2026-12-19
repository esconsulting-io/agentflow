import { routedViews } from './routed-views.ts';
import { parseMcpCredential as parseMcpCredentialResponse, parseMcpOauthFlow as parseMcpOauthStartResponse } from "./responses/mcp.ts";
import type { McpCredential as McpCredentialResponse } from "./responses/mcp.ts";
import type { McpOauthFlow as McpOauthStartResponse } from '@es-agentflow/sdk';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import type {ToolsOperationContext} from './tools-repository';

export const MCP_CALLBACK_PATH=routedViews.mcpCallback.path;
export const MCP_RETURN_PATH='/configuration/tools?section=mcp-servers';
export const MCP_TRANSACTION_KEY='agentflow.preview.mcp-oauth.transaction';
const RESULT_KEY='agentflow.preview.mcp-oauth.result';
const TTL=600000;
interface StorageBoundary{getItem(key:string):string|null;setItem(key:string,value:string):void;removeItem(key:string):void}
export interface McpOauthTransaction{
 id:string;contextKey:string;identityKey:string;serverId:string;serverName:string;
 target:ScopeRef|null;returnTo:string;createdAt:number;expiresAt:number;stateDigest:string;
}
export interface McpOauthFlash{contextKey:string;identityKey:string;serverId:string;serverName:string;message:string;tone:'status'|'alert';select:boolean;createdAt:number}
export function oauthIdentity(context:ToolsOperationContext):string{return JSON.stringify(context.host.identity??{tenantKey:'demo-tenant',principalId:'demo-user'});}
export function oauthPrincipalIdentity(context:ToolsOperationContext):string{const identity=context.host.identity??{tenantKey:'demo-tenant',principalId:'demo-user'};return JSON.stringify({tenantKey:identity.tenantKey,principalId:identity.principalId});}
export function oauthAllowed(context:ToolsOperationContext):boolean{return context.host.state==='ready'&&context.host.permissions.manage&&context.host.configurationScope!=='override';}
export function safeMcpReturn(value:string):string{
 try{const url=new URL(value,'https://workspace.invalid');if(url.origin!=='https://workspace.invalid'||url.pathname!=='/configuration/tools')return MCP_RETURN_PATH;const result=new URL(MCP_RETURN_PATH,url.origin);for(const key of ['provider','scopeType','scopeId','tenant']){const item=url.searchParams.get(key);if(item)result.searchParams.set(key,item);}return result.pathname+result.search;}catch{return MCP_RETURN_PATH;}
}
export async function oauthStateDigest(state:string):Promise<string>{const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(state));return [...new Uint8Array(bytes)].map(byte=>byte.toString(16).padStart(2,'0')).join('');}
export function readOauthStart(value:unknown):McpOauthStartResponse{
 const result=parseMcpOauthStartResponse(value);const url=new URL(result.authorization_url);
 if(url.protocol!=='https:'||url.username||url.password||!result.flow_id||!Number.isFinite(Date.parse(result.expires_at))||Date.parse(result.expires_at)<=Date.now())throw new Error('OAuth could not start. The authorization response is invalid.');
 return{authorization_url:url.toString(),flow_id:result.flow_id,expires_at:result.expires_at};
}
export function readOauthCredential(value:unknown,serverId:string,principalId:string):McpCredentialResponse{
 const item=parseMcpCredentialResponse(value);if(!item||item.server_id!==serverId||item.auth_type!=='oauth'||item.credential_scope!=='user'||item.user_id!==principalId)throw new Error('The personal credential summary could not be verified.');
 return{id:item.id,server_id:item.server_id,credential_scope:item.credential_scope,user_id:item.user_id,auth_type:item.auth_type,status:item.status,background_safe:item.background_safe,refreshable:item.refreshable,needs_reauth:item.needs_reauth,token_expires_at:item.token_expires_at,created_at:item.created_at,updated_at:item.updated_at};
}
export function readSelfOauth(value:unknown,serverId:string,principalId:string):McpCredentialResponse|null{if(!Array.isArray(value)||value.length>1)throw new Error('The personal credential summary could not be verified.');return value.length?readOauthCredential(value[0],serverId,principalId):null;}
export function principalId(context:ToolsOperationContext):string{return context.host.identity?.principalId??'demo-user';}
export function storeOauthTransaction(storage:StorageBoundary,transaction:McpOauthTransaction){storage.setItem(MCP_TRANSACTION_KEY,JSON.stringify(transaction));}
export function readOauthTransaction(storage:StorageBoundary,now=Date.now()):McpOauthTransaction|null{
 try{const raw=storage.getItem(MCP_TRANSACTION_KEY);if(!raw||raw.length>16384)return null;const t=JSON.parse(raw) as McpOauthTransaction;
  if(!t||['id','contextKey','identityKey','serverId','serverName','returnTo','stateDigest'].some(key=>typeof t[key as keyof McpOauthTransaction]!=='string'||!t[key as keyof McpOauthTransaction])||!/^[a-f0-9]{64}$/.test(t.stateDigest)||!Number.isFinite(t.createdAt)||!Number.isFinite(t.expiresAt)||t.createdAt>now+30000||t.expiresAt<=now||now-t.createdAt>TTL||t.expiresAt-t.createdAt>TTL||t.returnTo!==safeMcpReturn(t.returnTo))return null;
  if(t.target!==null&&(!t.target||['provider','scope_type','scope_id'].some(key=>typeof t.target![key as keyof ScopeRef]!=='string'||!t.target![key as keyof ScopeRef])))return null;
  return{id:t.id,contextKey:t.contextKey,identityKey:t.identityKey,serverId:t.serverId,serverName:t.serverName,target:t.target?{provider:t.target.provider,scope_type:t.target.scope_type,scope_id:t.target.scope_id}:null,returnTo:t.returnTo,createdAt:t.createdAt,expiresAt:t.expiresAt,stateDigest:t.stateDigest};
 }catch{return null;}
}
export function consumeOauthTransaction(storage:StorageBoundary,now=Date.now()){const transaction=readOauthTransaction(storage,now);try{storage.removeItem(MCP_TRANSACTION_KEY);return transaction;}catch{return null;}}
export function setOauthFlash(storage:StorageBoundary,flash:McpOauthFlash){storage.setItem(RESULT_KEY,JSON.stringify(flash));}
export function takeOauthFlash(storage:StorageBoundary):McpOauthFlash|null{const raw=storage.getItem(RESULT_KEY);storage.removeItem(RESULT_KEY);try{const f=JSON.parse(raw??'null') as McpOauthFlash;if(!f||!Number.isFinite(f.createdAt)||Date.now()-f.createdAt>TTL||f.createdAt>Date.now()+30000||typeof f.contextKey!=='string'||typeof f.identityKey!=='string'||typeof f.serverId!=='string'||typeof f.serverName!=='string'||typeof f.message!=='string'||!['status','alert'].includes(f.tone)||typeof f.select!=='boolean')return null;return{contextKey:f.contextKey,identityKey:f.identityKey,serverId:f.serverId,serverName:f.serverName,message:f.message,tone:f.tone,select:f.select,createdAt:f.createdAt};}catch{return null;}}
