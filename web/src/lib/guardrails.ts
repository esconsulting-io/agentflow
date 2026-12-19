import type { GuardrailDetail } from "./responses/guardrails.ts";
import type { GuardrailUpdateRequest } from '@es-agentflow/sdk';
import type { GuardrailCreateRequest } from '@es-agentflow/sdk';
export type TenantGuardrailUpdate = Required<Pick<GuardrailUpdateRequest,'policy'|'model'|'replacement_message'|'config'|'cadence'>> & {replacement_message:string;config:NonNullable<GuardrailUpdateRequest['config']>;cadence:'every_turn'|'first_message';enabled?:boolean};
import type {GuardrailEffective} from './guardrail-scope.ts';
import type {WorkspaceContext} from './workspace-scope';
export type GuardrailRecord=GuardrailDetail & {label:string;enabled:boolean;allowed_models:string[];is_custom:boolean};
export interface GuardrailsHost {
 state:'ready'|'target-selection'|'checking-tenant'|'provisioning'|'verification-error';
 canManageTenant:boolean|null;
 list:boolean;
 update:boolean;
 scopeWrite:boolean;
 identity:string;
 operationsUrl?:'/demo/guardrails/manage.json';
}
export interface GuardrailModel {id:string;label:string;provider:string;disabled?:boolean;disabledReason?:string}
export interface GuardrailOperationState {status:'idle'|'saving'|'error'|'unconfirmed';error:string;availabilityIntent?:boolean}
export interface GuardrailsRepository {
 readonly mode?:'demo'|'live';
 readonly key?:string;
 subscribeHost?(listener:(host:GuardrailsHost)=>void):()=>void;
 cachedHost?(context:WorkspaceContext):GuardrailsHost|null;
 cachedSnapshot?(context:WorkspaceContext):{records:GuardrailRecord[];models:GuardrailModel[];effective:GuardrailEffective|null}|null;
 hostAndSnapshot?(context:WorkspaceContext,signal:AbortSignal,options?:{force?:boolean}):Promise<{host:GuardrailsHost;records?:GuardrailRecord[];models?:GuardrailModel[];effective?:GuardrailEffective;listError?:unknown}>;
 warmUp?():void;
 retire?():void;
 host(context:WorkspaceContext,signal:AbortSignal):Promise<GuardrailsHost>;
 list(context:WorkspaceContext,signal:AbortSignal):Promise<GuardrailRecord[]>;
 models(context:WorkspaceContext,signal:AbortSignal):Promise<GuardrailModel[]>;
 createModels?(context:WorkspaceContext,signal:AbortSignal):Promise<GuardrailModel[]>;
 create?(context:WorkspaceContext,request:GuardrailCreateRequest,signal:AbortSignal):Promise<GuardrailRecord>;
 update(context:WorkspaceContext,id:string,update:TenantGuardrailUpdate,signal:AbortSignal):Promise<GuardrailRecord>;
 effective(context:WorkspaceContext,signal:AbortSignal):Promise<GuardrailEffective>;
 binding(context:WorkspaceContext,id:string,enabled:boolean|null,signal:AbortSignal):Promise<void>;
}
export const guardrailsPath='/configuration/guardrails';
export function guardrailsContextKey(context:WorkspaceContext){return JSON.stringify(['preview',context.provider.provider_id,...(context.path?.path??[]).map(r=>[r.provider,r.scope_type,r.scope_id])]);}
export function isRecord(value:unknown):value is Record<string,unknown>{return Boolean(value&&typeof value==='object'&&!Array.isArray(value));}
export function parseGuardrailsHost(value:unknown):GuardrailsHost {
 if(!isRecord(value)||!['ready','target-selection','checking-tenant','provisioning','verification-error'].includes(String(value.state))||!(value.canManageTenant===null||typeof value.canManageTenant==='boolean')||['list','update','scopeWrite'].some(k=>typeof value[k]!=='boolean')||typeof value.identity!=='string'||!value.identity||value.operationsUrl!==undefined&&value.operationsUrl!=='/demo/guardrails/manage.json')throw new Error('Invalid guardrail workspace.');
 return value as unknown as GuardrailsHost;
}
export function parseGuardrails(value:unknown):GuardrailRecord[]{
 if(!isRecord(value)||!Array.isArray(value.guardrails))throw new Error('Invalid guardrail response.');
 const ids=new Set<string>();
 for(const record of value.guardrails){
 if(!isRecord(record)||typeof record.id!=='string'||!record.id||ids.has(record.id)||['label','description','replacement_message','default_replacement_message'].some(k=>typeof record[k]!=='string')||['enabled','available','is_custom'].some(k=>typeof record[k]!=='boolean')||!['llm','deterministic'].includes(String(record.evaluator_type))||!['prompt','response'].includes(String(record.stage))||!['blocking','background'].includes(String(record.execution_mode))||!['every_turn','first_message'].includes(String(record.cadence))||['policy','model','default_policy','default_model'].some(k=>record[k]!==null&&typeof record[k]!=='string')||!Array.isArray(record.allowed_models)||!record.allowed_models.every(x=>typeof x==='string')||!isRecord(record.config)||!isRecord(record.default_config)||!isRecord(record.config_schema)||!isRecord(record.config_schema.properties)||!Array.isArray(record.config_schema.required)||!record.config_schema.required.every(k=>typeof k==='string'))throw new Error('Invalid guardrail record.');
 ids.add(record.id);
 }
 return structuredClone(value.guardrails) as GuardrailRecord[];
}
