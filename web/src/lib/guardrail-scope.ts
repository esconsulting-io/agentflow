import {isRecord} from './guardrails.ts';
import type {GuardrailRecord} from './guardrails.ts';
import type {WorkspaceContext} from './workspace-scope.ts';
export interface GuardrailBinding {resourceId:string;resourceType:string;scopeType?:string;scopeId?:string;provider?:string;enabled:boolean|null;action:string}
export interface GuardrailEffective {history?:GuardrailBinding[];bindings:GuardrailBinding[]}
export interface GuardrailScopeStatus {source?:import('./resource-availability.ts').AvailabilitySource;label:string;detail:string;local:boolean}
function field(row:Record<string,unknown>,...keys:string[]){for(const key of keys)if(typeof row[key]==='string')return row[key] as string;return undefined;}
function binding(value:unknown):GuardrailBinding|null{
 if(!isRecord(value))return null;const resourceId=field(value,'resource_id','resourceId','resource'),resourceType=field(value,'resource_type','resourceType','type'),scopeType=field(value,'scope_type','scopeType'),scopeId=field(value,'scope_id','scopeId');if(!resourceId||!resourceType||!field(value,'path')&&!(scopeType&&scopeId))return null;
 const config=isRecord(value.binding_document)?value.binding_document:isRecord(value.config)?value.config:{},action=(field(value,'binding_action','bindingAction','action','binding')??'add').trim().toLowerCase();
 const enabled=typeof value.enabled==='boolean'?value.enabled:typeof config.enabled==='boolean'?config.enabled:['remove','disable'].includes(action)?false:['add','enable'].includes(action)?true:null;
 return {resourceId,resourceType:resourceType.trim().toLowerCase(),scopeType,scopeId,provider:field(value,'provider_id','providerId','provider'),enabled,action};
}
export function parseGuardrailEffective(value:unknown):GuardrailEffective{
 if(!isRecord(value))throw new Error('Invalid guardrail effective configuration.');
 const raw=value.resource_bindings??value.resourceBindings??value.bindings??value.items??value.results,decisions=value.resource_decisions??value.resourceDecisions??[];
 if(!Array.isArray(raw)||!Array.isArray(decisions))throw new Error('Invalid guardrail effective configuration.');
 const parsed=raw.map(binding).filter((b):b is GuardrailBinding=>b!==null),resolved=decisions.map(binding).filter((b):b is GuardrailBinding=>b!==null),keys=new Set(resolved.map(b=>b.resourceType+'\0'+b.resourceId));
 return {history:parsed,bindings:[...parsed.filter(b=>!keys.has(b.resourceType+'\0'+b.resourceId)),...resolved]};
}
export function guardrailScopeOverlay(records:GuardrailRecord[],effective:GuardrailEffective,context:WorkspaceContext){
 const values=new Map<string,GuardrailBinding>();for(const b of effective.bindings)if(b.resourceType==='guardrail')values.set(b.resourceId,b);
 const statuses:Record<string,GuardrailScopeStatus>={};
 const rows=records.map(record=>{const b=values.get(record.id),target=context.path?.scope,local=Boolean(b&&target&&b.scopeType===target.scope_type&&b.scopeId===target.scope_id),type=b?.scopeType;const path=context.path;
 const name=(id?:string,type?:string)=>path?.segments?.find(s=>s.ref.scope_id===id&&s.ref.scope_type===type)?.display_name||id||'Tenant';
 const ancestor=path?.path?.slice(0,-1).reverse().map(ref=>effective.history?.find(item=>item.resourceType==='guardrail'&&item.resourceId===record.id&&item.scopeId===ref.scope_id&&item.scopeType===ref.scope_type&&item.enabled!==null)).find(Boolean);
 const parent=local?ancestor:b;
 statuses[record.id]={source:{createdIn:'Tenant',target:name(target?.scope_id,target?.scope_type),local,parent:{name:name(parent?.scopeId,parent?.scopeType),enabled:parent?.enabled??record.available}},label:!type||type==='tenant'?'Tenant default':`${type==='hq'?'HQ Account':type[0].toUpperCase()+type.slice(1)} override`,detail:b?.scopeId?`${b.provider??context.provider.provider_id}:${type}:${b.scopeId}`:'Tenant default',local};return b?.enabled===null||b?.enabled===undefined?record:{...record,available:b.enabled};});
 return {records:rows,statuses};
}
