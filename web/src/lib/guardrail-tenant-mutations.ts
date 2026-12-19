import type {TenantGuardrailUpdate} from './guardrails.ts';
import type {GuardrailDraft} from './guardrail-drafts.ts';
import type {GuardrailRecord} from './guardrails.ts';
import {guardrailSchemaFields} from './guardrail-validation.ts';
export function guardrailUpdate(record:GuardrailRecord,draft:GuardrailDraft,enabled=record.enabled):TenantGuardrailUpdate{
 return {cadence:draft.cadence,config:Object.fromEntries(guardrailSchemaFields(record).flatMap(field=>draft.config[field.key]===undefined||draft.config[field.key]===''?[]:[[field.key,draft.config[field.key]]])),enabled,model:record.evaluator_type==='llm'?draft.model:null,policy:record.evaluator_type==='llm'?draft.policy.trim():null,replacement_message:draft.replacement_message.trim()};
}
export class GuardrailWriteError extends Error{
 readonly kind:'rejected'|'uncertain';
 constructor(kind:'rejected'|'uncertain'){super(kind==='rejected'?'Guardrail update rejected.':'Guardrail outcome is unknown.');this.kind=kind;}
}
