import type { ScopeRef } from "./responses/resources/admin_scopes.ts";
import type{WorkspaceContext}from'./workspace-scope.ts';
import{sameRef}from'./workspace-scope.ts';
import{skillsAvailabilityTarget}from'./skills-availability.ts';
export const skillsPermissionNames=['read','create','update','delete','availability','authoring']as const;
export type SkillsPermissions=Record<typeof skillsPermissionNames[number],boolean>;
export type SkillsAccessState='ready'|'target-selection'|'checking'|'provisioning'|'unavailable'|'denied';
export interface SkillsAccess{state:SkillsAccessState;permissions:SkillsPermissions}
export const noSkillsPermissions=():SkillsPermissions=>({read:false,create:false,update:false,delete:false,availability:false,authoring:false});
export function parseSkillsAccess(raw:unknown,context:WorkspaceContext):SkillsAccess{
 if(!raw||typeof raw!=='object'||Array.isArray(raw))throw new Error('Invalid Skills access.');const value=raw as Record<string,unknown>,target=skillsAvailabilityTarget(context);
 const explicitDemo=value.kind==='skills-access-demo-v1';
 if(!explicitDemo&&(value.provider_id!==target.provider_id||!Array.isArray(value.path)||value.path.length!==target.path.length||value.path.some((ref,index)=>!ref||typeof ref!=='object'||!sameRef(ref as ScopeRef,target.path[index]!))))throw new Error('Skills access does not match the trusted workspace.');
 if(!['ready','target-selection','checking','provisioning','unavailable','denied'].includes(String(value.state)))throw new Error('Invalid Skills access state.');
 const state=value.state as SkillsAccessState;if(state!=='ready')return{state,permissions:noSkillsPermissions()};
 const rawPermissions=value.permissions as Record<string,unknown>|null;if(!rawPermissions||typeof rawPermissions!=='object'||skillsPermissionNames.some(key=>typeof rawPermissions[key]!=='boolean'))throw new Error('Skills permissions are unresolved.');
 const permissions=Object.fromEntries(skillsPermissionNames.map(key=>[key,rawPermissions[key]]))as SkillsPermissions;
 return{state:permissions.read?'ready':'denied',permissions};
}
export async function readDemoSkillsAccess(context:WorkspaceContext,signal:AbortSignal):Promise<SkillsAccess>{
 const target=skillsAvailabilityTarget(context);signal.throwIfAborted();const response=await fetch('/demo/skills-access.json?'+new URLSearchParams({provider:target.provider_id,scopeType:target.scope_type,scopeId:target.scope_id,path:JSON.stringify(target.path)}),{signal,cache:'no-store'});if(!response.ok)throw new Error('Skills access unavailable.');const raw:unknown=await response.json();signal.throwIfAborted();return parseSkillsAccess(raw,context);
}
