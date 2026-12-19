import type { ScopePath } from "./responses/resources/admin_scopes.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
export const kbRecoveryActions=['retry','cancel','dismiss'] as const;
export type KbRecoveryAction=typeof kbRecoveryActions[number];
export interface KbRecoveryOperation{id:string;name:string;sourceType:string;status:string;version:number;owner:string;ownerProtocolVersion:number|null;ownerIntent:'product_global'|'selected_scope'|null;ownerScope:ScopeRef|null;canAct:boolean;allowedActions:KbRecoveryAction[];attempt:{id:string;number:number;stage:string;progressPercent:number};safeError:{category:string;message:string;diagnosticRef:string|null}|null;knowledgeBaseId:string|null;terminalIntent:string|null;createdAt:string;updatedAt:string;retentionExpiresAt:string|null}
export interface KbRecoveryResult{ack:KbRecoveryOperation;current:KbRecoveryOperation|null;readbackError:string|null}
export interface KbRecoveryRepository{readonly key:string;list(cursor:string|null,signal:AbortSignal):Promise<{items:KbRecoveryOperation[];nextCursor:string|null;owner:string}>;read(id:string,signal:AbortSignal):Promise<KbRecoveryOperation>;act(before:KbRecoveryOperation,action:KbRecoveryAction,key:string,signal:AbortSignal):Promise<KbRecoveryResult>;detach():void;retire():void}
export class KbRecoverySessionError extends Error{constructor(){super('The original creation activity session ended. Reopen this workspace.');this.name='KbRecoverySessionError';}}
export class KbRecoveryWriteError extends Error{readonly kind:'rejected'|'forbidden'|'conflict'|'uncertain';readonly current:KbRecoveryOperation|null;constructor(kind:KbRecoveryWriteError['kind'],current:KbRecoveryOperation|null=null){super(kind);this.kind=kind;this.current=current;}}
export const kbRecoveryRecord=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
const exact=(value:unknown):value is string=>typeof value==='string'&&Boolean(value)&&value===value.trim();
function text(value:unknown){if(typeof value!=='string')throw Error('Unverified creation text.');return value;}
function id(value:unknown){if(!exact(value))throw Error('Unverified creation identity.');return value;}
function integer(value:unknown){if(typeof value!=='number'||!Number.isSafeInteger(value))throw Error('Unverified creation version or progress.');return value;}
export function kbRecoveryTimestamp(value:unknown){if(!exact(value)||!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)?$/.test(value)||!Number.isFinite(Date.parse(value)))throw Error('Unverified creation timestamp.');return value;}
function nullableText(value:unknown){return value===undefined||value===null?null:text(value);}
export function sameKbRecoveryBinding(a:KbRecoveryOperation,b:KbRecoveryOperation){return a.id===b.id&&a.owner===b.owner&&a.name===b.name&&a.sourceType===b.sourceType&&a.ownerProtocolVersion===b.ownerProtocolVersion&&a.ownerIntent===b.ownerIntent&&JSON.stringify(a.ownerScope)===JSON.stringify(b.ownerScope);}
export function sameKbRecoveryIdentity(a:KbRecoveryOperation,b:KbRecoveryOperation){return sameKbRecoveryBinding(a,b)&&a.attempt.id===b.attempt.id&&a.attempt.number===b.attempt.number;}
/** Core excludes null fields on this route. Omitted ownership is never invented. */
export function parseKbRecoveryOperation(value:unknown,owner:string,scope:ScopePath|null):KbRecoveryOperation{
 if(!kbRecoveryRecord(value)||!kbRecoveryRecord(value.attempt)||!Array.isArray(value.allowed_actions)||value.allowed_actions.some(action=>typeof action!=='string'))throw Error('Unverified creation operation.');
 let ownerScope:ScopeRef|null=null;
 if(value.owner_scope!==undefined&&value.owner_scope!==null){if(!kbRecoveryRecord(value.owner_scope))throw Error('Unverified creation scope.');ownerScope={provider:id(value.owner_scope.provider),scope_type:id(value.owner_scope.scope_type),scope_id:id(value.owner_scope.scope_id)};}
 const ownerProtocolVersion=value.owner_protocol_version===undefined||value.owner_protocol_version===null?null:integer(value.owner_protocol_version),ownerIntent=value.owner_intent??null;
 if(ownerIntent!==null&&ownerIntent!=='product_global'&&ownerIntent!=='selected_scope')throw Error('Unverified creation ownership intent.');
 const version=integer(value.version),progressPercent=integer(value.attempt.progress_percent);if(progressPercent<0||progressPercent>100)throw Error('Unverified creation progress.');
 const selected=scope?.scope??null,matches=selected?ownerScope!==null&&ownerScope.provider===selected.provider&&ownerScope.scope_type===selected.scope_type&&ownerScope.scope_id===selected.scope_id:ownerScope===null;
 let safeError:KbRecoveryOperation['safeError']=null;if(value.safe_error!==undefined&&value.safe_error!==null){if(!kbRecoveryRecord(value.safe_error))throw Error('Unverified creation error.');safeError={category:text(value.safe_error.category),message:text(value.safe_error.message),diagnosticRef:nullableText(value.safe_error.diagnostic_ref)};}
 return{id:id(value.id),name:text(value.name),sourceType:text(value.source_type),status:text(value.status),version,owner,ownerProtocolVersion,ownerIntent,ownerScope,canAct:version>=1&&ownerProtocolVersion!==null&&ownerProtocolVersion>=1&&selected!==null&&matches&&ownerIntent===(selected.scope_type==='product'?'product_global':'selected_scope'),allowedActions:value.allowed_actions.filter((action):action is KbRecoveryAction=>kbRecoveryActions.some(known=>known===action)),attempt:{id:id(value.attempt.id),number:integer(value.attempt.number),stage:text(value.attempt.stage),progressPercent},safeError,knowledgeBaseId:nullableText(value.knowledge_base_id),terminalIntent:nullableText(value.terminal_intent),createdAt:kbRecoveryTimestamp(value.created_at),updatedAt:kbRecoveryTimestamp(value.updated_at),retentionExpiresAt:value.retention_expires_at==null?null:kbRecoveryTimestamp(value.retention_expires_at)};
}
