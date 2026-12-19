import { parseEffectiveConfig, parseScopedResourceBinding } from "./responses/resources/admin_scopes.ts";
import type { EffectiveConfig, ScopedResourceBinding } from "./responses/resources/admin_scopes.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import type {WorkspaceContext} from './workspace-scope.ts';
import {sameRef,validateContext} from './workspace-scope.ts';
export interface ToolsScopeTarget{provider_id:string;scope_type:string;scope_id:string;path:ScopeRef[]}
export type ToolsResourceType='tool'|'mcp_server'|'integration';
export interface ToolsScopeResource{type:ToolsResourceType;id:string;name:string;defaultEnabled:boolean}
export function toolsScopeTarget(context?:WorkspaceContext):ToolsScopeTarget|null{
 if(!context?.path)return null;const path=validateContext(context.provider,context.path);
 return{provider_id:context.provider.provider_id,scope_type:path.scope.scope_type,scope_id:path.scope.scope_id,path:path.path.map(ref=>({...ref}))};
}
export function readToolsPolicy(value:unknown,target:ToolsScopeTarget):EffectiveConfig{
 const result=parseEffectiveConfig(value);
 if(result.provider_id!==target.provider_id||result.path.length!==target.path.length||result.path.some((ref,index)=>!sameRef(ref,target.path[index]!)))throw new Error('Effective policy does not match the selected workspace. Refresh before changing availability.');
 const owner=(item:{provider:string;scope_type:string;scope_id:string})=>target.path.some(ref=>sameRef(ref,item));
 const decisions=[...result.resource_decisions,...result.tool_decisions.filter(item=>!result.resource_decisions.some(resource=>resource.resource_type==='tool'&&resource.resource_id===item.resource_id)).map(item=>({...item,version:'v1' as const,registered:false as const,strategy:null}))];
 const seen=new Set<string>();for(const item of decisions){const key=item.resource_type+':'+item.resource_id;if(!owner(item)||seen.has(key)||item.enabled!==null&&typeof item.enabled!=='boolean')throw new Error('Effective resource ownership could not be verified.');seen.add(key);}
 const document=(value:ScopedResourceBinding['binding_document']):ScopedResourceBinding['binding_document']=>typeof value.enabled==='boolean'?{enabled:value.enabled}:{};
 return{provider_id:result.provider_id,path:result.path,config:{},sources:[],tool_decisions:[],resource_bindings:result.resource_bindings.filter(owner).map(item=>({...item,binding_document:document(item.binding_document)})),resource_decisions:decisions.map(item=>({...item,binding_document:document(item.binding_document)}))};
}
export function readLeafBinding(value:unknown,target:ToolsScopeTarget,type:ToolsResourceType,id:string):ScopedResourceBinding{
 const result=parseScopedResourceBinding(value);if(result.provider!==target.provider_id||result.scope_type!==target.scope_type||result.scope_id!==target.scope_id||result.resource_type!==type||result.resource_id!==id)throw new Error('Saved binding identity could not be verified.');return{...result,binding_document:{enabled:result.binding_document.enabled===true}};
}
