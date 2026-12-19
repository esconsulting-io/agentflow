import { parseIntegration } from "./responses/integrations.ts";
import type { Integration } from "./responses/integrations.ts";
import type { IntegrationConfigureOptions } from "./responses/resources/integrations.ts";
import type { CustomApiIntegrationCreateRequest as CustomApiIntegrationCreateOptions, CustomApiIntegrationUpdateRequest as CustomApiIntegrationUpdateOptions } from '@es-agentflow/sdk';
import type {ToolsHost} from './tools-workspace';
import {ToolsOperationError} from './tool-settings.ts';

export type IntegrationAuth=CustomApiIntegrationCreateOptions['auth_type'];
export type IntegrationField='name'|'slug'|'url'|'header'|'key';
export type IntegrationFieldErrors=Partial<Record<IntegrationField,string>>;
export interface IntegrationDraft{name:string;slug:string;url:string;header:string;key:string;auth:IntegrationAuth;slugEdited:boolean}
export class IntegrationValidationError extends ToolsOperationError{
 readonly fields:IntegrationFieldErrors;
 constructor(fields:IntegrationFieldErrors){super('Check the integration fields.');this.fields=fields;}
}
export const integrationSlug=(name:string)=>name.toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'').slice(0,63);
export const emptyIntegrationDraft=():IntegrationDraft=>({name:'',slug:'',url:'',header:'',key:'',auth:'api_key',slugEdited:false});
export function integrationDraftFrom(record:Integration):IntegrationDraft{return{name:record.display_name,slug:record.slug??'',url:record.base_url??'',header:record.auth_query_param??record.auth_header_name??'',key:'',auth:record.auth_scheme as IntegrationAuth,slugEdited:true};}
export const integrationMetadataKey=(draft:IntegrationDraft)=>JSON.stringify([draft.name,draft.slug,draft.url,draft.header,draft.auth]);
export const integrationAuthLabel=(auth:string)=>({api_key:'API key in header',bearer:'Bearer token',api_key_query:'API key in query parameter',none:'No authentication'}[auth]??auth);
const reservedHeaders=new Set(['connection','content-length','content-type','host','proxy-authorization','te','trailer','transfer-encoding','upgrade']);
export function integrationErrors(draft:IntegrationDraft,initial:Integration|null):IntegrationFieldErrors{
 const errors:IntegrationFieldErrors={};
 if(!draft.name.trim()||draft.name.trim().length>255)errors.name='Enter an integration name of up to 255 characters.';
 if(!/^[a-z][a-z0-9_]{0,62}$/.test(draft.slug))errors.slug='Start with a lowercase letter; use letters, numbers and underscores, up to 63 characters.';
 try{const url=new URL(draft.url);if(url.protocol!=='https:'||url.username||url.password||url.search||url.hash||!url.hostname.includes('.')||/^[\d.]+$/.test(url.hostname)||url.hostname.includes(':'))throw new Error();}catch{errors.url='Enter a public HTTPS API URL without credentials, query parameters or a fragment.';}
 if(draft.auth==='api_key'&&(!/^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}$/.test(draft.header)||reservedHeaders.has(draft.header.toLowerCase())))errors.header='Enter a valid authentication header, such as Authorization or X-API-Key.';
 if(draft.auth==='api_key_query'&&!/^[A-Za-z_][A-Za-z0-9_.-]{0,127}$/.test(draft.header))errors.header='Enter a query parameter name, such as api_key.';
 if(!['api_key','bearer','api_key_query','none'].includes(draft.auth))errors.header='This authentication scheme is unavailable.';
 if(draft.auth!=='none'&&((!draft.key.trim()&&!initial?.configured)||/[\r\n]/.test(draft.key)))errors.key='Enter an API key without line breaks.';
 return errors;
}
export function integrationCreatePayload(draft:IntegrationDraft):CustomApiIntegrationCreateOptions{
 const errors=integrationErrors(draft,null);if(Object.keys(errors).length)throw new IntegrationValidationError(errors);
 return{slug:draft.slug,display_name:draft.name.trim(),description:draft.name.trim(),base_url:draft.url,auth_type:draft.auth,...(draft.auth==='api_key'?{auth_header_name:draft.header}:{}),...(draft.auth==='api_key_query'?{auth_query_param:draft.header}:{}),...(draft.auth!=='none'&&draft.key?{api_key:draft.key}:{})};
}
export function integrationUpdatePayload(initial:Integration,draft:IntegrationDraft):CustomApiIntegrationUpdateOptions{
 if(!Number.isSafeInteger(initial.revision)||!initial.revision||initial.revision<1)throw new ToolsOperationError('Editing requires a saved integration revision.',409);
 const errors=integrationErrors(draft,initial);if(Object.keys(errors).length)throw new IntegrationValidationError(errors);
 if(initial.kind!=='custom_api'||draft.slug!==initial.slug||draft.auth!==initial.auth_scheme||draft.auth==='api_key_query'&&draft.header!==initial.auth_query_param)throw new ToolsOperationError('Identifier, authentication scheme and query parameter cannot change.',422);
 return{expected_revision:initial.revision,display_name:draft.name.trim(),description:initial.description||draft.name.trim(),base_url:draft.url,auth_header_name:draft.auth==='api_key'?draft.header:null};
}
export function integrationReplacement(draft:IntegrationDraft):IntegrationConfigureOptions|null{return draft.auth!=='none'&&draft.key.trim()?{credentials:{api_key:draft.key}}:null;}
export const isBuiltInKeyIntegration=(id:string)=>id==='perplexity'||id==='openweather';
export function externalIntegrationKey(record: Integration) {
 if(record.kind!=='first_party'||record.credential_mode!=='external_api_key'
  ||!isBuiltInKeyIntegration(record.id)||record.fields.length!==1)return undefined;
 const [field]=record.fields;
 return field?.id==='api_key'&&field.secret&&field.required?field:undefined;
}
export function externalIntegrationKeyStatus(record:Integration){
 const field=externalIntegrationKey(record);
 return field?record.field_status.find(status=>status.id===field.id):undefined;
}
export function externalIntegrationCredentialLabel(record:Integration):string|undefined{
 if(!externalIntegrationKey(record))return undefined;
 const status=externalIntegrationKeyStatus(record);
 if(status?.configured&&status.source==='tenant')return 'Organization key saved';
 if(status?.source==='platform')return 'Platform key';
 return 'Needs API key';
}
export function integrationVisible(record:Integration):boolean{return!['slack','slack_agent','snowflake'].includes(record.id.toLowerCase())&&(record.kind==='custom_api'||record.source==='tenant'||Boolean(externalIntegrationKey(record)));}
export function integrationCanConfigureKey(record:Integration,host:ToolsHost):boolean{
 return Boolean(externalIntegrationKey(record)&&host.state==='ready'&&host.permissions.manage
  &&host.configurationScope!=='override'&&host.integrations?.list!==false
  &&host.integrations?.configure!==false&&host.integrations?.retrieve!==false);
}
export function integrationCanEdit(record:Integration,host:ToolsHost):boolean{return host.state==='ready'&&host.permissions.manage&&host.configurationScope!=='override'&&host.integrations?.update!==false&&record.kind==='custom_api'&&Number.isSafeInteger(record.revision)&&Boolean(record.revision&&record.revision>0)&&['api_key','bearer','api_key_query','none'].includes(record.auth_scheme);}
export function safeIntegrationDocs(value:string|null):string|null{if(!value)return null;try{const url=new URL(value);if(url.protocol!=='https:'||url.username||url.password||[...url.searchParams.keys()].some(key=>/token|secret|password|api.?key|credential|authorization/i.test(key)))return null;return url.toString();}catch{return null;}}
function safeBaseReference(value:string|null):string|null{if(!value)return null;try{const url=new URL(value);return url.username||url.password||url.search||url.hash?null:value;}catch{return value;}}
export function readIntegration(value:unknown):Integration{
 const item=parseIntegration(value);if(!item||!item.id.trim()||!item.display_name.trim()||!Number.isSafeInteger(item.operation_count)||item.operation_count<0)throw new ToolsOperationError('The integration could not be verified.');
 return{testable:item.testable,unlocks_tools:[...item.unlocks_tools],id:item.id,kind:item.kind,display_name:item.display_name,category:item.category,description:item.description,auth_scheme:item.auth_scheme,credential_mode:item.credential_mode,docs_url:safeIntegrationDocs(item.docs_url),capabilities:[...item.capabilities],fields:item.fields.map(field=>({id:field.id,label:field.label,secret:field.secret,required:field.required,placeholder:field.placeholder,help:field.help,default:field.default})),tool_bindings:item.tool_bindings.map(binding=>({tool_name:binding.tool_name,agent_name:binding.agent_name,capability:binding.capability})),agent_bindings:item.agent_bindings.map(binding=>({agent_name:binding.agent_name,binding_type:binding.binding_type,parent_agent_name:binding.parent_agent_name})),availability:{configured:item.availability.configured,state:item.availability.state,source:item.availability.source,message:item.availability.message},provisioning:item.provisioning?{state:item.provisioning.state,installed:item.provisioning.installed,enabled:item.provisioning.enabled,disabled:item.provisioning.disabled,enabled_tool_names:[...item.provisioning.enabled_tool_names],disabled_tool_names:[...item.provisioning.disabled_tool_names],missing_tool_names:[...item.provisioning.missing_tool_names],enabled_agent_names:[...item.provisioning.enabled_agent_names],disabled_agent_names:[...item.provisioning.disabled_agent_names],missing_agent_names:[...item.provisioning.missing_agent_names]}:null,configured:item.configured,source:item.source,field_status:item.field_status.map(field=>({id:field.id,configured:field.configured,last_four:field.last_four?Array.from(field.last_four).slice(-4).join(''):null,source:field.source})),status:item.status,last_tested_at:item.last_tested_at?new Date(item.last_tested_at):null,last_test_error:item.last_test_error?'Connection failed.':null,base_url:safeBaseReference(item.base_url),auth_header_name:item.auth_header_name,auth_query_param:item.auth_query_param,slug:item.slug,test_method:item.test_method,test_path:item.test_path,operation_count:item.operation_count,revision:item.revision};
}
export function readIntegrationWrite(value:unknown,expected:{id?:string;slug?:string}):Integration{try{const saved=readIntegration(value);if(expected.id&&saved.id!==expected.id||expected.slug&&saved.slug!==expected.slug)throw new Error();return saved;}catch{throw new ToolsOperationError('The integration write was accepted but could not be verified. Refresh saved state before retrying.',202);}}
