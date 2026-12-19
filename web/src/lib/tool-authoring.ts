import { routedViews } from './routed-views.ts';
import { parseArtifact } from "./responses/artifacts.ts";
import { parseToolDetail as parseTool } from "./responses/tools.ts";
import type { Artifact } from "./responses/artifacts.ts";
import type {ToolCreateRequest} from '@es-agentflow/sdk';
import {ToolsOperationError} from './tool-settings.ts';
export const TOOL_AUTHORING_PATH=routedViews.toolAuthoring.path;
export const TOOL_AUTHORING_PREFILL='tool-create-via-chat';
export const TOOL_AUTHORING_PROMPT='Help me design a new tool. I will describe what it should do, required inputs, and any important constraints.';
export interface ToolAuthoringIntent{id:string;text:string;autoSend:boolean}
export interface ToolDraftRef{id:string;type:'draft_tool';title:string;complete:boolean;version:number;persistable:boolean;seed?:Artifact}
export interface ToolAuthoringConversation{conversation_id:string;messages:{id:string;role:'user'|'assistant';text:string}[];artifacts:ToolDraftRef[]}
export interface ToolDraftForm{name:string;description:string;code:string;schema:string;tags:string;group:string;approval:boolean;exportName:string}
export type ToolDraftField=keyof ToolDraftForm;
export interface ToolDraftContent extends Record<string,unknown>{name:string;description:string;function_code:string;args_schema:Record<string,unknown>;tags:string[];group:string|null;require_approval:boolean;sandbox_mode?:'deno'|'sugarbun';export_name:string}
export type ToolRegistrationPayload=ToolCreateRequest;
export interface ToolDraftValidation{valid:boolean;errors:{field:string;message:string}[];unavailable:boolean}
export interface ToolRegistrationReceipt{id:string;name:string}
export const isObject=(value:unknown):value is Record<string,unknown>=>Boolean(value&&typeof value==='object'&&!Array.isArray(value));
const string=(value:unknown)=>typeof value==='string'?value:'';
export function readToolDraftArtifact(value:unknown,id:string):Artifact{
 const item=parseArtifact(value);if(item.id!==id||item.artifact_type!=='draft_tool'||!isObject(item.content))throw new ToolsOperationError('The tool draft could not be verified.');
 const raw=item.content,content={name:string(raw.name),description:string(raw.description),function_code:string(raw.function_code??raw.functionCode),args_schema:raw.args_schema??raw.argsSchema??{},tags:Array.isArray(raw.tags)?raw.tags.filter((tag):tag is string=>typeof tag==='string'):string(raw.tags).split(/[,;]/).map(tag=>tag.trim()).filter(Boolean),group:typeof raw.group==='string'?raw.group:null,require_approval:raw.require_approval===true||raw.requireApproval===true||raw.require_approval==='true',export_name:string(raw.export_name??raw.exportName)||string(raw.name)};
 return{id:item.id,conversation_id:item.conversation_id,artifact_type:item.artifact_type,content,content_hash:item.content_hash,state:{...(item.state.created===true?{created:true}:{}),...(typeof item.state.tool_id==='string'?{tool_id:item.state.tool_id}:{}),...(typeof item.state.created_at==='string'?{created_at:item.state.created_at}:{})},preview:null,created_by_part_id:item.created_by_part_id,updated_by_part_id:item.updated_by_part_id,created_at:item.created_at,updated_at:item.updated_at};
}
export { toolDraftForm } from '@esconsulting-io/acorn-ui-agentflow/conversation';
export function toolDraftContent(form:ToolDraftForm):ToolDraftContent|null{
 let schema:unknown;try{schema=JSON.parse(form.schema||'{}');}catch{return null;}if(!isObject(schema))return null;
 return{name:form.name.trim(),description:form.description,function_code:form.code,args_schema:schema,tags:form.tags.split(/[,;]/).map(tag=>tag.trim()).filter(Boolean),group:form.group.trim()||null,require_approval:form.approval,export_name:form.exportName.trim()||form.name.trim()};
}
export function toolDraftErrors(form:ToolDraftForm):Record<string,string>{
 const content=toolDraftContent(form),errors:Record<string,string>={};if(!/^[a-z][a-z0-9_]*$/.test(form.name.trim()))errors.name='Name must use lowercase letters, numbers and underscores.';if(!form.description.trim())errors.description='Add a description.';if(!form.code.trim())errors.function_code='Add the JavaScript function.';if(!content)errors.args_schema='Enter a valid JSON object for the argument schema.';if((form.exportName.trim()||form.name.trim())!==form.name.trim())errors.export_name='The exported function name must match the tool name.';return errors;
}
function canonical(value:unknown):unknown{return Array.isArray(value)?value.map(canonical):isObject(value)?Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])])):value;}
export const toolDraftFingerprint=(content:ToolDraftContent)=>JSON.stringify(canonical(content));
export const toolRegistrationPayload=(content:ToolDraftContent):ToolRegistrationPayload=>({name:content.name,description:content.description,function_code:content.function_code,args_schema:content.args_schema,tags:content.tags,group:content.group,approval_required:content.require_approval,export_name:content.export_name,supports_async:false});
export function readToolDraftValidation(value:unknown):ToolDraftValidation{
 if(!isObject(value)||typeof value.valid!=='boolean'||!Array.isArray(value.errors)||!value.errors.every(error=>isObject(error)&&typeof error.field==='string'&&typeof error.message==='string'))throw new ToolsOperationError('Tool validation is unavailable. Please retry.');
 return{valid:value.valid&&value.sandbox_unavailable!==true,unavailable:value.sandbox_unavailable===true,errors:value.errors.map(error=>({field:error.field as string,message:(error.message as string).slice(0,1000)}))};
}
export function readToolRegistration(value:unknown,name:string):ToolRegistrationReceipt{
 try{const tool=parseTool(value);if(!tool.id.trim()||tool.id!==tool.id.trim()||tool.name&&tool.name!==name)throw new Error();return{id:tool.id,name:tool.name||name};}catch{throw new ToolsOperationError('The tool was created, but its identity is unconfirmed. Check saved state before any further registration.',202);}
}
export function readToolAuthoringConversation(value:unknown):ToolAuthoringConversation{
 if(!isObject(value)||typeof value.conversation_id!=='string'||!value.conversation_id.trim()||!Array.isArray(value.messages)||!Array.isArray(value.artifacts))throw new ToolsOperationError('The authoring conversation could not be verified.');
 const seen=new Set<string>();
 const artifacts=value.artifacts.map(item=>{if(!isObject(item)||typeof item.id!=='string'||!item.id.trim()||seen.has(item.id)||item.type!=='draft_tool'||typeof item.title!=='string'||typeof item.complete!=='boolean'||typeof item.persistable!=='boolean'||!Number.isSafeInteger(item.version)||Number(item.version)<0)throw new ToolsOperationError('The generated tool reference could not be verified.');seen.add(item.id);return{id:item.id,type:'draft_tool' as const,title:item.title,complete:item.complete,version:Number(item.version),persistable:item.persistable,...(!item.persistable&&item.seed?{seed:readToolDraftArtifact(item.seed,item.id)}:{})};});
 const messages=value.messages.map(item=>{if(!isObject(item)||typeof item.id!=='string'||!['user','assistant'].includes(String(item.role))||typeof item.text!=='string')throw new ToolsOperationError('The authoring message could not be verified.');return{id:item.id,role:item.role as 'user'|'assistant',text:item.text};});
 return{conversation_id:value.conversation_id,messages,artifacts};
}
function toolsReturnUrl(value: string | null): URL | null {
 if (!value) return null;
 try {
  const url = new URL(value, 'https://preview.invalid');
  return url.origin === 'https://preview.invalid' && url.pathname === '/configuration/tools' ? url : null;
 } catch {
  return null;
 }
}

export function isToolAuthoringRoute(pathname: string, search: string): boolean {
 if (pathname !== TOOL_AUTHORING_PATH) return false;
 const params = new URLSearchParams(search);
 return params.get('prefill') === TOOL_AUTHORING_PREFILL || toolsReturnUrl(params.get('return_to')) !== null;
}

export function safeToolsReturn(value: string | null): string {
 const url = toolsReturnUrl(value);
 if (!url) return '/configuration/tools';
 for (const key of [...url.searchParams.keys()]) {
  if (/token|secret|password|api.?key|credential|authorization/i.test(key)) url.searchParams.delete(key);
 }
 return url.pathname + url.search;
}
export function toolAuthoringPath(search:string){const params=new URLSearchParams(search),returnTo=safeToolsReturn('/configuration/tools'+(params.size?'?'+params:''));params.delete('section');params.delete('q');params.delete('sort');params.delete('dir');params.set('prefill',TOOL_AUTHORING_PREFILL);params.set('return_to',returnTo);return TOOL_AUTHORING_PATH+'?'+params;}
