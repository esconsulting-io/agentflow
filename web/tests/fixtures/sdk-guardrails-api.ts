import {guardrailWire} from './sdk3-contract.ts';
import { fixtureSession } from "./workspace-session.ts";
import type { GuardrailRecord as TenantGuardrailSetting } from "../../src/lib/guardrails.ts";
import type { ScopePath } from "../../src/lib/responses/resources/admin_scopes.ts";
import {sdkApiFixture,authorizedPath} from './sdk-agents-api.ts';
import {guardrailsSeed} from './guardrails-api.ts';

export interface GuardrailsWireCall {path:string;method:string;url:URL;headers:Headers;body:Record<string,any>;signal?:AbortSignal|null}
export function sdkGuardrailsWire(){
 const base=sdkApiFixture(),identities=new Map([
  ['guardrails-owner-a',{tenant:'guardrails-a',user:'user-a',manage:true}],
  ['guardrails-owner-b',{tenant:'guardrails-b',user:'user-b',manage:true}],
  ['local-fixture-access-token',{tenant:'guardrails-a',user:'user-a',manage:true}],
 ]),control={token:'guardrails-owner-a'},calls:GuardrailsWireCall[]=[],failures=new Map<string,number>(),outcomes=new Map<string,'lost-before'|'lost-after'|'malformed-ack'>();
 const tenants=new Map<string,{records:TenantGuardrailSetting[];bindings:Record<string,any>[]}>();
 function state(tenant='guardrails-a'){let value=tenants.get(tenant);if(!value){value={records:guardrailsSeed().guardrails,bindings:[]};if(tenant==='guardrails-b')value.records[0].policy='Independently saved tenant B policy';tenants.set(tenant,value);}return value;}
 let before=async(_call:GuardrailsWireCall)=>{},transform=(_call:GuardrailsWireCall,value:unknown)=>value;
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',headers=new Headers(init?.headers),body=init?.body?JSON.parse(String(init.body)):{};
  const call={path,method,url,headers,body:structuredClone(body),signal:init?.signal};calls.push(call);
  const principal=identities.get(headers.get('authorization')?.replace(/^Bearer /,'')??''),owner=principal?structuredClone(principal):null,selected=headers.get('x-agentflow-tenant');
  await before(call);init?.signal?.throwIfAborted();
  if(!owner)return Response.json({detail:'Synthetic authentication required'},{status:401});
  if(selected&&!['guardrails-a','guardrails-b'].includes(selected))return Response.json({detail:'Synthetic tenant denied'},{status:403});
  const tenant=selected??owner.tenant,saved=state(tenant),route=method+' '+path;
  if(failures.has(route))return Response.json({detail:'Synthetic request rejected'},{status:failures.get(route)});
  const reply=(value:unknown)=>Response.json(transform(call,structuredClone(value)));
  if(path==='/api/v1/settings')return reply({settings:{},tenant_name:tenant,user_id:owner.user});
  if(path==='/api/v1/tenants')return Response.json({detail:"Not Found"},{status:404});
  if(path==='/api/v1/standalone/access/tenants')return reply(['guardrails-a','guardrails-b'].map(tenant=>({tenant,role:owner.manage?'admin':'member'})));
  if(path.startsWith('/api/v1/admin/')&&!owner.manage)return Response.json({detail:'Synthetic administrative access denied'},{status:403});
  if(path==='/api/v1/guardrails'&&method==='GET')return reply(saved.records.map(guardrailWire));
  const guardrail=path.match(/^\/api\/v1\/guardrails\/([^/]+)$/);
  const binding=path==='/api/v1/admin/scopes/resource-bindings';
  if(guardrail&&method==='GET'){const row=saved.records.find(row=>row.id===decodeURIComponent(guardrail[1]));return row?reply(guardrailWire(row)):Response.json({detail:'Not found'},{status:404});}
  if(guardrail&&method==='PATCH'||binding&&['PUT','DELETE'].includes(method)){
   if(!owner.manage)return Response.json({detail:'Synthetic management denied'},{status:403});
   if(outcomes.get(route)==='lost-before')return Response.json({detail:'Synthetic unknown before application'},{status:503});
   let value:unknown;
   if(guardrail){const id=decodeURIComponent(guardrail[1]);saved.records=saved.records.map(record=>record.id===id?{...record,...structuredClone(body),...(typeof body.available==='boolean'?{enabled:body.available}:{})}:record);value=saved.records.find(record=>record.id===id);if(!value)return Response.json({detail:'Not found'},{status:404});}
   else{
    const resourceId=String(body.resource_id??url.searchParams.get('resource_id')),scopeId=String(body.scope_id??url.searchParams.get('scope_id'));
    saved.bindings=saved.bindings.filter(item=>!(item.resource_id===resourceId&&item.scope_id===scopeId));
    if(method==='PUT'){value={id:'binding-'+resourceId,provider:body.provider_id,scope_type:body.scope_type,scope_id:scopeId,resource_type:body.resource_type,resource_id:resourceId,binding_action:body.binding_action,binding_document:body.binding_document,inheritance_policy:'inherit',included_external_scope_ids:[],excluded_external_scope_ids:[],created_at:null,updated_at:null};saved.bindings.push(value as Record<string,any>);}else value={deleted:true};
   }
   if(outcomes.get(route)==='lost-after')return Response.json({detail:'Synthetic applied response lost'},{status:504});
   return reply(outcomes.get(route)==='malformed-ack'?{}:guardrail?guardrailWire(value as Record<string,unknown>):value);
  }
  if(path==='/api/v1/admin/scopes/effective-config'){
   const scopeId=url.searchParams.get('scope_id'),refs:ScopePath['path']=scopeId?base.scopePaths.get(scopeId)?.path??[]:body.path??[];
   return reply({provider_id:'standalone',path:refs,config:{},sources:[],resource_bindings:saved.bindings.filter(item=>refs.some(ref=>ref.scope_type===item.scope_type&&ref.scope_id===item.scope_id)),resource_decisions:[],tool_decisions:[]});
  }
  if(path==='/api/v1/llm/config/model-options')return reply({agentflow_catalog_models:guardrailsSeed().models.map(model=>({id:model.id,name:model.label,provider:model.provider,category:'chat',supports_json_schema_response_format:true,supported_sampling_parameters:[],sampling_constraints:{},available:!model.disabled,availability_reason:model.disabledReason??null,provider_accessible:!model.disabled,pricing_mode:'unavailable'})),byo_credential_models:[]});
  const response=await base.fetcher(input,init);
  return response.ok?reply(await response.json()):response;
 };
 const client=fixtureSession({endpoint:'https://guardrails-sdk.invalid',strategy:{headers:async()=>({Authorization:'Bearer '+control.token}),refresh:async()=>{throw Error('Synthetic refresh is unavailable.');}},extra_headers:{'X-AgentFlow-Scope-Id':'obsolete'} });
 return {base,identities,control,calls,failures,outcomes,fetcher,client,state,context:(scoped=false)=>({provider:structuredClone(base.scopeProviders[0]!),path:scoped?structuredClone(authorizedPath):null}),inspect:(tenant='guardrails-a')=>structuredClone(state(tenant)),setBefore(next:typeof before){before=next;},setTransform(next:typeof transform){transform=next;}};
}
