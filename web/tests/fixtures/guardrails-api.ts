import type { GuardrailRecord as TenantGuardrailSetting } from "../../src/lib/guardrails.ts";
export function guardrailRecord(overrides:Partial<TenantGuardrailSetting>={}):TenantGuardrailSetting {
 return {id:'pii_detection',label:'PII detection',description:'Detect sensitive information in prompts.',stage:'prompt',execution_mode:'blocking',evaluator_type:'llm',policy:'Do not disclose personal data.',default_policy:'Protect personal information.',replacement_message:'Please remove personal information.',default_replacement_message:'This request contains sensitive information.',model:'openai/mini',default_model:'openai/standard',enabled:true,default_enabled:false,cadence:'every_turn',available:false,available_models:['openai/mini','openai/standard'],allowed_models:['openai/mini','openai/standard','anthropic/sonnet'],is_custom:false,config:{},default_config:{},config_schema:{type:'object',properties:{},required:[]},...overrides} as TenantGuardrailSetting;
}
export function guardrailsSeed(){return {
 host:{state:'ready',canManageTenant:true as boolean|null,list:true,update:true,scopeWrite:true,identity:'atlas-session',operationsUrl:'/demo/guardrails/manage.json'},
 guardrails:[guardrailRecord(),guardrailRecord({id:'adherence_detection',label:'Adherence detection',description:'Check response policy.',stage:'response',execution_mode:'background',enabled:false,available:true}),guardrailRecord({id:'maximum_response_length',label:'Maximum response length',description:'Limit response size.',stage:'response',evaluator_type:'deterministic',model:null,default_model:null,policy:null,default_policy:null,allowed_models:[],available_models:[],config:{max_characters:2000},default_config:{max_characters:1500},config_schema:{type:'object',properties:{max_characters:{type:'integer',title:'Maximum characters',description:'Counted as Unicode code points.',minimum:1}},required:['max_characters']}})],
 models:[{id:'openai/mini',label:'Mini',provider:'OpenAI'},{id:'openai/standard',label:'Standard',provider:'OpenAI'},{id:'anthropic/sonnet',label:'Sonnet',provider:'Anthropic',disabled:true,disabledReason:'Provider is unavailable.'}],
 effective:{resource_bindings:[] as Record<string,unknown>[],resource_decisions:[] as Record<string,unknown>[]}
};}
export function guardrailsDeferred(){let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return {promise,resolve};}
export function guardrailsApi(){
 const seed=guardrailsSeed(),failure=new Map<string,number>(),malformed=new Set<string>(),createModels=['openai/mini','openai/standard'];
 const calls:{view:string;method:string;body:any;context:string}[]=[];
 const api={...seed,failure,malformed,calls,beforeRead:async(_view:string,_context:string)=>{},beforeWrite:async(_operation:string,_body:any)=>{},reject:'',unknown:'',
 inspect:()=>structuredClone(api.guardrails),
 async read(view:string,context:string){calls.push({view,method:'GET',body:null,context});await api.beforeRead(view,context);if(failure.has(view))return {status:failure.get(view)!,value:null};const value=view==='list'?{guardrails:api.guardrails}:view==='host'?api.host:view==='models'?api.models:view==='create-models'?{models:createModels}:api.effective;return {status:200,value:malformed.has(view)?{invalid:true}:structuredClone(value)};},
 async command(operation:string,body:any,context:string){calls.push({view:operation,method:'POST',body:structuredClone(body),context});await api.beforeWrite(operation,body);if(api.reject===operation)return {status:422,value:{message:'Fixture rejected this change.'}};if(api.unknown!==operation+'-unapplied'){
 if(operation==='tenant-update')api.guardrails=api.guardrails.map(r=>r.id===body.id?{...r,...structuredClone(body.update)}:r);
 if(operation==='tenant-create'){const request=body.request,id=request.name.trim().toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_|_$/g,'')||'custom_guardrail';const created=guardrailRecord({id,label:request.name.trim(),description:request.description??'',stage:request.stage,execution_mode:request.execution_mode,evaluator_type:'llm',policy:request.policy,model:request.model,replacement_message:request.replacement_message,cadence:request.cadence??'every_turn',enabled:true,available:true,is_custom:true,allowed_models:[request.model],available_models:[request.model]});api.guardrails=[...api.guardrails,created];}
 if(operation==='binding-put'){api.effective.resource_bindings=api.effective.resource_bindings.filter(r=>!(r.resource_id===body.id&&r.context===context));api.effective.resource_bindings.push({resource_type:'guardrail',resource_id:body.id,binding_action:body.enabled?'add':'remove',binding_document:{enabled:body.enabled},scope_type:body.scopeType,scope_id:body.scopeId,context});}
 if(operation==='binding-delete')api.effective.resource_bindings=api.effective.resource_bindings.filter(r=>!(r.resource_id===body.id&&r.scope_type===body.scopeType&&r.scope_id===body.scopeId));
 }
 if(api.unknown.startsWith(operation))return {status:504,value:{message:'Outcome unknown.'}};
 return {status:200,value:operation==='tenant-update'?structuredClone(api.guardrails.find(r=>r.id===body.id)):operation==='tenant-create'?structuredClone(api.guardrails.at(-1)):{accepted:true}};
 }};return api;
}
