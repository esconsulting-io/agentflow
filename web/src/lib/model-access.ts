import { routedViews } from './routed-views.ts';
import type { LlmAdminConfigurationList, LlmAdminModelOption, LlmAdminModelOptions } from "./responses/models.ts";
export const modelAccessPath=routedViews.modelAccess.path;
export const defaultEmbeddingModel='openai/text-embedding-3-small';
export type ModelAccessConfiguration={[K in keyof LlmAdminConfigurationList as K extends 'default_reflection_model'|'resolved_reflection_model'?never:K]:LlmAdminConfigurationList[K]};
export type ModelAccessCatalog=LlmAdminModelOptions;
export type ModelAccessModel=LlmAdminModelOption;
export interface ModelAccessHost {tenantId:string;clientEpoch:string;canManageTenant:boolean|null;state:'ready'|'target-selection'|'checking-tenant'|'verification-error';capabilities:Record<string,boolean>;capabilityEpoch?:string}
const fallbackProviders=[['openai','OpenAI'],['anthropic','Anthropic'],['google','Google Gemini'],['xai','xAI'],['bedrock','Amazon Bedrock']] as const;
export function flattenModelCatalog(catalog:ModelAccessCatalog):ModelAccessModel[]{const seen=new Set<string>();return [...catalog.agentflow_catalog_models,...catalog.byo_credential_models].filter(m=>!seen.has(m.id)&&Boolean(seen.add(m.id)));}
export function providerOptions(config:ModelAccessConfiguration){const options=config.provider_options.filter(p=>p.provider_type==='llm');return options.length?options:fallbackProviders.map(([provider,display_name])=>({provider,display_name,provider_type:'llm',category:'',env_vars:[],description:'',platform_configured:false}));}
export function parseModelAccessHost(value:unknown):ModelAccessHost{
 const x=value as ModelAccessHost;if(!x||typeof x.tenantId!=='string'||!x.tenantId.trim()||x.tenantId!==x.tenantId.trim()||typeof x.clientEpoch!=='string'||!x.clientEpoch.trim()||x.clientEpoch!==x.clientEpoch.trim()||![true,false,null].includes(x.canManageTenant)||!['ready','target-selection','checking-tenant','verification-error'].includes(x.state))throw new Error('Invalid model access workspace.');const capabilities=x.capabilities??{};if(!capabilities||typeof capabilities!=='object'||Array.isArray(capabilities)||Object.values(capabilities).some(v=>typeof v!=='boolean')||x.capabilityEpoch!==undefined&&(typeof x.capabilityEpoch!=='string'||!x.capabilityEpoch.trim()||x.capabilityEpoch!==x.capabilityEpoch.trim()))throw new Error('Invalid model access capabilities.');return {tenantId:x.tenantId,clientEpoch:x.clientEpoch,state:x.state,canManageTenant:x.canManageTenant,capabilities:{...capabilities},...(x.capabilityEpoch!==undefined?{capabilityEpoch:x.capabilityEpoch}:{})};
}
export function parseModelAccessConfiguration(value:unknown):ModelAccessConfiguration{
 const x=value as ModelAccessConfiguration;
 if(!x||!['platform','byo'].includes(x.mode)||!Array.isArray(x.configurations)||!Array.isArray(x.provider_options)||!(x.default_decision_model===undefined||x.default_decision_model===null||typeof x.default_decision_model==='string')||!(x.available_decision_models===undefined||Array.isArray(x.available_decision_models)&&x.available_decision_models.every(v=>typeof v==='string'))||!['allowed_models','enabled_models','available_chat_models','enabled_embedding_models','disabled_providers'].every(k=>Array.isArray(x[k])&&(x[k] as unknown[]).every(v=>typeof v==='string'))||x.configurations.some(c=>!c.uuid||!c.provider||!Array.isArray(c.allowed_models)||typeof c.has_custom_key!=='boolean')||x.provider_options.some(p=>!p.provider||!p.display_name||!p.provider_type))throw new Error('Invalid model access configuration.');return {mode:x.mode,configurations:x.configurations.map(parseModelAccessProvider),allowed_models:[...x.allowed_models],enabled_models:[...x.enabled_models],available_chat_models:[...x.available_chat_models],enabled_embedding_models:[...x.enabled_embedding_models],disabled_providers:[...x.disabled_providers],helper_models:structuredClone(x.helper_models??{}),resolved_helper_models:structuredClone(x.resolved_helper_models),default_model:x.default_model,resolved_default_model:x.resolved_default_model,available_image_generation_models:[...x.available_image_generation_models],default_image_generation_model:x.default_image_generation_model,...(x.default_decision_model===undefined?{}:{default_decision_model:x.default_decision_model}),...(x.available_decision_models===undefined?{}:{available_decision_models:[...x.available_decision_models]}),resolved_image_generation_model:x.resolved_image_generation_model,provider_options:x.provider_options.map(p=>({provider:p.provider,display_name:p.display_name,provider_type:p.provider_type,category:p.category,env_vars:[...(p.env_vars??[])],description:p.description,platform_configured:p.platform_configured}))};
}
export function parseModelAccessCatalog(value:unknown):ModelAccessCatalog{
 const x=value as ModelAccessCatalog;if(!x||![x.agentflow_catalog_models,x.byo_credential_models].every(v=>Array.isArray(v)&&v.every(m=>m&&typeof m.id==='string'&&m.id&&typeof m.provider==='string'&&typeof m.name==='string'&&typeof m.category==='string')))throw new Error('Invalid model catalog.');return structuredClone(x);
}
export type ModelEmbeddingPolicy='provider-allowlist'|'tenant-selection';
export function tenantEmbeddingCovered(config:ModelAccessConfiguration,catalog:ModelAccessCatalog,keyedProviders:ReadonlySet<string>):boolean{
 return catalog.byo_credential_models.some(model=>model.category==='embedding'&&config.enabled_embedding_models.includes(model.id)&&keyedProviders.has(model.provider));
}
export interface ModelProviderRow {id:string;name:string;status:string;models:string}
export function modelProviderRows(config:ModelAccessConfiguration,catalog:ModelAccessCatalog):ModelProviderRow[]{
 const models=config.mode==='platform'?platformChatModels(catalog):flattenModelCatalog(catalog);
 return providerOptions(config).map(p=>{const saved=config.configurations.find(c=>c.provider===p.provider),choices=models.filter(m=>m.provider===p.provider),on=!config.disabled_providers.includes(p.provider);return{id:p.provider,name:p.display_name,status:config.mode==='platform'?(on?'On':'Off'):(saved?.has_custom_key?'Saved':'Missing'),models:config.mode==='platform'?`${on?choices.filter(m=>platformChatEligible(m)&&config.enabled_models.includes(m.id)).length:0}/${choices.length} enabled`:`${saved?.allowed_models.length??0} enabled`};});
}
export interface ExternalProviderRow {id:string;name:string;tenant:string;platform:string}
export function externalProviderRows(config:ModelAccessConfiguration):ExternalProviderRow[]{return config.provider_options.filter(p=>p.provider_type==='external').map(p=>{const c=config.configurations.find(c=>c.provider===p.provider);return{id:p.provider,name:p.display_name,tenant:c?.has_custom_key?`Override${c.key_last_four?' '+c.key_last_four:''}`:'Default',platform:p.platform_configured?'Available':'Missing'};});}
export function platformChatModels(catalog:ModelAccessCatalog|null):ModelAccessModel[]{const seen=new Set<string>();return(catalog?.agentflow_catalog_models??[]).filter(m=>m.category==='chat'&&!seen.has(m.id)&&Boolean(seen.add(m.id)));}
export const platformChatEligible=(model:ModelAccessModel)=>model.available===true&&model.provider_accessible===true;
export function modelUnavailabilityReason(model:ModelAccessModel):string{
 const reasons=[model.available!==true?model.availability_reason??'Unavailable in this workspace.':null,model.provider_accessible!==true?model.provider_access_reason??'Platform access is unavailable.':null]
  .filter((reason):reason is string=>typeof reason==='string'&&reason.trim().length>0).map(reason=>reason.trim());
 return [...new Set(reasons)].join(' ');
}

export function parseModelAccessProvider(value:unknown):ModelAccessConfiguration['configurations'][number]{
 const x=value as ModelAccessConfiguration['configurations'][number];if(!x||typeof x.uuid!=='string'||!x.uuid||typeof x.provider!=='string'||!Array.isArray(x.allowed_models)||!x.allowed_models.every(id=>typeof id==='string')||typeof x.has_custom_key!=='boolean')throw new Error('Invalid saved provider.');
 return{uuid:x.uuid,provider:x.provider,provider_type:x.provider_type,has_custom_key:x.has_custom_key,allowed_models:[...x.allowed_models],key_last_four:typeof x.key_last_four==='string'&&x.key_last_four.length>0&&x.key_last_four.length<=4&&x.key_last_four.trim()===x.key_last_four&&!/[\u0000-\u001f\u007f]/.test(x.key_last_four)?x.key_last_four:null,auth_mode:x.auth_mode,aws_region:x.aws_region,is_active:x.is_active};
}
