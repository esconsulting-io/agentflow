import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import { KNOWLEDGE_BASE_SCOPE_RELATIONS, type KnowledgeBaseScopeRelation } from './responses/knowledge-bases.ts';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
export interface KbAvailabilitySnapshot{id:string;name:string;source:'system'|'custom';available:boolean;editable:boolean;ownerScope:ScopeRef|null;scopeRelation:KnowledgeBaseScopeRelation;updatedAt:string|null;agents:{id:string;name:string}[];owner:string;canChange:boolean}
export interface KbAvailabilityResult{ack:KbAvailabilitySnapshot;current:KbAvailabilitySnapshot|null;readbackError:string|null}
export interface KbAvailabilityRepository{readonly key:string;read(id:string,signal:AbortSignal):Promise<KbAvailabilitySnapshot>;change(before:KbAvailabilitySnapshot,available:boolean,signal:AbortSignal):Promise<KbAvailabilityResult>;detach():void;retire():void}
export class KbAvailabilitySessionError extends Error{constructor(){super('The original knowledge base availability session ended. Reopen this workspace.');}}
export class KbAvailabilityWriteError extends Error{readonly kind:'rejected'|'forbidden'|'conflict'|'uncertain';readonly current:KbAvailabilitySnapshot|null;constructor(kind:KbAvailabilityWriteError['kind'],current:KbAvailabilitySnapshot|null=null){super(kind);this.kind=kind;this.current=current;}}
export function sameKbAvailabilityBinding(a:KbAvailabilitySnapshot,b:KbAvailabilitySnapshot){return a.id===b.id&&a.name===b.name&&a.source===b.source&&a.owner===b.owner&&JSON.stringify(a.ownerScope)===JSON.stringify(b.ownerScope);}
export const kbAvailabilityRecord=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
function exact(value:unknown){if(typeof value!=='string'||!value||value!==value.trim())throw Error('Unverified knowledge base metadata.');return value;}
export function parseKbAvailabilitySnapshot(value:unknown,owner:string,admin:boolean,scope:ScopePath|null):KbAvailabilitySnapshot{
 if(!kbAvailabilityRecord(value)||typeof value.available!=='boolean'||typeof value.editable!=='boolean'||!['system','custom'].includes(String(value.source))||!Array.isArray(value.agents)||!('owner_scope'in value)||!('updated_at'in value))throw Error('Unverified knowledge base availability.');
 const source=value.source;if(source!=='system'&&source!=='custom')throw Error('Unverified catalog source.');const scopeRelation=KNOWLEDGE_BASE_SCOPE_RELATIONS.find(relation=>relation===value.scope_relation);if(!scopeRelation)throw Error('Unverified catalog scope.');
 let ownerScope:ScopeRef|null=null;if(value.owner_scope!==null){if(!kbAvailabilityRecord(value.owner_scope))throw Error('Unverified knowledge base owner.');ownerScope={provider:exact(value.owner_scope.provider),scope_type:exact(value.owner_scope.scope_type),scope_id:exact(value.owner_scope.scope_id)};}
 let updatedAt:string|null=null;if(value.updated_at!==null){updatedAt=exact(value.updated_at);if(!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)?$/.test(updatedAt)||!Number.isFinite(Date.parse(updatedAt)))throw Error('Unverified knowledge base observation.');}
 const agents=value.agents.map(agent=>{if(!kbAvailabilityRecord(agent))throw Error('Unverified assigned agent.');return{id:exact(agent.id),name:exact(agent.name)};});if(new Set(agents.map(agent=>agent.id)).size!==agents.length)throw Error('Duplicate assigned agent identity.');
 const selected=scope?.scope,manageable=selected?ownerScope!==null&&ownerScope.provider===selected.provider&&ownerScope.scope_type===selected.scope_type&&ownerScope.scope_id===selected.scope_id:ownerScope===null;
 return{id:exact(value.id),name:exact(value.name),source,available:value.available,editable:value.editable,ownerScope,scopeRelation,updatedAt,agents,owner,canChange:admin&&value.editable&&manageable};
}
