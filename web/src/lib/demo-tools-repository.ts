import { readResponseError } from './read-recovery.ts';
import {sdkRecordIcon} from './record-icons.ts';
import { catalogColumns } from "./tools-catalog.ts";
import type { CatalogRow, ToolsCatalogRepository, ToolsSection } from "./tools-catalog.ts";
import { parseToolsHost, toolsContextKey,toolsResourceKey,toolsTenantKey } from './tools-workspace.ts';
import {readLeafBinding,readToolsPolicy} from './tools-scope.ts';
import type {ToolsResourceType,ToolsScopeTarget} from './tools-scope.ts';
import type { ScopedResourceBindingRequest, ScopedResourceBindingDeleteQuery } from "./responses/resources/admin_scopes.ts";
import { parseToolInfo, parseToolSettings, ToolsOperationError } from './tool-settings.ts';
import type { ToolSettings } from './tool-settings.ts';
import type { ToolsOperationContext } from './tools-repository.ts';
import { demoModulePreview, parseModuleImport, parseModulePreview } from './tool-module-import.ts';
import type { ToolModuleDraft, ToolModuleImportResult } from './tool-module-import.ts';
import {parseToolkitList,parseToolkitExport,parseToolkitUninstall} from './tool-module-maintenance.ts';
import {readMcpCatalog,readMcpInstall,readMcpServer} from './mcp-catalog.ts';
import type { McpCredential as McpCredentialResponse, McpServer } from "./responses/mcp.ts";
import type { McpCredentialUpsertOptions } from "./responses/resources/mcp_servers.ts";
import type { McpServerCreateRequest as McpServerCreateOptions, McpServerUpdateRequest as McpServerUpdateOptions } from '@es-agentflow/sdk';
import {McpSettingsError,mcpSettingsApiError,readMcpCredential} from './mcp-settings.ts';
import {oauthAllowed,principalId,readOauthCredential,readOauthStart,readSelfOauth} from './mcp-oauth.ts';
import {McpDiscoveryError,mcpDiscoveryApiError,readMcpDeletion,readSavedMcpCatalog} from './mcp-discovery.ts';
import type { McpCredentialScope } from "./responses/mcp.ts";
import {externalIntegrationCredentialLabel,externalIntegrationKey,integrationVisible,isBuiltInKeyIntegration,readIntegration,readIntegrationWrite} from './integration-settings.ts';
import {readIntegrationTest} from './integration-testing.ts';
import {readToolAuthoringConversation,readToolDraftArtifact,readToolDraftValidation,readToolRegistration} from './tool-authoring.ts';
import type { Integration } from "./responses/integrations.ts";
import type { IntegrationConfigureOptions } from "./responses/resources/integrations.ts";
import type { CustomApiIntegrationCreateRequest as CustomApiIntegrationCreateOptions, CustomApiIntegrationUpdateRequest as CustomApiIntegrationUpdateOptions } from '@es-agentflow/sdk';

export function parseCatalogRows(value: unknown, section: ToolsSection): CatalogRow[] {
  if (!Array.isArray(value)) throw new Error("Invalid catalog response.");
  const ids = new Set<string>();
  return value.map(entry => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) throw new Error("Invalid catalog row.");
    const row = entry as Record<string, unknown>;
    if (typeof row.id !== "string" || !row.id.trim() || ids.has(row.id) || typeof row.name !== "string" || !row.name.trim() || typeof row.description !== "string") {
      throw new Error("Invalid catalog identity.");
    }
    ids.add(row.id);
    for (const column of catalogColumns[section]) {
      const field = row[column.field];
      if (column.kind === "number" ? typeof field !== "number" || !Number.isSafeInteger(field) || field < 0 : typeof field !== "string") {
        throw new Error("Invalid catalog field.");
      }
    }
    const result = Object.fromEntries(["id", "description", ...catalogColumns[section].map(column => column.field)].map(key => [key, row[key]])) as unknown as CatalogRow;
    for (const key of ['icon', 'iconDisplay', 'iconUrl', 'iconColor'] as const) if (typeof row[key] === 'string') result[key] = row[key];
    if (section === 'tools' && row.toolInfo !== undefined) result.toolInfo = parseToolInfo(row.toolInfo);
    if (section === 'mcp-servers' && row.mcpInfo !== undefined) {result.mcpInfo=readMcpServer(row.mcpInfo);Object.assign(result,sdkRecordIcon(result.mcpInfo));if(result.mcpInfo.id!==result.id)throw new Error('The MCP server does not match this catalog row.');}
    if(section==='integrations'&&row.integrationInfo!==undefined){result.integrationInfo=readIntegration(row.integrationInfo);if(result.integrationInfo.id!==result.id)throw new Error('The integration does not match this catalog row.');}
    return result;
  });
}

export function createDemoToolsRepository(onAccessDenied?:()=>void): ToolsCatalogRepository {
  async function toolsFetch(input:RequestInfo|URL,init?:RequestInit){const response=await fetch(input,init);if(response.status===403&&String(input).startsWith('/demo/tools/manage.json'))onAccessDenied?.();return response;}
  async function scopeCall(context:ToolsOperationContext,target:ToolsScopeTarget,operation:'read-effective-resources'|'save-leaf-binding'|'delete-leaf-binding',signal:AbortSignal,type?:ToolsResourceType,id?:string,enabled?:boolean):Promise<unknown>{
    signal.throwIfAborted();const read=operation==='read-effective-resources';
    if(context.host.state!=='ready'||!read&&(!context.host.permissions.manage||context.host.configurationScope!=='override'))throw new ToolsOperationError('Scope policy access was denied.',403);
    if(!context.host.operationsUrl)throw new ToolsOperationError('Effective policy could not be read. No scope policy service is connected.',501);
    const options:ScopedResourceBindingRequest|ScopedResourceBindingDeleteQuery={...target,resource_type:type??'',resource_id:id??'',...(operation==='save-leaf-binding'?{binding_action:enabled?'add':'remove',binding_document:{enabled}}:{})};
    const params=new URLSearchParams({context:toolsResourceKey(context),...(read?{operation,scope:JSON.stringify(target)}:{})});let response:Response;
    try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation,options})})});}catch{signal.throwIfAborted();throw new ToolsOperationError(read?'Effective policy could not be read.':'The leaf write outcome remains unknown.',read?0:202);}
    const value:unknown=response.status===204?null:await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError(read?'Effective policy could not be read.':'The leaf binding change was rejected.',response.status);return value;
  }
  async function authoringCall(context:ToolsOperationContext,call:Record<string,unknown>&{operation:string},signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();const read=['read-artifact','read-authoring-conversation'].includes(call.operation),validation=call.operation==='validate-authoring-tool';
    if(context.host.state!=='ready'||!read&&(!context.host.permissions.manage||context.host.configurationScope==='override'))throw new ToolsOperationError('Tool authoring is unavailable in this workspace.',403);
    const capability=read?'read':call.operation==='send-authoring-message'?'send':call.operation==='update-artifact-content'?'updateContent':call.operation==='update-artifact-state'?'updateState':validation?'validate':'register';
    if(!context.host.operationsUrl)throw new ToolsOperationError('Tool authoring is unavailable. No authoring service is connected. Return to Tools to choose another creation method.',501);
    if(context.host.authoring?.[capability]===false)throw new ToolsOperationError('This authoring action is unavailable in this workspace.',501);
    const params=new URLSearchParams({context:toolsResourceKey(context),...(read?Object.fromEntries(Object.entries(call).filter((entry):entry is [string,string]=>typeof entry[1]==='string')):{})});
    let response:Response;try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(call)})});}catch{signal.throwIfAborted();throw new ToolsOperationError(read||validation?'Tool authoring could not be read.':'The authoring operation outcome is unknown. Check saved state before any repeated write.',read||validation?0:202);}
    const value:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError(validation?'Tool validation is unavailable. Please retry.':call.operation==='register-tool'?'Could not register this tool. The draft is still available.':call.operation==='update-artifact-content'?'Could not save the draft. Local changes remain unsaved.':'The authoring request was rejected.',response.status);return value;
  }
  function acceptedArtifact(value:unknown,id:string){try{return readToolDraftArtifact(value,id);}catch{throw new ToolsOperationError('The artifact write was accepted, but saved state could not be verified.',202);}}
  const integrations=new Map<string,Map<string,Integration>>(),integrationChanged=new Map<string,Set<string>>();let integrationSequence=0;
  const platformIntegrations=new Set<string>();
  const platformIntegrationKey=(tenant:string,id:string)=>JSON.stringify([tenant,id]);
  function integrationRecords(key:string){let records=integrations.get(key);if(!records){records=new Map();integrations.set(key,records);}return records;}
  function rememberIntegration(key:string,record:Integration){integrationRecords(key).set(record.id,structuredClone(record));let changed=integrationChanged.get(key);if(!changed){changed=new Set();integrationChanged.set(key,changed);}changed.add(record.id);}
  type IntegrationCall={operation:'create-integration';options:CustomApiIntegrationCreateOptions}|{operation:'update-integration';integration_id:string;options:CustomApiIntegrationUpdateOptions}|{operation:'configure-integration';integration_id:string;options:IntegrationConfigureOptions}|{operation:'retrieve-integration';integration_id:string}|{operation:'remove-integration';integration_id:string};
  async function integrationCall(context:ToolsOperationContext,call:IntegrationCall,signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();const read=call.operation==='retrieve-integration',capability=read?'retrieve':call.operation==='create-integration'?'create':call.operation==='update-integration'?'update':call.operation==='remove-integration'?'remove':'configure';
    if(context.host.state!=='ready'||!read&&(!context.host.permissions.manage||context.host.configurationScope==='override'))throw new ToolsOperationError('Only an authorized admin can save tenant integrations.',403);
    if(context.host.integrations?.[capability]===false)throw new ToolsOperationError('This integration operation is unavailable in the current workspace.',501);
    if(context.host.operationsUrl){let response:Response;const params=new URLSearchParams({context:toolsResourceKey(context),...(read?{operation:call.operation,integration_id:call.integration_id}:{})});
      try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(call)})});}catch{signal.throwIfAborted();throw new ToolsOperationError(read?'Saved integration details could not be read.':'The integration write outcome is unknown. Check saved state before another write.',read?0:202);}
      const body:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError(response.status===409?(call.operation==='create-integration'?'The identifier must be unique. Change it before trying again.':'This integration changed elsewhere. Reload its saved details before saving again.'):read?'Saved integration details could not be read.':'The integration request was rejected.',response.status);return body;
    }
    if(call.operation==='create-integration'){
      const input=call.options,records=integrationRecords(toolsTenantKey(context));if([...records.values()].some(record=>record.slug===input.slug))throw new ToolsOperationError('The identifier must be unique. Change it before trying again.',409);
      const configured=input.auth_type==='none'||Boolean(input.api_key),fields=input.auth_type==='none'?[]:[{id:'api_key',label:input.auth_type==='bearer'?'Token':'API key',secret:true,required:true,placeholder:null,help:null,default:null}];
      const created:Integration={id:'integration:'+input.slug+':'+(++integrationSequence),kind:'custom_api',testable:true,unlocks_tools:[],display_name:input.display_name,description:input.description,category:'Custom API',auth_scheme:input.auth_type,credential_mode:'api_key',docs_url:null,capabilities:[],fields,tool_bindings:[],agent_bindings:[],availability:{configured,state:configured?'available':'not_configured',source:'tenant',message:null},provisioning:null,configured,source:'tenant',field_status:fields.map(field=>({id:field.id,configured,last_four:input.api_key?.slice(-4)??null,source:'tenant'})),status:configured?'configured':'not_configured',last_tested_at:null,last_test_error:null,base_url:input.base_url,auth_header_name:input.auth_header_name??null,auth_query_param:input.auth_query_param??null,slug:input.slug,test_method:input.test_method??'GET',test_path:input.test_path??null,operation_count:0,revision:1};rememberIntegration(toolsTenantKey(context),created);return structuredClone(created);
    }
    const tenant=toolsTenantKey(context),saved=integrationRecords(tenant).get(call.integration_id);
    if(!saved)throw new ToolsOperationError('This integration is unavailable. Check saved details.',404);
    if(call.operation==='retrieve-integration')return structuredClone(saved);
    if(call.operation==='remove-integration'){
      const field=externalIntegrationKey(saved);
      if(!field)throw new ToolsOperationError('Credential removal is unavailable for this integration.',422);
      const configured=platformIntegrations.has(platformIntegrationKey(tenant,saved.id));
      const source=configured?'platform':'none';
      rememberIntegration(tenant,{
        ...saved,configured,source,last_tested_at:null,last_test_error:null,
        availability:{configured,state:configured?'available':'not_configured',source,message:null},
        field_status:[{id:field.id,configured:false,last_four:null,source}],
        status:configured?'configured':'not_configured',
      });
      return {success:true};
    }
    const record=structuredClone(saved);if(call.operation==='update-integration'){if(record.kind!=='custom_api'||record.revision!==call.options.expected_revision)throw new ToolsOperationError('This integration changed elsewhere. Reload its saved details before saving again.',409);Object.assign(record,{display_name:call.options.display_name,description:call.options.description,base_url:call.options.base_url,auth_header_name:call.options.auth_header_name??null,revision:record.revision+1});}
    else{const key=call.options.credentials.api_key;if(record.auth_scheme==='none'||typeof key!=='string'||!key.trim()||/[\r\n]/.test(key))throw new ToolsOperationError('Enter a replacement API key without line breaks.',422);record.configured=true;record.source='tenant';record.field_status=[{id:'api_key',configured:true,last_four:Array.from(key.trim()).slice(-4).join(''),source:'tenant'}];record.availability={configured:true,state:'available',source:'tenant',message:null};}
    record.last_tested_at=null;record.last_test_error=null;record.status=record.configured?'configured':'not_configured';rememberIntegration(toolsTenantKey(context),record);return structuredClone(record);
  }
  async function oauthCall(context:ToolsOperationContext,serverId:string,operation:'read-self-mcp-credential'|'start-mcp-oauth'|'exchange-mcp-oauth'|'mcp-oauth-status',options:unknown,signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();if(!oauthAllowed(context))throw new ToolsOperationError('Select and authorize a tenant workspace before connecting an MCP account.',403);
    if(!context.host.operationsUrl){if(operation==='read-self-mcp-credential')return[];throw new ToolsOperationError('OAuth could not start. No provider is connected for this server.',501);}
    const read=operation==='read-self-mcp-credential',params=new URLSearchParams({context:toolsResourceKey(context),...(read?{operation,server_id:serverId}:{})});
    let response:Response;try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation,server_id:serverId,options})})});}catch{signal.throwIfAborted();throw new ToolsOperationError(operation==='start-mcp-oauth'?'OAuth could not start. Please start again.':'Completing the connection failed. Start again from MCPs.');}
    const body:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError(operation==='start-mcp-oauth'?'OAuth could not start. Please try again.':'Completing the connection failed. Start again from MCPs.',response.status);return body;
  }
  const contexts = new Map<string, Map<string, ToolSettings>>();
  const importedRows = new Map<string, Map<string, CatalogRow>>();
  const modules = new Map<string, Map<string, ToolModuleDraft>>();
  const deleted = new Map<string,Set<string>>();
  const mcpContexts=new Map<string,Map<string,McpServer>>();let mcpSequence=0;
  const mcpChanged=new Map<string,Set<string>>();
  const mcpDeleted=new Map<string,Set<string>>();const noStoredCatalog=Symbol('no-stored-catalog');
  function mcpRecords(key:string){let records=mcpContexts.get(key);if(!records){records=new Map();mcpContexts.set(key,records);}return records;}
  type McpCall={operation:'create-mcp-server';server:McpServerCreateOptions}|{operation:'update-mcp-server';server_id:string;patch:McpServerUpdateOptions}|{operation:'upsert-mcp-credential';server_id:string;credential:McpCredentialUpsertOptions};
  async function mcpSettings(context:ToolsOperationContext,call:McpCall,signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();if(context.host.state!=='ready'||!context.host.permissions.manage||context.host.configurationScope==='override')throw new McpSettingsError('Only an admin can change tenant MCP settings.',403);
    if(context.host.operationsUrl){const secrets=call.operation==='upsert-mcp-credential'?Object.values((call.credential.payload?.headers??{}) as Record<string,string>):[];let response:Response;try{response=await toolsFetch(context.host.operationsUrl+'?'+new URLSearchParams({context:toolsResourceKey(context)}),{signal,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(call)});}catch{signal.throwIfAborted();throw new McpSettingsError('The MCP write outcome is unknown. Check saved state before retrying.',202);}const body:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw mcpSettingsApiError(body,response.status,secrets);return body;}
    const store=mcpRecords(toolsTenantKey(context));let server:McpServer;
    if(call.operation==='create-mcp-server'){if([...store.values()].some(server=>server.name===call.server.name))throw new McpSettingsError('Server ID already exists.',409);const input=call.server;server={id:'mcp:'+input.name+':'+(++mcpSequence),name:input.name,display_name:input.display_name,description:input.description??null,icon:input.icon??null,endpoint_url:input.endpoint_url,available:true,oauth_resource:input.oauth_resource??null,auth_type:input.auth_type??'none',allowed_credential_scopes:[input.auth_type==='oauth'?'user':'tenant'],default_credential_scope:input.auth_type==='oauth'?'user':'tenant',tenant_context_header:input.tenant_context_header??null,oauth_issuer:input.oauth_issuer??null,oauth_client_id:input.oauth_client_id??null,oauth_scopes:input.oauth_scopes??null,has_oauth_client_secret:false,catalog_digest:null,last_discovered_at:null,catalog_tool_count:0,imported_tool_count:0,credentials:[]};}
    else{const saved=store.get(call.server_id);if(!saved)throw new McpSettingsError('MCP server unavailable. Check saved state.',404);server=structuredClone(saved);if(call.operation==='update-mcp-server'){if(Object.hasOwn(call.patch,'name')||Object.hasOwn(call.patch,'auth_type'))throw new McpSettingsError('Server ID and auth method cannot change.',422);Object.assign(server,structuredClone(call.patch));server.catalog_digest=null;server.last_discovered_at=null;}else{if(call.credential.auth_type!=='static_headers'||call.credential.credential_scope!=='tenant')throw new McpSettingsError('Static headers use organization credentials.',422);const headers=call.credential.payload?.headers;if(!headers||typeof headers!=='object'||!Object.keys(headers).length)throw new McpSettingsError('At least one header is required.',422);const result:McpCredentialResponse={id:'credential:'+server.id,server_id:server.id,credential_scope:'tenant',user_id:null,auth_type:'static_headers',status:'active',background_safe:false,refreshable:false,needs_reauth:false,token_expires_at:null,created_at:null,updated_at:null};server.credentials=[...server.credentials.filter(item=>item.credential_scope!=='tenant'),{credential_scope:'tenant',user_id:null,auth_type:'static_headers',status:'active',background_safe:false,refreshable:false}];store.set(server.id,structuredClone(server));let changed=mcpChanged.get(toolsTenantKey(context));if(!changed){changed=new Set();mcpChanged.set(toolsTenantKey(context),changed);}changed.add(server.id);return result;}}
    signal.throwIfAborted();store.set(server.id,structuredClone(server));let changed=mcpChanged.get(toolsTenantKey(context));if(!changed){changed=new Set();mcpChanged.set(toolsTenantKey(context),changed);}changed.add(server.id);return structuredClone(server);
  }
  async function mcpCatalog(context:ToolsOperationContext,call:{operation:'list-mcp-catalog'|'install-mcp-catalog';catalog_id?:string;default_credential_scope?:'user'|'tenant'|null},signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();const read=call.operation==='list-mcp-catalog';
    if(context.host.configurationScope==='override')throw new ToolsOperationError('Hosted MCP providers are installed in tenant configuration.',403);
    if(context.host.state!=='ready'||!read&&!context.host.permissions.manage)throw new ToolsOperationError('Only an admin can install MCP providers.',403);
    if(context.host.mcpCatalog&&(read?!context.host.mcpCatalog.list:!context.host.mcpCatalog.install))throw new ToolsOperationError('Hosted MCP catalog is unavailable in this workspace.',501);
    if(!context.host.operationsUrl){if(read)return[];throw new ToolsOperationError('No hosted MCP provider is available in this workspace.',501);}
    const params=new URLSearchParams({context:toolsResourceKey(context),...(read?{operation:call.operation}:{})});let response:Response;
    try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(call)})});}catch(reason){signal.throwIfAborted();if(!read)throw new ToolsOperationError('The install outcome is unknown. Check saved MCPs before retrying.',202);throw reason;}
    const body:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError((body as {message?:string}|null)?.message??'Hosted MCP request failed.',response.status);return body;
  }
  async function maintenance(context:ToolsOperationContext,call:{operation:string;module_name?:string;agentId?:string;toolId?:string},signal:AbortSignal):Promise<unknown>{
    signal.throwIfAborted();const read=['list-toolkits','export-toolkit'].includes(call.operation);
    if(context.host.state!=='ready'||!read&&!context.host.permissions.manage)throw new ToolsOperationError('Only an admin can manage uploaded modules.',403);
    const params=new URLSearchParams({context:toolsResourceKey(context),...Object.fromEntries(Object.entries(call).filter((entry):entry is [string,string]=>entry[1]!==undefined))});
    let response:Response;try{response=await toolsFetch(context.host.operationsUrl!+(read?'?'+params:''),{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(call)})});}catch(reason){signal.throwIfAborted();if(!read)throw new ToolsOperationError('The deletion outcome is unknown. Reconcile before retrying.',202);throw reason;}
    const result:unknown=response.status===204?null:await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError((result as {message?:string}|null)?.message??'Uploaded module request failed.',response.status);return result;
  }
  async function toolkit(context: ToolsOperationContext, operation: 'validate-toolkit' | 'import-toolkit', draft: ToolModuleDraft, signal: AbortSignal, agentId?: string): Promise<unknown> {
    signal.throwIfAborted();
    if (!context.host.permissions.manage || context.host.state !== 'ready') throw new ToolsOperationError('Only an admin can manage tool modules.', 403);
    if (context.host.operationsUrl) {
      let response: Response;
      try { response = await toolsFetch(context.host.operationsUrl + '?' + new URLSearchParams({ context: toolsResourceKey(context) }), { signal, method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ operation, ...draft, ...(agentId ? { agent_id: agentId } : {}) }) }); }
      catch (reason) { signal.throwIfAborted();if (operation === 'import-toolkit') throw new ToolsOperationError('The import outcome is unknown. Refresh the catalog before retrying.', 202);throw reason; }
      const result: unknown = await response.json().catch(() => null);signal.throwIfAborted();
      if (!response.ok) throw new ToolsOperationError((result as { message?: string } | null)?.message ?? 'Module request failed.', response.status);
      return result;
    }
    const preview = await demoModulePreview(draft);signal.throwIfAborted();
    if (operation === 'validate-toolkit') return preview;
    if (!agentId) throw new ToolsOperationError('A target agent is required.', 422);
    let saved = modules.get(toolsTenantKey(context));if (!saved) { saved = new Map();modules.set(toolsTenantKey(context), saved); }
    saved.set(draft.module_name, structuredClone(draft));
    let rows = importedRows.get(toolsTenantKey(context));if (!rows) { rows = new Map();importedRows.set(toolsTenantKey(context), rows); }
    const currentIds = new Set(preview.tools.map(tool => 'module:' + draft.module_name + ':' + tool.export_name));
    for (const id of rows.keys()) if (id.startsWith('module:' + draft.module_name + ':') && !currentIds.has(id)) { rows.delete(id);records(toolsTenantKey(context)).delete(id); }
    const result: ToolModuleImportResult = { module_name: draft.module_name, sha256: preview.sha256, s3_key: 'demo/' + draft.module_name, tools: [] };
    for (const tool of preview.tools) {
      const id = 'module:' + draft.module_name + ':' + tool.export_name, previous = records(toolsTenantKey(context)).get(id), revision = (previous?.revision ?? 0) + 1;
      const agents=[...(previous?.agents??[]).filter(agent=>agent.id!==agentId),{id:agentId,name:agentId}];
      records(toolsTenantKey(context)).set(id, { id, source: 'toolkit', agentId, agents, name: tool.name, revision, description: tool.description, group: tool.group ?? null, tags: [...tool.tags], enabled: true, requiresApproval: false, inputSchema: tool.args_schema });
      rows.set(id, { id, name: tool.name.replace(/[_-]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase()), description: tool.description, group: tool.group ?? '', enabled: 'Enabled', toolInfo: { source: 'toolkit', agentId, agents, name: tool.name, revision, inputSchema: tool.args_schema } });
      result.tools.push({ name: tool.name, tool_id: id, export_name: tool.export_name, revision, status: previous ? 'updated' : 'created' });
    }
    return result;
  }
  function records(key: string) { let store = contexts.get(key); if (!store) { store = new Map(); contexts.set(key, store); } return store; }
  type Operation = { operation: 'retrieve' | 'update' | 'approval' | 'availability'; agentId?: string; toolId: string; patch?: import('./tool-settings.ts').ToolMetadataPatch; enabled?: boolean; timeout?: number };
  async function operate(context: ToolsOperationContext, call: Operation, signal: AbortSignal): Promise<ToolSettings> {
    signal.throwIfAborted();
    const permission = call.operation === 'retrieve' ? context.host.permissions.manage || context.host.permissions.approval : call.operation === 'approval' ? context.host.permissions.approval : context.host.permissions.manage;
    if (!permission || context.host.state !== 'ready') throw new ToolsOperationError('This tool is read-only.', 403);
    if (context.host.operationsUrl) {
      const read = call.operation === 'retrieve';
      const url = read ? `${context.host.operationsUrl}?${new URLSearchParams({ operation: call.operation, agentId: call.agentId ?? '', toolId: call.toolId, context: toolsResourceKey(context) })}` : context.host.operationsUrl;
      let response: Response;
      try { response = await toolsFetch(url, { signal, cache: 'no-store', ...(read ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(call) }) }); }
      catch (reason) { signal.throwIfAborted();if (!read) throw new ToolsOperationError('The save outcome is unknown. Reload current values before retrying.', 202);throw reason; }
      const body: unknown = await response.json().catch(() => null);signal.throwIfAborted();
      if (!response.ok) throw new ToolsOperationError((body as { message?: string } | null)?.message ?? 'Tool request failed.', response.status);
      try {
        const result = parseToolSettings(body);
        if (result.id !== call.toolId) throw new Error('The returned tool does not match this selection.');
        return result;
      } catch (reason) { if (!read) throw new ToolsOperationError('The save was accepted but could not be verified. Reload current values before retrying.', 202);throw reason; }
    }
    const store = records(toolsTenantKey(context)), saved = store.get(call.toolId);
    if (!saved) throw new ToolsOperationError('Tool unavailable. Refresh the list.', 404);
    const item = structuredClone(saved);
    if (call.operation === 'update') {
      if (!['custom','toolkit'].includes(item.source) || (item.source==='toolkit'?!item.agents?.some(agent=>agent.id===call.agentId):item.agentId!==call.agentId)) throw new ToolsOperationError('This tool is read-only.', 403);
      if (call.patch?.expected_revision !== item.revision) throw new ToolsOperationError('Tool changed elsewhere.', 409);
      const patch = call.patch!;
      if (Object.keys(patch).some(key => !['expected_revision', 'description', 'group', 'tags'].includes(key))) throw new ToolsOperationError('Unsupported metadata field.', 422);
      if (Object.hasOwn(patch, 'description')) item.description = patch.description ?? '';
      if (Object.hasOwn(patch, 'group')) item.group = patch.group ?? null;
      if (patch.tags) item.tags = [...patch.tags];
      item.revision++;
    } else if (call.operation === 'approval') {
      if (!context.host.mainAgentId || call.agentId !== context.host.mainAgentId) throw new ToolsOperationError('An approval agent is required.', 403);
      item.requiresApproval = call.enabled === true;
    } else if (call.operation === 'availability') item.enabled = call.enabled === true;
    signal.throwIfAborted();store.set(item.id, structuredClone(item));return item;
  }
  async function discoveryCall(context:ToolsOperationContext,serverId:string,operation:'read-mcp-catalog'|'test-mcp-server'|'delete-mcp-server',signal:AbortSignal,credentialScope?:McpCredentialScope):Promise<unknown>{
    signal.throwIfAborted();const read=operation==='read-mcp-catalog';if(context.host.state!=='ready'||!read&&(!context.host.permissions.manage||context.host.configurationScope==='override'))throw new McpDiscoveryError('Only an authorized admin can test or remove tenant MCP servers.',403);
    if(!context.host.operationsUrl){if(read)return noStoredCatalog;if(operation==='test-mcp-server')throw new McpDiscoveryError('Connection testing is unavailable because no MCP provider is connected.',501);const store=mcpRecords(toolsTenantKey(context));if(!store.has(serverId))throw new McpDiscoveryError('The MCP server is unavailable. Check saved servers.',404);store.delete(serverId);let removed=mcpDeleted.get(toolsTenantKey(context));if(!removed){removed=new Set();mcpDeleted.set(toolsTenantKey(context),removed);}removed.add(serverId);return{deleted:true,id:serverId,disabled_imported_tool_count:0};}
    const params=new URLSearchParams({context:toolsResourceKey(context),...(read?{operation,server_id:serverId}:{})});let response:Response;
    try{response=await toolsFetch(context.host.operationsUrl+'?'+params,{signal,cache:'no-store',...(read?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation,server_id:serverId,...(credentialScope?{credential_scope:credentialScope}:{})})})});}catch{signal.throwIfAborted();throw new McpDiscoveryError(read?'The saved catalog could not be read.':'The MCP operation outcome is unknown. Verify saved state before another write.',read?0:202);}
    const body:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(read&&response.status===404)return noStoredCatalog;if(!response.ok)throw mcpDiscoveryApiError(body,response.status,serverId);return body;
  }
  return {
    async readEffectiveResources(context,target,signal){return readToolsPolicy(await scopeCall(context,target,'read-effective-resources',signal),target);},
    async saveLeafBinding(context,target,type,id,enabled,signal){const value=await scopeCall(context,target,'save-leaf-binding',signal,type,id,enabled);try{return readLeafBinding(value,target,type,id);}catch{throw new ToolsOperationError('The leaf binding was accepted but its receipt is unconfirmed.',202);}},
    async deleteLeafBinding(context,target,type,id,signal){await scopeCall(context,target,'delete-leaf-binding',signal,type,id);},
    async sendAuthoringMessage(context,conversationId,intent,signal){const value=await authoringCall(context,{operation:'send-authoring-message',conversation_id:conversationId,intent},signal);try{return readToolAuthoringConversation(value);}catch{throw new ToolsOperationError('The message was accepted, but its outcome is unconfirmed. It has not been sent again.',202);}},
    async readAuthoringConversation(context,id,signal){const value=readToolAuthoringConversation(await authoringCall(context,{operation:'read-authoring-conversation',conversation_id:id},signal));if(value.conversation_id!==id)throw new ToolsOperationError('The authoring conversation identity changed.');return value;},
    async readArtifact(context,id,signal){return readToolDraftArtifact(await authoringCall(context,{operation:'read-artifact',artifact_id:id},signal),id);},
    async updateArtifactContent(context,id,content,signal){return acceptedArtifact(await authoringCall(context,{operation:'update-artifact-content',artifact_id:id,content},signal),id);},
    async updateArtifactState(context,id,state,signal){return acceptedArtifact(await authoringCall(context,{operation:'update-artifact-state',artifact_id:id,state},signal),id);},
    async validateAuthoringTool(context,agentId,options,signal){return readToolDraftValidation(await authoringCall(context,{operation:'validate-authoring-tool',agent_id:agentId,options},signal));},
    async registerTool(context,agentId,options,signal){const value=await authoringCall(context,{operation:'register-tool',agent_id:agentId,options},signal);return readToolRegistration(value,options.name);},
    async testIntegration(context,id,signal){
      signal.throwIfAborted();if(context.host.state!=='ready'||!context.host.permissions.manage||context.host.configurationScope==='override')throw new ToolsOperationError('Testing integrations is unavailable in this workspace.',403);
      if(context.host.integrations?.test===false||!context.host.operationsUrl)throw new ToolsOperationError('Connection testing is unavailable because no integration provider is connected.',501);
      let response:Response;try{response=await toolsFetch(context.host.operationsUrl+'?'+new URLSearchParams({context:toolsResourceKey(context)}),{signal,cache:'no-store',method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation:'test-integration',integration_id:id})});}catch{signal.throwIfAborted();throw new ToolsOperationError('The connection test outcome is unknown.',202);}
      const value:unknown=await response.json().catch(()=>null);signal.throwIfAborted();if(!response.ok)throw new ToolsOperationError('The connection could not be tested.',response.status);let result;try{result=readIntegrationTest(value);}catch{throw new ToolsOperationError('The test was accepted but its result could not be verified.',202);}integrationChanged.get(toolsTenantKey(context))?.delete(id);return result;
    },
    async createIntegration(context,options,signal){const value=await integrationCall(context,{operation:'create-integration',options},signal);const saved=readIntegrationWrite(value,{slug:options.slug});let changed=integrationChanged.get(toolsTenantKey(context));if(!changed){changed=new Set();integrationChanged.set(toolsTenantKey(context),changed);}changed.add(saved.id);return saved;},
    async updateIntegration(context,id,options,signal){const value=await integrationCall(context,{operation:'update-integration',integration_id:id,options},signal);const saved=readIntegrationWrite(value,{id});let changed=integrationChanged.get(toolsTenantKey(context));if(!changed){changed=new Set();integrationChanged.set(toolsTenantKey(context),changed);}changed.add(id);return saved;},
    async configureIntegration(context,id,options,signal){const value=await integrationCall(context,{operation:'configure-integration',integration_id:id,options},signal);const saved=readIntegrationWrite(value,{id});let changed=integrationChanged.get(toolsTenantKey(context));if(!changed){changed=new Set();integrationChanged.set(toolsTenantKey(context),changed);}changed.add(id);return saved;},
    async removeIntegrationCredential(context,id,signal){
      if(!isBuiltInKeyIntegration(id))throw new ToolsOperationError('Credential removal is unavailable for this integration.',422);
      const result=await integrationCall(context,{operation:'remove-integration',integration_id:id},signal);
      if(!result||typeof result!=='object'||!('success' in result)||result.success!==true)throw new ToolsOperationError('Credential removal was not confirmed.',202);
    },
    async retrieveIntegration(context,id,signal){const saved=readIntegration(await integrationCall(context,{operation:'retrieve-integration',integration_id:id},signal));if(saved.id!==id)throw new ToolsOperationError('Saved integration identity could not be verified.');return saved;},
    async readMcpCatalog(context,serverId,signal){const value=await discoveryCall(context,serverId,'read-mcp-catalog',signal);return value===noStoredCatalog?null:readSavedMcpCatalog(value);},
    async testMcpServer(context,serverId,credentialScope,signal){const value=await discoveryCall(context,serverId,'test-mcp-server',signal,credentialScope??undefined);try{return readSavedMcpCatalog(value);}catch{throw new McpDiscoveryError('Test was accepted but its result could not be verified. Check saved state before another remote test.',202);}},
    async deleteMcpServer(context,serverId,signal){return readMcpDeletion(await discoveryCall(context,serverId,'delete-mcp-server',signal),serverId);},
    async readSelfMcpCredential(context,serverId,signal){return readSelfOauth(await oauthCall(context,serverId,'read-self-mcp-credential',null,signal),serverId,principalId(context));},
    async startMcpOauth(context,serverId,options,signal){return readOauthStart(await oauthCall(context,serverId,'start-mcp-oauth',options,signal));},
    async mcpOauthStatus(context,serverId,flowId,signal){const value=await oauthCall(context,serverId,'mcp-oauth-status',{flow_id:flowId},signal);if(!value||typeof value!=='object'||!('status'in value)||!['pending','completed','failed'].includes(String(value.status)))throw Error('OAuth status could not be verified.');return{status:value.status as 'pending'|'completed'|'failed'};},
    async exchangeMcpOauth(context,serverId,options,signal){return readOauthCredential(await oauthCall(context,serverId,'exchange-mcp-oauth',options,signal),serverId,principalId(context));},
    mode: "demo",
    async createMcpServer(context,server,signal){const value=await mcpSettings(context,{operation:'create-mcp-server',server},signal);try{const saved=readMcpServer(value);if(saved.name!==server.name)throw new Error('Unexpected MCP server.');return saved;}catch{throw new McpSettingsError('Server creation was accepted but could not be verified. Check saved state before retrying.',202);}},
    async updateMcpServer(context,serverId,patch,signal){const value=await mcpSettings(context,{operation:'update-mcp-server',server_id:serverId,patch},signal);try{const saved=readMcpServer(value);if(saved.id!==serverId)throw new Error('Unexpected MCP server.');return saved;}catch{throw new McpSettingsError('Server settings were accepted but could not be verified. Check saved state before retrying.',202);}},
    async upsertMcpCredential(context,serverId,credential,signal){return readMcpCredential(await mcpSettings(context,{operation:'upsert-mcp-credential',server_id:serverId,credential},signal),serverId);},
    async listMcpCatalog(context,signal){return readMcpCatalog(await mcpCatalog(context,{operation:'list-mcp-catalog'},signal));},
    async installMcpCatalog(context,catalogId,options,signal){if(!catalogId.trim()||options.default_credential_scope!=null&&!['user','tenant'].includes(options.default_credential_scope))throw new Error('A provider identity and valid credential scope are required.');return readMcpInstall(await mcpCatalog(context,{operation:'install-mcp-catalog',catalog_id:catalogId,default_credential_scope:options.default_credential_scope},signal),catalogId);},
    async host(context, signal) {
      const params = new URLSearchParams({ context: toolsContextKey(context) });
      const response = await toolsFetch(`/demo/tools/host.json?${params}`, { signal, cache: 'no-store' });
      if (!response.ok) throw readResponseError('Could not verify Tools workspace.',response);
      const result = parseToolsHost(await response.json());
      result.identity??={tenantKey:"demo-tools",principalId:"demo-user"};signal.throwIfAborted();return result;
    },
    async list(section, signal, access) {
      signal.throwIfAborted();
      const assignedOnly = section === 'tools' && !access.permissions.manage;
      if (assignedOnly && !access.mainAgentId) return [];
      const path = assignedOnly ? `/demo/tools/assigned-tools.json?${new URLSearchParams({ agent: access.mainAgentId! })}` : `/demo/tools/${section}.json`;
      const response = await toolsFetch(path, { signal, cache: "no-store" });
      if (!response.ok) throw readResponseError("Could not load the demo catalog.",response);
      const parsed = parseCatalogRows(await response.json(), section);signal.throwIfAborted();
      const rows=section==='integrations'?parsed.filter(row=>!['slack','slack_agent','snowflake'].includes(row.id.toLowerCase())&&(!row.integrationInfo||integrationVisible(row.integrationInfo))):parsed;
      if(section==='integrations'){
        const tenant=toolsTenantKey({key:access.contextKey??'',host:access});
        const rowFor=(record:Integration,original?:CatalogRow):CatalogRow=>{
          const externalCredential=externalIntegrationCredentialLabel(record);
          return {...original,id:record.id,name:record.display_name,description:record.description,installation:externalCredential?(record.configured?'Installed':'Not installed'):original?.installation??(record.kind==='custom_api'?'Custom API':'Installed'),credentials:externalCredential??(record.configured?'Configured':'Needs API key'),connection:integrationChanged.get(tenant)?.has(record.id)?'No saved result':record.last_tested_at?record.last_test_error?'Failed':'Passed':'No saved result',integrationInfo:record};
        };
        if(access.operationsUrl)return rows.map(row=>row.integrationInfo?rowFor(row.integrationInfo,row):row);
        const records=integrationRecords(tenant);
        for(const row of rows){
          if(!row.integrationInfo||records.has(row.id))continue;
          if(externalIntegrationKey(row.integrationInfo)&&row.integrationInfo.source==='platform')platformIntegrations.add(platformIntegrationKey(tenant,row.id));
          records.set(row.id,structuredClone(row.integrationInfo));
        }
        return [...rows.map(row=>records.has(row.id)?rowFor(structuredClone(records.get(row.id)!),row):row),...[...records.values()].filter(record=>!rows.some(row=>row.id===record.id)).map(record=>rowFor(structuredClone(record)))];
      }
      if(section==='mcp-servers'&&!access.operationsUrl){const visible=rows.filter(row=>!mcpDeleted.get(toolsTenantKey({key:access.contextKey??'',host:access}))?.has(row.id)),store=mcpRecords(toolsTenantKey({key:access.contextKey??'',host:access}));for(const row of visible)if(row.mcpInfo&&!store.has(row.id))store.set(row.id,structuredClone(row.mcpInfo));return[...visible,...[...store.values()].filter(server=>!visible.some(row=>row.id===server.id)).map(server=>({id:server.id,name:server.display_name,description:server.description??''} as CatalogRow))].map(row=>{const server=store.get(row.id);if(!server)return row;const scopes=server.default_credential_scope==='tenant'?'Organization':'User',saved=server.credentials.some(item=>item.credential_scope===server.default_credential_scope&&item.status==='active');return{...row,name:server.display_name,description:server.description??'',...sdkRecordIcon(server),status:server.available?'Active':'Disabled',credentials:server.auth_type==='none'?'No auth required':scopes+' · '+(saved?'Saved':'Missing'),connection:mcpChanged.get(toolsTenantKey({key:access.contextKey??'',host:access}))?.has(server.id)?'Not tested':row.connection??'Not tested',tools:server.imported_tool_count,mcpInfo:structuredClone(server)};});}
      if (section !== 'tools' || access.operationsUrl) return rows;
      const store = records(toolsTenantKey({key:access.contextKey??'',host:access}));
      return [...rows, ...[...(importedRows.get(toolsTenantKey({key:access.contextKey??'',host:access}))?.values() ?? [])].filter(row => (!assignedOnly || row.toolInfo?.agentId === access.mainAgentId) && !rows.some(original => original.id === row.id))].filter(row=>!deleted.get(toolsTenantKey({key:access.contextKey??'',host:access}))?.has(row.id)).map(row => {
        let item = store.get(row.id);
        if (!item) {
          item = { id: row.id, name: row.name.toLowerCase().replaceAll(' ', '_'), source: row.id === 't-01' ? 'system' : 'custom', agentId: row.id === 't-01' ? null : access.mainAgentId, revision: 1, description: row.description, group: row.group || null, tags: [], enabled: row.enabled === 'Enabled', requiresApproval: false };
          store.set(item.id, item);
        }
        return structuredClone({ ...row, name:item.source==='toolkit'?item.name.replace(/[_-]+/g,' ').replace(/\b\w/g,char=>char.toUpperCase()):row.name, description: item.description, group: item.group ?? '', enabled: item.enabled ? 'Enabled' : 'Disabled', toolInfo: { source: item.source, agentId: item.agentId, name: item.name, revision: item.revision, ...(item.agents?{agents:item.agents}:{}),
          inputSchema: item.inputSchema ?? (row.id === 't-06' ? { type: 'object', properties: { customer_id: { type: 'string', description: 'Customer identifier.' } }, required: ['customer_id'] } : { type: 'object', properties: {} }) } });
      });
    },
    retrieveTool: (context, agentId, toolId, signal) => operate(context, { operation: 'retrieve', agentId, toolId }, signal),
    updateTool: (context, agentId, toolId, patch, signal) => operate(context, { operation: 'update', agentId, toolId, patch }, signal),
    setToolApproval: (context, agentId, toolId, enabled, signal) => operate(context, { operation: 'approval', agentId, toolId, enabled, timeout: 300 }, signal),
    setToolAvailability: (context, toolId, enabled, signal) => operate(context, { operation: 'availability', toolId, enabled }, signal),
    async runTool(context, agentId, toolName, args, signal) {
      signal.throwIfAborted();
      if (context.host.state !== 'ready' || !context.host.permissions.execute) throw new ToolsOperationError('Tool execution is unavailable in this workspace.', 403);
      if (!agentId.trim() || !toolName.trim()) throw new Error('No agent is available to run this tool.');
      if (!context.host.operationsUrl) return structuredClone({ preview: true, tool: toolName, arguments: args });
      let response:Response;try{response = await toolsFetch(context.host.operationsUrl, { method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ operation: 'run', agentId, toolName, arguments: args }) });}catch{signal.throwIfAborted();throw new ToolsOperationError('The tool execution outcome is unknown.',202);}
      if (response.status === 204) { signal.throwIfAborted();return undefined; }
      const result: unknown = await response.json().catch(()=>{throw new ToolsOperationError(response.ok?'The tool execution outcome is unknown.':'Tool execution was rejected.',response.ok?202:response.status);});signal.throwIfAborted();
      if (!response.ok) throw new ToolsOperationError((result as { message?: string } | null)?.message ?? 'Tool execution failed.', response.status);
      return result;
    },
    async validateToolkit(context, draft, signal) {
      const preview = parseModulePreview(await toolkit(context, 'validate-toolkit', draft, signal));
      if (preview.module_name !== draft.module_name) throw new Error('The returned preview does not match this module.');
      return preview;
    },
    async importToolkit(context, draft, agentId, signal) {
      if (!agentId.trim()) throw new Error('A target agent is required.');
      const result = await toolkit(context, 'import-toolkit', draft, signal, agentId);
      try { const imported = parseModuleImport(result);if (imported.module_name !== draft.module_name) throw new Error('Unexpected module.');return imported; } catch { throw new ToolsOperationError('The import was accepted but could not be verified. Refresh the catalog before retrying.', 202); }
    },
    async listToolkits(context,signal){
      if(context.host.operationsUrl)return parseToolkitList(await maintenance(context,{operation:'list-toolkits'},signal));signal.throwIfAborted();const result=[];
      for(const module of modules.get(toolsTenantKey(context))?.values()??[]){const preview=await demoModulePreview(module);signal.throwIfAborted();result.push({module_name:module.module_name,sha256:preview.sha256,s3_key:'demo/'+module.module_name,tools:preview.tools.map(tool=>{const id='module:'+module.module_name+':'+tool.export_name;return{name:tool.name,id,export_name:tool.export_name,revision:records(toolsTenantKey(context)).get(id)?.revision??null};})});}return result;
    },
    async exportToolkit(context,moduleName,signal){if(context.host.operationsUrl)return parseToolkitExport(await maintenance(context,{operation:'export-toolkit',module_name:moduleName},signal),moduleName);signal.throwIfAborted();const module=modules.get(toolsTenantKey(context))?.get(moduleName);if(!module)throw new ToolsOperationError('The uploaded module is unavailable.',404);const preview=await demoModulePreview(module);signal.throwIfAborted();return{module_name:moduleName,sha256:preview.sha256,source:module.source,tools:preview.tools};},
    async uninstallToolkit(context,moduleName,signal){if(context.host.operationsUrl)return parseToolkitUninstall(await maintenance(context,{operation:'uninstall-toolkit',module_name:moduleName},signal),moduleName);signal.throwIfAborted();if(!context.host.permissions.manage)throw new ToolsOperationError('This module is read-only.',403);const module=modules.get(toolsTenantKey(context))?.get(moduleName);if(!module)throw new ToolsOperationError('Module not found.',404);const removed=[...(importedRows.get(toolsTenantKey(context))?.keys()??[])].filter(id=>id.startsWith('module:'+moduleName+':'));for(const id of removed){importedRows.get(toolsTenantKey(context))?.delete(id);records(toolsTenantKey(context)).delete(id);}modules.get(toolsTenantKey(context))?.delete(moduleName);return{module_name:moduleName,removed_tools:removed};},
    async deleteAgentTool(context,agentId,toolId,signal){if(context.host.operationsUrl){await maintenance(context,{operation:'delete-agent-tool',agentId,toolId},signal);return;}signal.throwIfAborted();if(!context.host.permissions.manage)throw new ToolsOperationError('This tool is read-only.',403);const item=records(toolsTenantKey(context)).get(toolId);if(!item)throw new ToolsOperationError('Tool not found.',404);item.agents=(item.agents??[]).filter(agent=>agent.id!==agentId);},
    async deleteCatalogTool(context,toolId,signal){if(context.host.operationsUrl){await maintenance(context,{operation:'delete-catalog-tool',toolId},signal);return;}signal.throwIfAborted();if(!context.host.permissions.manage)throw new ToolsOperationError('This tool is read-only.',403);records(toolsTenantKey(context)).delete(toolId);importedRows.get(toolsTenantKey(context))?.delete(toolId);let ids=deleted.get(toolsTenantKey(context));if(!ids){ids=new Set();deleted.set(toolsTenantKey(context),ids);}ids.add(toolId);},
  };
}
