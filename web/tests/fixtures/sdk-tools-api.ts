import {sdk3Wire,toolWire,skillWire,artifactTypeWire} from './sdk3-contract.ts';
import {rootId,sdkApiFixture} from './sdk-agents-api.ts';

import {resourceAuthor} from './resource-author.ts';
export function sdkToolsApi(){
 const core=sdkApiFixture(),identity={tenant:'sdk-tools-a',user:'sdk-tools-user',admin:true};
 core.roots.push({...core.roots[0]!,...resourceAuthor});
 const calls:{path:string;method:string;body:Record<string,unknown>;authenticated:boolean;tenant:string|null;scopeHeaders:string[];scopeValues:Record<string,string>}[]=[];
 const failures=new Map<string,number>(),malformed=new Set<string>(),lostAfter=new Set<string>();
 const tool={id:'tool-sdk-one',name:'sdk_echo',display_name:'SDK Echo',description:'Saved SDK description',source:'custom',agent_id:rootId,agent_name:'SDK Coordinator',parameters:{type:'object',properties:{text:{type:'string'}},required:['text']},tags:['sdk'],agents:[{id:rootId,name:'SDK Coordinator'}],group:'SDK tools',enabled:true,approval_required:false,revision:1};
 const tools:Record<string,unknown>[]=[tool],servers:Record<string,unknown>[]=[],integrations:Record<string,unknown>[]=[];
 const platformIntegrations=new Set<string>();
 function seedIntegration(record:Record<string,unknown>,platformFallback=record.source==='platform'){
  integrations.push(structuredClone(record));
  if(platformFallback)platformIntegrations.add(String(record.id));
 }
 const hosted={catalog_id:'sdk-hosted-docs',display_name:'SDK Hosted Docs',category:'Documentation',description:'Synthetic hosted documentation provider.',status:'supported',status_reason:'Synthetic provider is eligible.',source_urls:['https://mcp.example.com/docs'],transport:'streamable_http',auth_type:'none',endpoint_url:'https://mcp.example.com/hosted',server_name:'sdk_hosted_docs',icon:null,allowed_credential_scopes:['tenant'],default_credential_scope:'tenant',next_action:'discover',installable:true,risk_tier:'low',read_write_notes:'Read-only synthetic provider.',supports_secretless_discovery:true,supports_secretless_oauth_metadata:false,validation_notes:'Synthetic SDK boundary.'};
 const modules:Record<string,unknown>[]=[];const secrets=new Map<string,string>(),sources=new Map<string,string>(),savedMcpCatalogs=new Map<string,Record<string,unknown>>();let oauthConnected=false,oauthPending=false,discoveryImports=false;
 const conversation={id:'conversation-sdk-tools',agent_id:resourceAuthor.id,title:'SDK tool design',created_at:'2026-11-15T04:00:00Z',updated_at:'2026-11-15T04:00:00Z'},messages:Record<string,unknown>[]=[],artifacts:Record<string,unknown>[]=[];
 let before:((path:string,method:string)=>Promise<void>)|null=null;
 const reply=(value:unknown)=>Response.json(sdk3Wire(structuredClone(value))),deny=(status:number)=>Response.json({detail:'Synthetic request rejected'},{status});
 const fetcher:typeof fetch=async(input,init)=>{
  const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),path=url.pathname.slice(url.pathname.indexOf('/api/v1/')),method=init?.method??'GET',headers=new Headers(init?.headers),body:Record<string,unknown>=init?.body?JSON.parse(String(init.body)):{};
  const safe=structuredClone(body);for(const key of ['api_key','credentials','payload','oauth_client_secret','code','state'])if(key in safe)safe[key]='[redacted]';
  const scopeValues=Object.fromEntries([...headers].filter(([key])=>key.startsWith('x-agentflow-scope-')));
  calls.push({path,method,body:safe,authenticated:Boolean(headers.get('authorization')),tenant:headers.get('x-agentflow-tenant'),scopeHeaders:Object.keys(scopeValues),scopeValues});
  if(before)await before(path,method);init?.signal?.throwIfAborted();
  const status=failures.get(method+' '+path);if(status)return deny(status);
  if(malformed.has(method+' '+path))return reply({});
  if(path==='/api/v1/settings')return reply({user_id:identity.user,tenant_name:identity.tenant,settings:{}});
  if(path==='/api/v1/tenants')return Response.json({detail:"Not Found"},{status:404});
  if(path==='/api/v1/standalone/access/tenants')return reply([{tenant:identity.tenant,role:identity.admin?'admin':'member'}]);
  if(path==='/api/v1/conversations'&&method==='POST')return body.origin_type&&!['user_chat','embedded_chat','workflow_chat','system_chat','direct_tool_chat','direct_sub_agent_chat','slack_thread'].includes(String(body.origin_type))?deny(422):reply({conversation});
  if(path==='/api/v1/conversations/'+conversation.id)return reply(conversation);
  if(path==='/api/v1/conversations/'+conversation.id+'/messages')return reply({messages,total:messages.length,limit:500,offset:0});
  if(path==='/api/v1/conversations/'+conversation.id+'/artifacts')return reply(artifacts);
  if(path.startsWith('/api/v1/artifacts/')){
   const [id,action]=path.slice('/api/v1/artifacts/'.length).split('/'),artifact=artifacts.find(item=>item.id===id);if(!artifact)return deny(404);
   if(method==='PATCH'&&action==='content')artifact.content=structuredClone(body.content);
   if(method==='PATCH'&&action==='state')artifact.state={...(artifact.state as object),...(body.state as object)};
   return reply(artifact);
  }
  if(path===`/api/v1/agents/${resourceAuthor.id}/chat`&&method==='POST'){
   messages.push({id:body.message_id,role:'user',content:body.message},{id:'assistant-sdk-tools-'+messages.length,role:'assistant',content:'Describe the inputs for your SDK tool.'});
   return new Response('data: '+JSON.stringify({type:'end',call_id:'tool-author',content:{role:'agent',result:'Describe the inputs for your SDK tool.'},message_id:body.message_id,conversation_id:conversation.id})+'\n\n',{headers:{'Content-Type':'text/event-stream'}});
  }
  if(path==='/api/v1/toolkits'&&method==='GET')return identity.admin?reply(modules):deny(403);
  if(path==='/api/v1/toolkits/validate'||path==='/api/v1/toolkits/import'){
   if(!identity.admin)return deny(403);const bytes=new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(String(body.source)))),sha256=[...bytes].map(b=>b.toString(16).padStart(2,'0')).join(''),preview={valid:true,module_name:body.module_name,sha256,tools:[{export_name:'sdk_module',name:'sdk_module',description:'SDK module tool',args_schema:{type:'object',properties:{}},group:null,tags:[],integration_dependencies:[],network_allowlist:[]}]};
   if(path.endsWith('/validate'))return reply(preview);
   const module_name=String(body.module_name),id='module-sdk-'+module_name;let saved=tools.find(item=>item.id===id);if(!saved){saved={...structuredClone(tool),id,name:'sdk_module',display_name:null,source:'toolkit',agent_id:body.agent_id,description:'SDK module tool',parameters:{type:'object',properties:{}},agents:body.assign_to_agent===false?[]:[{id:body.agent_id,name:'SDK Coordinator'}]};tools.push(saved);}else{saved.revision=Number(saved.revision)+1;}
   sources.set(module_name,String(body.source));const row={module_name,sha256,s3_key:'synthetic/'+module_name,tools:[{id,name:'sdk_module',export_name:'sdk_module',revision:saved.revision}]},previous=modules.findIndex(item=>item.module_name===module_name);if(previous<0)modules.push(row);else modules[previous]=row;
   return reply({module_name,sha256,s3_key:row.s3_key,tools:[{tool_id:id,name:'sdk_module',export_name:'sdk_module',revision:saved.revision,status:Number(saved.revision)===1?'created':'updated'}]});
  }
  if(path.startsWith('/api/v1/toolkits/')){
   const [name,action]=path.slice('/api/v1/toolkits/'.length).split('/'),module=modules.find(item=>item.module_name===name);if(!module)return deny(404);
   if(action==='export')return reply({module_name:name,sha256:module.sha256,source:sources.get(name),tools:[{export_name:'sdk_module',name:'sdk_module',description:'SDK module tool',args_schema:{type:'object',properties:{}},group:null,tags:[],integration_dependencies:[],network_allowlist:[]}]});
   if(method==='DELETE'){const ids=(module.tools as {id:string}[]).map(item=>item.id);modules.splice(modules.indexOf(module),1);for(const id of ids){const i=tools.findIndex(item=>item.id===id);if(i>=0)tools.splice(i,1);}return reply({module_name:name,removed_tools:ids});}
  }
  if(path==='/api/v1/tools'&&method==='GET')return reply(tools.map(row=>toolWire(row)));
  const directRun=/^\/api\/v1\/agents\/([^/]+)\/tools\/([^/]+)\/run$/.exec(path);if(directRun&&method==='POST')return reply({events:[{type:'final_response',content:'Synthetic tool completed.'}]});
  const assigned=/^\/api\/v1\/agents\/([^/]+)\/tools(?:\/([^/]+))?$/.exec(path);
  if(assigned){const agent=assigned[1]!,id=assigned[2],saved=tools.find(item=>item.id===id);
   if(!id&&method==='GET')return reply(tools.filter(item=>(item.agents as {id:string}[]).some(row=>row.id===agent)).map(row=>toolWire(row,true)));
   if(saved&&method==='PUT'){if(!identity.admin)return deny(403);if(typeof body.approval_required==='boolean')saved.approval_required=body.approval_required;const refs=saved.agents as {id:string;name:string}[];if(!refs.some(row=>row.id===agent))refs.push({id:agent,name:'SDK Coordinator'});return reply(toolWire(saved,true));}
   if(saved&&method==='DELETE'){saved.agents=(saved.agents as {id:string}[]).filter(row=>row.id!==agent);return new Response(null,{status:204});}
  }
  if(path==='/api/v1/tools'&&method==='POST'){
   if(!identity.admin)return deny(403);if(body.supports_async===true&&!['service','internal'].includes(String(body.auth)))return deny(422);
   const saved={...structuredClone(tool),...body,id:'registered-sdk-tool',name:body.name,display_name:'SDK Draft Tool',description:body.description,parameters:body.parameters??body.args_schema??{},agents:[],approval_required:body.approval_required===true};tools.push(saved);return reply(toolWire(saved));
  }
  const toolRoute=/^\/api\/v1\/tools\/([^/]+)$/.exec(path);
  if(toolRoute){const id=decodeURIComponent(toolRoute[1]!),saved=tools.find(item=>item.id===id||item.name===id);
   if(id==='validate'&&method==='POST')return reply({valid:true,errors:[],sandbox_unavailable:false,message:null});
   if(!saved)return deny(404);if(method!=='GET'&&!identity.admin)return deny(403);
   if(method==='PATCH'){if(body.expected_revision!==undefined&&body.expected_revision!==saved.revision)return deny(409);Object.assign(saved,body,{revision:Number(saved.revision)+1});delete saved.expected_revision;}
   if(method==='DELETE'){tools.splice(tools.indexOf(saved),1);return new Response(null,{status:204});}
   if(lostAfter.delete(method+' '+path))throw Error('Synthetic lost acknowledgement');return reply(toolWire(saved));
  }
  if(path==='/api/v1/mcp-servers/catalog')return identity.admin?reply([hosted]):deny(403);
  if(path==='/api/v1/mcp-servers/catalog/sdk-hosted-docs/install'&&method==='POST'){
   const server={id:'sdk-hosted-server',name:hosted.server_name,display_name:hosted.display_name,description:hosted.description,icon:null,endpoint_url:hosted.endpoint_url,status:'active',auth_type:'none',allowed_credential_scopes:['tenant'],default_credential_scope:'tenant',tenant_context_header:null,oauth_issuer:null,oauth_client_id:null,oauth_scopes:null,has_oauth_client_secret:false,catalog_digest:null,last_discovered_at:null,catalog_tool_count:1,imported_tool_count:1,credentials:[]};servers.push(server);tools.push({...structuredClone(tool),id:'sdk-hosted-lookup',name:'sdk_hosted_lookup',display_name:'SDK Hosted Lookup',source:'mcp_server'});return reply(server);
  }
  if(path==='/api/v1/mcp-servers'&&method==='GET')return identity.admin?reply(servers):deny(403);
  if(path==='/api/v1/mcp/connections'&&method==='GET')return reply(servers.map(item=>({id:item.id,display_name:item.display_name,description:item.description,icon:item.icon,status:item.status,auth_type:item.auth_type,credential:null})));
  if(path==='/api/v1/mcp-servers'&&method==='POST'){
   if(!identity.admin)return deny(403);
   const saved={id:'mcp-sdk-'+(servers.length+1),name:body.name,display_name:body.display_name,description:body.description??null,icon:null,endpoint_url:body.endpoint_url,status:'active',auth_type:body.auth_type??'none',allowed_credential_scopes:body.allowed_credential_scopes??['tenant'],default_credential_scope:body.default_credential_scope??'tenant',tenant_context_header:null,oauth_issuer:body.oauth_issuer??null,oauth_client_id:body.oauth_client_id??null,oauth_scopes:body.oauth_scopes??null,has_oauth_client_secret:Boolean(body.oauth_client_secret),catalog_digest:null,last_discovered_at:null,catalog_tool_count:0,imported_tool_count:0,credentials:[]};servers.push(saved);return reply(saved);
  }
  if(path.startsWith('/api/v1/mcp-servers/')){
   const [id,...rest]=path.slice('/api/v1/mcp-servers/'.length).split('/'),saved=servers.find(item=>item.id===id),action=rest.join('/');if(!saved)return deny(404);
   if(!action&&method==='PATCH'){if(!identity.admin)return deny(403);Object.assign(saved,body);delete saved.oauth_client_secret;return reply(saved);}
   if(!action&&method==='GET')return reply(saved);
   if(!action&&method==='DELETE'){servers.splice(servers.indexOf(saved),1);const imported=savedMcpCatalogs.has(id)?tools.findIndex(tool=>tool.id==='mcp-import-'+id):-1;if(imported>=0)tools.splice(imported,1);savedMcpCatalogs.delete(id);return new Response(null,{status:204});}
   if(action==='credentials'&&method==='POST'){
    if(!identity.admin)return deny(403);secrets.set(id,JSON.stringify(body.payload));const credential={id:'credential-'+id,server_id:id,credential_scope:body.credential_scope,user_id:null,auth_type:body.auth_type,status:'active',background_safe:false,refreshable:false,needs_reauth:false,token_expires_at:null,created_at:null,updated_at:null};saved.credentials=[credential];return reply(credential);
   }
   const personal={id:'oauth-sdk-'+id,server_id:id,credential_scope:'user',user_id:identity.user,auth_type:'oauth',status:'active',background_safe:false,refreshable:false,needs_reauth:false,token_expires_at:null,created_at:null,updated_at:null};
   if(action==='credentials/self')return reply(oauthConnected?[personal]:[]);
   if(action==='oauth-flows'&&method==='POST'&&typeof body.completion_url!=='string')return deny(422);
   if(action==='oauth-flows'&&method==='POST')return reply({flow_id:'sdk-flow-'+id,authorization_url:'https://provider.example.invalid/authorize',expires_at:new Date(Date.now()+300000).toISOString()});
   if(action==='oauth-flows/sdk-flow-'+id+'/complete'&&method==='POST'){
    if(!oauthPending||body.code!=='synthetic-provider-response')return deny(422);
    oauthPending=false;return lostAfter.delete(method+' '+path)?deny(503):reply({status:'completed'});
   }
   if(action.startsWith('oauth-flows/')){if(!oauthPending)oauthConnected=true;return reply({flow_id:'sdk-flow-'+id,status:oauthPending?'pending':'completed',error:null});}
   if(action==='catalog')return savedMcpCatalogs.has(id)?reply(savedMcpCatalogs.get(id)):deny(404);
   if(action==='test'){
    const discovered:Record<string,unknown>[]=[],catalog={server_name:saved.name,server_version:'1',protocol_version:'2025-03-26',catalog_digest:'sdk-digest',tools:discovered};
    if(discoveryImports){const importedId='mcp-import-'+id;if(!tools.some(item=>item.id===importedId))tools.push({...structuredClone(tool),id:importedId,name:'sdk_discovered_lookup',display_name:'SDK Discovered Lookup',source:'mcp_server',agent_id:null,agents:[],group:'MCP'});discovered.push({remote_tool_name:'sdk_discovered_lookup',title:'SDK Discovered Lookup',description:'A discovered SDK tool',input_schema:{type:'object',properties:{}},output_schema:null,tool_digest:'sdk-imported-digest',imported_tool_id:importedId,imported_tool_name:'sdk_discovered_lookup',imported_enabled:true,catalog_status:'active'});Object.assign(saved,{catalog_tool_count:1,imported_tool_count:1,catalog_digest:'sdk-digest',last_discovered_at:'2026-11-15T04:00:00Z'});savedMcpCatalogs.set(id,catalog);}
    return reply(catalog);
   }
  }
  if(path==='/api/v1/integrations'&&method==='GET')return identity.admin?reply({integrations}):deny(403);
  if(path==='/api/v1/integrations'&&method==='POST'){
   if(!identity.admin)return deny(403);
   const configured=body.auth_type==='none'||Boolean(body.api_key),id='integration-sdk-'+(integrations.length+1);if(body.api_key)secrets.set(id,String(body.api_key));
   const saved={id,kind:'custom_api',display_name:body.display_name,description:body.description,category:'Custom API',auth_scheme:body.auth_type,credential_mode:'api_key',docs_url:null,capabilities:[],testable:true,unlocks_tools:[],fields:body.auth_type==='none'?[]:[{default:null,id:'api_key',label:'API key',secret:true,required:true,placeholder:null,help:null}],tool_bindings:[],agent_bindings:[],availability:{configured,state:configured?'available':'not_configured',source:'tenant',message:null},provisioning:null,configured,source:'tenant',field_status:[],status:configured?'configured':'not_configured',last_tested_at:null,last_test_error:null,base_url:body.base_url,auth_header_name:body.auth_header_name??null,auth_query_param:body.auth_query_param??null,slug:body.slug,test_method:'GET',test_path:null,operation_count:0,revision:1};integrations.push(saved);return reply(saved);
  }
  if(path.startsWith('/api/v1/integrations/')){
   const [id,action]=path.slice('/api/v1/integrations/'.length).split('/'),saved=integrations.find(item=>item.id===id);if(!identity.admin)return deny(403);if(!saved)return deny(404);
   if(action==='test'){
    if(saved.source!=='platform')Object.assign(saved,{last_tested_at:'2026-11-21T04:00:00Z',last_test_error:null});
    return reply({ok:true,error:null});
   }
   if(method==='PATCH'){if(body.expected_revision!==saved.revision)return deny(409);Object.assign(saved,body,{revision:Number(saved.revision)+1});delete saved.expected_revision;}
   if(method==='PUT'){
    const credentials=body.credentials as Record<string,string>;
    if(Object.keys(credentials).length!==1||typeof credentials.api_key!=='string'||!credentials.api_key.trim())return deny(422);
    const key=credentials.api_key.trim();
    secrets.set(id,key);
    Object.assign(saved,{configured:true,source:'tenant',status:'configured',field_status:[{id:'api_key',configured:true,last_four:Array.from(key).slice(-4).join(''),source:'tenant'}],availability:{configured:true,state:'available',source:'tenant',message:null},last_tested_at:null,last_test_error:null});
   }
   if(method==='DELETE'){
    secrets.delete(id);
    const configured=platformIntegrations.has(id),source=configured?'platform':'none';
    Object.assign(saved,{configured,source,status:configured?'configured':'not_configured',field_status:[{id:'api_key',configured:false,last_four:null,source}],availability:{configured,state:configured?'available':'not_configured',source,message:null},last_tested_at:null,last_test_error:null});
    return lostAfter.has(method+' '+path)?deny(503):reply({success:true});
   }
   if(lostAfter.has(method+' '+path))return deny(503);
   return reply(saved);
  }
  const response=await core.fetcher(input,init);
  if(path==='/api/v1/admin/scopes/effective-config'&&method==='GET'&&response.ok){const effective=await response.json();effective.resource_decisions=effective.resource_bindings.map((binding:Record<string,unknown>&{binding_document:Record<string,unknown>})=>({version:'v1',registered:true,strategy:'enablement',resource_type:binding.resource_type,resource_id:binding.resource_id,binding_action:binding.binding_action,enabled:binding.binding_document.enabled,binding_document:binding.binding_document,source_type:'local',provider:binding.provider,scope_type:binding.scope_type,scope_id:binding.scope_id,binding_id:binding.id}));return reply(effective);}
  return response;
 };
 return{holdOauth(){oauthPending=true;},completeOauth(){oauthPending=false;},seedIntegration,enableDiscoveryImport(){discoveryImports=true;},core,identity,calls,failures,malformed,lostAfter,fetcher,inspect:()=>structuredClone({tools,servers,integrations,modules,artifacts}),hasSecret:(id:string,value:string)=>secrets.get(id)?.includes(value)===true,setBefore(value:typeof before){before=value;},asMcpTool(){tool.source='mcp_server';},seedDraft(){artifacts.push({id:'draft-sdk-tool',conversation_id:conversation.id,artifact_type:'draft_tool',content:{name:'new_sdk_tool',description:'A synthetic tool draft',function_code:'export function new_sdk_tool() { return "okay"; }',args_schema:{type:'object',properties:{}},tags:[],group:null,require_approval:false,sandbox_mode:'deno',export_name:'new_sdk_tool'},state:{},preview:null,created_by_part_id:null,updated_by_part_id:null,created_at:'2026-11-15T04:00:00Z',updated_at:'2026-11-15T04:00:00Z'});},seedOauth(){servers.push({id:'oauth-sdk-server',name:'personal_docs',display_name:'SDK Personal Docs',description:null,icon:null,endpoint_url:'https://mcp.example.com',status:'active',auth_type:'oauth',allowed_credential_scopes:['user'],default_credential_scope:'user',tenant_context_header:null,oauth_issuer:null,oauth_client_id:null,oauth_scopes:null,has_oauth_client_secret:false,catalog_digest:null,last_discovered_at:null,catalog_tool_count:0,imported_tool_count:0,credentials:[]});}};
}
