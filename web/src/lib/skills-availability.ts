import { parseEffectiveConfig } from "./responses/resources/admin_scopes.ts";
import type { EffectiveConfig, ScopedResourceBinding } from "./responses/resources/admin_scopes.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import {sameRef,validateContext} from './workspace-scope.ts';
import type {WorkspaceContext} from './workspace-scope.ts';
import type {SkillsRecord} from './skills.ts';

export interface SkillsAvailabilityTarget {provider_id:string;path:ScopeRef[];scope_type:string;scope_id:string}
export interface SkillsAvailabilityBinding extends SkillsAvailabilityTarget {provider:string;resource_type:'skill';resource_id:string;binding_action:'add'|'remove';binding_document:{enabled:boolean}}
export class SkillsAvailabilityError extends Error {readonly outcome:'rejected'|'unknown';constructor(message:string,outcome:'rejected'|'unknown'){super(message);this.outcome=outcome;}}
export function skillsAvailabilityTarget(context:WorkspaceContext):SkillsAvailabilityTarget {
 const path=context.path?validateContext(context.provider,context.path):null;
 return{provider_id:context.provider.provider_id,path:path?.path.map(ref=>({...ref}))??[],scope_type:path?.scope.scope_type??'tenant',scope_id:path?.scope.scope_id??''};
}
export function skillsAvailabilityBinding(target:SkillsAvailabilityTarget,id:string,enabled:boolean):SkillsAvailabilityBinding {
 if(!id||target.scope_type==='tenant'||!target.scope_id)throw new Error('A trusted scoped target and skill identity are required.');
 return{...structuredClone(target),provider:target.provider_id,resource_type:'skill',resource_id:id,binding_action:enabled?'add':'remove',binding_document:{enabled}};
}
export function skillsAvailabilityPolicy(raw:unknown,target:SkillsAvailabilityTarget):EffectiveConfig {
 const value=parseEffectiveConfig(raw);
 if(value.provider_id!==target.provider_id||value.path.length!==target.path.length||value.path.some((ref,index)=>!sameRef(ref,target.path[index]!)))throw new Error('Availability policy does not match the selected workspace.');
 if(value.resource_bindings.some(binding=>binding.resource_type==='skill'&&!target.path.some(ref=>sameRef(ref,binding))))throw new Error('Availability binding is outside the authorized path.');
 return value;
}
export function applySkillsAvailability<T extends Pick<SkillsRecord,'id'|'name'|'available'>>(records:T[],policy:EffectiveConfig,target:SkillsAvailabilityTarget,levels:readonly {id:string;label:string}[]=[]):T[] {
 return records.map(record=>{
  let available=record.available,label='Tenant default',tone:'neutral'|'info'|'warning'='neutral',scopeDetail='';
  for(const binding of policy.resource_bindings){
   if(binding.resource_type.trim().toLowerCase()!=='skill'||binding.resource_id!==record.id&&binding.resource_id!==record.name)continue;
   const enabled=bindingEnabled(binding);if(enabled===null)continue;available=enabled;
   label=binding.scope_type==='product'?'Product override':binding.scope_type==='hq'?'HQ Account override':binding.scope_type==='account'?'Account override':binding.scope_type==='department'?'Department override':`${levels.find(level=>level.id===binding.scope_type)?.label??binding.scope_type} override`;
   tone=binding.scope_type===target.scope_type&&binding.scope_id===target.scope_id?'info':'warning';scopeDetail=`${binding.scope_type}:${binding.scope_id}`;
  }
  return{...record,available,scopeLabel:target.path.length?label:undefined,scopeTone:tone,scopeDetail};
 });
}
function bindingEnabled(binding:ScopedResourceBinding):boolean|null{
 if(typeof binding.binding_document.enabled==='boolean')return binding.binding_document.enabled;
 const action=binding.binding_action.trim().toLowerCase();return['add','enable'].includes(action)?true:['remove','disable'].includes(action)?false:null;
}
