import type {GuardrailRecord} from './guardrails.ts';
import {isRecord} from './guardrails.ts';
import type {GuardrailDraft} from './guardrail-drafts';
import type {ConfigurationFormConfiguration} from '@esconsulting-io/acorn-ui-vue';
export const showsGuardrailFailure=(record:GuardrailRecord)=>record.stage==='prompt'||record.execution_mode==='blocking';
export function guardrailSchemaFields(record:GuardrailRecord){
 const properties=record.config_schema.properties as Record<string,unknown>,required=record.config_schema.required as string[];
 return Object.entries(properties).flatMap(([key,value])=>!isRecord(value)||!['integer','string'].includes(String(value.type))?[]:[{key,type:value.type as 'integer'|'string',title:typeof value.title==='string'?value.title:key,description:typeof value.description==='string'?value.description:undefined,minimum:typeof value.minimum==='number'?value.minimum:undefined,required:required.includes(key)}]);
}
export function guardrailValidation(record:GuardrailRecord,draft:GuardrailDraft):Record<string,string>{
 const errors:Record<string,string>={};
 if(record.evaluator_type==='llm'){
 if(!draft.model.trim())errors.model='Model is required.';else if(record.allowed_models.length&&!record.allowed_models.includes(draft.model))errors.model='Choose one of the allowed models.';
 if(!draft.policy.trim())errors.policy='Policy is required.';
 }
 for(const field of guardrailSchemaFields(record)){
 const value=draft.config[field.key],key='config:'+field.key;
 if(value===undefined||value===''){if(field.required)errors[key]=`${field.title} is required.`;}
 else if(field.type==='integer'){if(typeof value!=='number'||!Number.isInteger(value))errors[key]=`${field.title} must be an integer.`;else if(field.minimum!==undefined&&value<field.minimum)errors[key]=`${field.title} must be at least ${field.minimum}.`;}
 else if(typeof value!=='string')errors[key]=`${field.title} must be text.`;else if(field.required&&!value.trim())errors[key]=`${field.title} is required.`;
 }
 if(showsGuardrailFailure(record)&&!draft.replacement_message.trim())errors.replacement_message='Blocked response is required.';
 return errors;
}
export function guardrailFormConfiguration(record:GuardrailRecord,draft:GuardrailDraft):ConfigurationFormConfiguration {
 const failureMessage = {
  key: 'replacement_message',
  kind: 'multiline',
  label: 'Failure message',
  fieldLayout: 'vertical',
  width: 'full',
  helpText: record.stage === 'response'
   ? 'Shown only if the agent cannot produce a passing response after correction attempts.'
   : 'Shown when this guardrail blocks the prompt.',
 } as const;
 const fields:ConfigurationFormConfiguration['fields']=[{key:'cadence',kind:'select',label:'Cadence',options:[{value:'every_turn',label:'Every turn'},{value:'first_message',label:'First message'}]},...(record.evaluator_type==='llm'?[{key:'policy',kind:'multiline' as const,label:'Policy'}]:[]),...guardrailSchemaFields(record).map(field=>({key:'config:'+field.key,kind:field.type==='integer'?'integer' as const:'text' as const,label:field.title,helpText:field.description,required:field.required,...(field.type==='integer'?{min:field.minimum}:{})})),...(showsGuardrailFailure(record)?[failureMessage]:[])];
 const values=(current:GuardrailDraft)=>Object.fromEntries(fields.map(f=>[f.key,f.key.startsWith('config:')?String(current.config[f.key.slice(7)]??''):String(current[f.key as keyof GuardrailDraft]??'')]));
 return {fields,values:values(draft),defaults:values({...draft,cadence:record.cadence,config:record.config,policy:record.policy??'',replacement_message:record.replacement_message})};
}
export function guardrailFormDraft(record:GuardrailRecord,draft:GuardrailDraft,values:Record<string,string|boolean>):GuardrailDraft{
 const config={...draft.config};
 for(const field of guardrailSchemaFields(record)){const raw=String(values['config:'+field.key]??'');if(raw==='')delete config[field.key];else config[field.key]=field.type==='integer'?Number(raw):raw;}
 return {...draft,config,cadence:values.cadence as GuardrailDraft['cadence'],policy:String(values.policy??draft.policy),replacement_message:String(values.replacement_message??draft.replacement_message)};
}

export function guardrailSchemaUnsupported(record:GuardrailRecord):boolean{
 const schema=record.config_schema,properties=schema.properties as Record<string,unknown>;
 if(schema.type!==undefined&&schema.type!=='object'||schema.additionalProperties!==undefined&&schema.additionalProperties!==false)return true;
 const rootKeys=new Set(['type','properties','required','additionalProperties','title','description','$schema']);
 if(Object.keys(schema).some(key=>!rootKeys.has(key))||(schema.required as string[]).some(key=>!(key in properties)))return true;
 for(const [key,value] of Object.entries(properties)){
 if(!isRecord(value)||!['integer','string'].includes(String(value.type))||Object.keys(value).some(k=>!['type','title','description','minimum'].includes(k))||value.minimum!==undefined&&(value.type!=='integer'||typeof value.minimum!=='number'))return true;
 for(const config of [record.config,record.default_config]){const saved=config[key];if(saved!==undefined&&saved!==''&&(value.type==='integer'?typeof saved!=='number':typeof saved!=='string'))return true;}
 }
 return Object.keys(record.config).some(key=>!(key in properties))||Object.keys(record.default_config).some(key=>!(key in properties));
}
