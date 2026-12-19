import { jsonObject } from './json-values.ts';
import {
 runToolApiV1AgentsAgentIdToolsToolIdRunPost, getConversationApiV1ConversationsConversationIdGet,
 listConversationMessagesApiV1ConversationsConversationIdMessagesGet, getArtifactApiV1ArtifactsArtifactIdGet,
 updateArtifactContentApiV1ArtifactsArtifactIdContentPatch, updateArtifactStateApiV1ArtifactsArtifactIdStatePatch,
 createToolApiV1ToolsPost, validateToolDraftApiV1ToolsValidatePost,
 listCatalogToolsApiV1ToolsGet, listAgentToolsApiV1AgentsAgentIdToolsGet, getToolDetailApiV1ToolsToolIdGet,
 updateToolApiV1ToolsToolIdPatch, assignAgentToolsApiV1AgentsAgentIdToolsToolIdPut,
 unassignAgentToolsApiV1AgentsAgentIdToolsToolIdDelete, deleteToolApiV1ToolsToolIdDelete,
 getEffectiveConfigApiV1AdminScopesEffectiveConfigGet, putScopedResourceBindingApiV1AdminScopesResourceBindingsPut,
 deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete,
 listIntegrationsApiV1IntegrationsGet, createCustomApiIntegrationApiV1IntegrationsPost,
 updateCustomApiIntegrationApiV1IntegrationsIntegrationIdPatch, deleteIntegrationApiV1IntegrationsIntegrationIdDelete,
 getIntegrationApiV1IntegrationsIntegrationIdGet, testIntegrationApiV1IntegrationsIntegrationIdTestPost,
 getSettingsApiV1SettingsGet, listToolkitsApiV1ToolkitsGet, validateToolkitApiV1ToolkitsValidatePost,
 importToolkitApiV1ToolkitsImportPost, exportToolkitApiV1ToolkitsModuleNameExportGet, uninstallToolkitApiV1ToolkitsModuleNameDelete,
 listMcpServersApiV1McpServersGet, listMcpCatalogApiV1McpServersCatalogGet, installMcpCatalogEntryApiV1McpServersCatalogCatalogIdInstallPost,
 createMcpServerApiV1McpServersPost, updateMcpServerApiV1McpServersMcpServerIdPatch, upsertMcpCredentialApiV1McpServersMcpServerIdCredentialsPost,
 testMcpServerApiV1McpServersMcpServerIdTestPost, deleteMcpServerApiV1McpServersMcpServerIdDelete,
 listSelfMcpCredentialsApiV1McpServersMcpServerIdCredentialsSelfGet,
 getMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdGet, startMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsPost,
 completeMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdCompletePost,
} from '@es-agentflow/sdk';
import { parseEvent } from "./responses/events.ts";
import { parseConversationMessagePage, parseConversationMetadata } from "./responses/conversations.ts";
import { parseAgentToolSummary } from "./responses/tools.ts";
import { parseListedToolkit, parseToolkitExport as parseExport, parseToolkitValidationPreview, parseToolkitImportResult, parseToolkitUninstallResult } from "./responses/toolkits.ts";
import { parseMcpServer, parseMcpCatalogEntry, parseMcpCredential, parseMcpDiscovery, parseMcpOauthFlowStatus } from "./responses/mcp.ts";
import {findResourceAuthor} from './resource-author.ts';
import { authoringAgents, authoringArtifacts, authoringConversation, authoringEvents } from './core-authoring.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import { createSessionScopeDirectory } from "./local-workspace.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import {retryRead} from './read-recovery.ts';
import { sdkRecordIcon } from './record-icons.ts';
import type {WorkspaceSession} from './core-session.ts';
import { AgentFlowError } from "./responses/errors.ts";
import { parseToolDetail as parseTool, parseToolSummary } from "./responses/tools.ts";
import type { ToolDetail as Tool, ToolSummary } from "./responses/tools.ts";
import {toRaw} from 'vue';
import type {ToolsOperationContext,ToolsRepository} from './tools-repository';
import type {ToolsHost} from './tools-workspace';
import {toolsContextKey} from './tools-workspace.ts';
import type {WorkspaceContext} from './workspace-scope';
import type {CatalogRow,ToolsSection} from './tools-catalog';
import {parseToolSettings,ToolsOperationError} from './tool-settings.ts';
import {parseModuleImport,parseModulePreview} from './tool-module-import.ts';
import {parseToolkitExport,parseToolkitList,parseToolkitUninstall} from './tool-module-maintenance.ts';
import {readMcpCatalog,readMcpInstall,readMcpServer} from './mcp-catalog.ts';
import {readMcpCredential} from './mcp-settings.ts';
import {McpDiscoveryError,readMcpDeletion,readSavedMcpCatalog,mcpDiscoveryApiError} from './mcp-discovery.ts';
import {readOauthCredential,readOauthStart,readSelfOauth} from './mcp-oauth.ts';
import {externalIntegrationCredentialLabel,integrationVisible,isBuiltInKeyIntegration,readIntegration,readIntegrationWrite} from './integration-settings.ts';
import {readIntegrationTest} from './integration-testing.ts';
import {readLeafBinding,readToolsPolicy,toolsScopeTarget} from './tools-scope.ts';
import type {ToolsScopeTarget} from './tools-scope';
import {isObject,readToolAuthoringConversation,readToolDraftArtifact,readToolDraftValidation,readToolRegistration} from './tool-authoring.ts';
import type {ToolAuthoringConversation} from './tool-authoring';
import type {SessionAuthorityCache} from './session-authority-cache.ts';
import {createWarmFlight} from './in-flight-warmup.ts';

export interface SdkToolsOptions {client:WorkspaceSession;session?:WorkspaceSession;context:WorkspaceContext;fetch?:typeof fetch;authorityCache?:SessionAuthorityCache}
const retired=new WeakSet<WorkspaceSession>();
export function retireSdkToolsSession(client:WorkspaceSession){retired.add(client);}
class StaleToolsOwnerError extends ToolsOperationError{constructor(){super('Tools workspace changed. Reopen the workspace before continuing.',403);}}
const encoded=encodeURIComponent;
const isText=(value:unknown):value is string=>typeof value==='string'&&Boolean(value.trim());
function toolRecord(value:unknown):Tool{
 if(!isObject(value)||!isText(value.id)||!isText(value.name)||!['custom','system'].includes(String(value.source))||!['custom','system','toolkit','mcp_server'].includes(String(value.kind))||!Number.isSafeInteger(value.revision)||Number(value.revision)<1||typeof value.available!=='boolean'||!isObject(value.parameters)||!Array.isArray(value.tags)||!Array.isArray(value.agents))throw new Error('The current tool could not be verified.');
 return parseTool(value);
}
function settings(tool:ToolSummary & Partial<Pick<Tool,"parameters">>){
 return parseToolSettings({id:tool.id,name:tool.name,source:tool.kind==='mcp_server'?'mcp':tool.kind,agentId:tool.agents[0]?.id??null,agentName:tool.agents[0]?.name,revision:tool.revision,inputSchema:tool.parameters,agents:tool.agents,description:tool.description??'',group:tool.group,tags:tool.tags,enabled:tool.available,requiresApproval:tool.approval_required===true});
}
function toolRow(tool:ToolSummary & Partial<Pick<Tool,"parameters">>):CatalogRow{const current=settings(tool);return{id:tool.id,name:tool.display_name||tool.name,description:tool.description??'',...sdkRecordIcon(tool),enabled:tool.available?'Enabled':'Disabled',group:tool.group??'',toolInfo:current};}
const mcpRow=(value:unknown):CatalogRow=>{const server=readMcpServer(value),saved=server.credentials.some(item=>item.credential_scope===server.default_credential_scope&&item.status==='active');return{id:server.id,name:server.display_name,description:server.description??'',...sdkRecordIcon(server),status:server.available?'Active':'Disabled',credentials:server.auth_type==='none'?'No auth required':(server.default_credential_scope==='tenant'?'Organization':'User')+' · '+(saved?'Saved':'Missing'),connection:server.last_discovered_at?'Catalog saved':'Not tested',tools:server.imported_tool_count,mcpInfo:server};};
const integrationRow=(item:ReturnType<typeof readIntegration>):CatalogRow=>{
 const externalCredential=externalIntegrationCredentialLabel(item);
 const installed=item.provisioning?.installed||Boolean(externalCredential&&item.configured);
 return{id:item.id,name:item.display_name,description:item.description,installation:item.kind==='custom_api'?'Custom API':installed?'Installed':'Not installed',credentials:externalCredential??(item.auth_scheme==='none'?'No auth required':item.configured?'Saved':'Missing'),connection:item.last_tested_at?(item.last_test_error?'Failed':'Tested'):'No saved result',integrationInfo:item};
};

export function createSdkToolsRepository(options:SdkToolsOptions):ToolsRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});
 const key=toolsContextKey(context),target=toolsScopeTarget(context),tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant');
 const listeners=new Set<(host:ToolsHost)=>void>();let accepted:ToolsHost|null=null,sequence=0,observed=0,epoch=0,cacheVersion=0,revoked=false,alive=true;
 const cachedLists=new Map<ToolsSection,{epoch:number;cacheVersion:number;identity:string|null;rows:CatalogRow[]}>();
 const initialLists=new Map<ToolsSection,{epoch:number;cacheVersion:number;identity:string|null;at:number;rows:CatalogRow[]}>();
 const warmFlights=new Map<ToolsSection,ReturnType<typeof createWarmFlight<{host:ToolsHost;rows?:CatalogRow[];listError?:unknown}>>>();
 function cancelWarmups(){for(const flight of warmFlights.values())flight.cancel();warmFlights.clear();}
 function clearCaches(){cacheVersion++;cachedLists.clear();initialLists.clear();}
 const identity=(host:ToolsHost|null)=>host?.identity?JSON.stringify(host.identity):null;
 const authority=(host:ToolsHost|null)=>JSON.stringify([host?.identity?.tenantKey,host?.identity?.principalId,host?.permissions,host?.mainAgentId]);
 function publish(host:ToolsHost,order:number,isRevocation=false){if(order<observed)return;observed=order;revoked=isRevocation;if(authority(host)!==authority(accepted)){epoch++;clearCaches();}if(host.identity)host.identity={...host.identity,authEpoch:epoch};if(host.state!=='ready'||isRevocation)clearCaches();if(JSON.stringify(accepted)===JSON.stringify(host))return;accepted=host;for(const listener of listeners)listener(host);}
 function revoke(order:number){cancelWarmups();clearCaches();if(accepted)publish({...accepted,permissions:{manage:false,approval:false,execute:false},authoring:{send:false,read:false,updateContent:false,updateState:false,validate:false,register:false}},order,true);else revoked=true;}
 function active(signal:AbortSignal){signal.throwIfAborted();if(!alive||retired.has(options.client)||retired.has(options.session??options.client))throw new ToolsOperationError('The Tools session ended. Sign in again.',401);}
 async function operation(signal:AbortSignal,allowAuthorityCache=false){
  active(signal);const order=++sequence,headers={...await options.client.auth.headers()};active(signal);
  if(!hasSessionAuthorization(options.client, new Headers(headers)))throw new ToolsOperationError('Sign in before opening Tools.',401);
  const raw=new Map<string,unknown>();let attempted=false,acknowledged=false,rejected=false,writeAllowed:(()=>boolean)|null=null;
  const baseFetch=options.fetch??fetch;
  const transportFetch=options.authorityCache?options.authorityCache.wrapFetch(baseFetch,()=>allowAuthorityCache):baseFetch;
  const capture:typeof fetch=async(input,init)=>{
    active(signal);const url=new URL(typeof input==='string'?input:input instanceof URL?input:input.url),start=url.pathname.indexOf('/api/v1/'),path=url.pathname.slice(start),method=(init?.method??'GET').toUpperCase();
    const mutation=method!=='GET'&&!path.endsWith('/validate')&&!path.endsWith('/effective-config/resolve');
    if(mutation){if(!writeAllowed?.())throw new ToolsOperationError('Tools access changed before this request. Check your workspace permissions.',403);attempted=true;}
    const response=await transportFetch(input,{...init,signal:AbortSignal.any([signal,...(init?.signal?[init.signal]:[])])});
    if(mutation){acknowledged ||= response.ok;rejected ||= response.status>=400&&response.status<500&&response.status!==408;}
    if(response.status===401)revoke(order);
    if(response.ok&&response.status!==204&&!response.headers.get('content-type')?.includes('text/event-stream'))raw.set(method+' '+path,await response.clone().json());
    active(signal);return response;
   };
  const extra_headers=Object.fromEntries(Object.entries(options.client.transport.extra_headers).filter(([name])=>!name.toLowerCase().startsWith('x-agentflow-scope-')));
  const session:WorkspaceSession={
   endpoint:options.client.endpoint,
   transport:{extra_headers,timeout:options.client.transport.timeout},
   auth:{headers:async()=>({...headers}),refresh:async()=>{revoke(order);throw new ToolsOperationError('The Tools session changed. Check your workspace permissions.',401);}},
  };
  const request=scopedCoreSession(session,null,capture)(signal);
  const toolkits=()=>listToolkitsApiV1ToolkitsGet(request()).then(({data})=>data.map(row=>parseListedToolkit(row)));
  let resourceAuthorId:string|undefined;
  async function authorize():Promise<ToolsHost>{
   const [settingsResult,agentsResult,toolkitsResult]=await Promise.allSettled([
    getSettingsApiV1SettingsGet(request()),
    authoringAgents(request),
    toolkits(),
   ]);
   if(settingsResult.status==='rejected')throw settingsResult.reason;
   const facts=raw.get('GET /api/v1/settings');
   if(!isObject(facts)||!isText(facts.tenant_name)||!isText(facts.user_id))throw new ToolsOperationError('Tools identity could not be verified.',403);
   if(tenant!==null&&facts.tenant_name!==tenant){revoke(order);throw new ToolsOperationError('The selected Tools tenant changed.',403);}
   if(agentsResult.status==='rejected')throw agentsResult.reason;
   const agents=agentsResult.value,main=agents.find(agent=>agent.name==='MainAgent')??null,author=findResourceAuthor(agents);
   let manage=true;
   if(toolkitsResult.status==='rejected'){
    const error=toolkitsResult.reason;
    if(error instanceof AgentFlowError&&error.status_code===403)manage=false;
    else throw error;
   }else parseToolkitList(raw.get('GET /api/v1/toolkits'));
   resourceAuthorId=author?.id;
   const host:ToolsHost={state:'ready',mainAgentId:main?.id??null,agents:agents.map(agent=>({id:agent.id,name:agent.display_name||agent.name})),identity:{tenantKey:facts.tenant_name,principalId:facts.user_id},permissions:{manage,approval:manage,execute:true},configurationScope:target?'override':'tenant',mcpCatalog:{list:manage,install:manage},integrations:{list:manage,create:manage,update:manage,configure:manage,test:manage,retrieve:manage},authoring:{send:manage&&Boolean(author),read:true,updateContent:manage,updateState:manage,validate:manage,register:manage}};
   host.identity!.authEpoch=authority(host)===authority(accepted)?epoch:epoch+1;
   if(order<observed&&identity(host)!==identity(accepted))throw new StaleToolsOwnerError();
   return host;
  }
  return{session,request,toolkits,raw,order,authorize,get resourceAuthorId(){return resourceAuthorId;},fetcher:capture,allow(callback:()=>boolean){writeAllowed=callback;},get attempted(){return attempted;},get acknowledged(){return acknowledged;},get rejected(){return rejected;}};
 }
 type Operation=Awaited<ReturnType<typeof operation>>;
 async function mcpCatalog(op:Operation){
  const {data}=await listMcpCatalogApiV1McpServersCatalogGet(op.request());
  return data.map(row=>parseMcpCatalogEntry(row));
 }
 async function run<T>(owner:ToolsOperationContext|null,signal:AbortSignal,permission:'read'|'manage'|'execute'|'self',action:(op:Operation,host:ToolsHost)=>Promise<T>,scoped=false,allowAuthorityCache=false):Promise<T>{
  let op:Operation|null=null;
  try{
   op=await operation(signal,allowAuthorityCache);const host=await op.authorize();publish(host,op.order);
   if(owner&&(owner.key!==key||identity(owner.host)!==identity(host)||identity(accepted)!==identity(host)))throw new StaleToolsOwnerError();
   const allowed=()=>identity(accepted)===identity(host)&&(permission==='manage'?accepted?.permissions.manage===true:permission==='execute'?accepted?.permissions.execute===true:true);
   if(permission==='manage'&&(!host.permissions.manage||target&&!scoped)||permission==='execute'&&!host.permissions.execute)throw new ToolsOperationError('This operation is unavailable in the selected Tools workspace.',403);
   op.allow(allowed);const result=await action(op,host);signal.throwIfAborted();return result;
  }catch(error){
   if(op?.attempted&&(!op.rejected||op.acknowledged))throw new ToolsOperationError('The operation outcome is unconfirmed. Check saved state before another write.',202);
   const status=error instanceof ToolsOperationError?error.status:error instanceof AgentFlowError?error.status_code??0:0;
   if(status===403&&op&&!(error instanceof StaleToolsOwnerError))revoke(op.order);
   if(error instanceof McpDiscoveryError&&error.reauth)throw error;
   if(signal.aborted&&!op?.attempted)throw error;
   throw new ToolsOperationError(status===409?'Saved values changed. Reload before saving.':status===403?'Tools access was denied. Check your workspace permissions.':status===501?'This operation is unavailable in the connected service.':'The Tools request could not be verified.',status);
  }
 }
 const read=<T>(owner:ToolsOperationContext,signal:AbortSignal,action:(op:Operation,host:ToolsHost)=>Promise<T>)=>run(owner,signal,'read',action);
 const write=<T>(owner:ToolsOperationContext,signal:AbortSignal,action:(op:Operation,host:ToolsHost)=>Promise<T>,permission:'manage'|'execute'|'self'='manage',scoped=false)=>{cancelWarmups();clearCaches();return run(owner,signal,permission,action,scoped).finally(()=>clearCaches());};
 async function discovery<T>(work:Promise<T>):Promise<T>{try{return await work;}catch(error){if(error instanceof McpDiscoveryError)throw error;throw new McpDiscoveryError(error instanceof ToolsOperationError?error.message:'The MCP request could not be verified.',error instanceof ToolsOperationError?error.status:0);}}
 function checkTarget(value:ToolsScopeTarget){if(!target||JSON.stringify(value)!==JSON.stringify(target))throw new ToolsOperationError('The selected scope ancestry changed.',403);}
 async function verifyTarget(op:Operation,value:ToolsScopeTarget,signal:AbortSignal){checkTarget(value);const directory=createSessionScopeDirectory(options.client, op.session,op.fetcher);let actual:WorkspaceContext;try{actual=await directory.resolve(context.provider,context.path!.scope,signal);}catch(error){if(error instanceof AgentFlowError||signal.aborted)throw error;throw new ToolsOperationError('Scope ancestry could not be verified.',403);}if(toolsContextKey(actual)!==key)throw new ToolsOperationError('Scope ancestry changed.',403);}
 async function draftArtifact(op:Operation,id:string){
  const {data}=await getArtifactApiV1ArtifactsArtifactIdGet({...op.request(),path:{artifact_id:id}});
  return readToolDraftArtifact(data,id);
 }
 async function assignedTools(op:Operation,agent:string,includeUnavailable:boolean){
  const {data}=await listAgentToolsApiV1AgentsAgentIdToolsGet({...op.request(),path:{agent_id:agent},query:includeUnavailable?{include_unavailable:true}:{}});
  return data.map(row=>parseAgentToolSummary(row));
 }
 async function catalogTools(op:Operation){
  const {data}=await listCatalogToolsApiV1ToolsGet({...op.request(),query:{include_unavailable:true}});
  return data.map(row=>parseToolSummary(row));
 }
 async function currentTool(op:Operation,agent:string,id:string,includeUnavailable=true){
  const [result,agentTools]=await Promise.all([
   getToolDetailApiV1ToolsToolIdGet({...op.request(),path:{tool_id:id}}),
   agent?assignedTools(op,agent,includeUnavailable):Promise.resolve([]),
  ]);
  const tool=parseTool(result.data);
  if(tool.id!==id)throw new Error('Tool identity changed.');
  const own=agentTools.find(row=>row.id===id);
  return settings({...tool,approval_required:own?own.assignment.approval_required??own.approval_required:tool.approval_required});
 }
 async function authoring(op:Operation,id:string):Promise<ToolAuthoringConversation>{
  const [metadata,artifacts]=await Promise.all([
   getConversationApiV1ConversationsConversationIdGet({...op.request(),path:{conversation_id:id}}),authoringArtifacts(op.request,id),
  ]);
  if(parseConversationMetadata(metadata.data).id!==id)throw new Error('Conversation identity changed.');
  const messages=[];
  for(let offset=0;;){
   const result=await listConversationMessagesApiV1ConversationsConversationIdMessagesGet({...op.request(),path:{conversation_id:id},query:{limit:500,offset}});
   const page=parseConversationMessagePage(result.data);
   messages.push(...page.messages);
   offset+=page.messages.length;
   if(!page.messages.length||offset>=page.total)break;
  }
  return readToolAuthoringConversation({conversation_id:id,messages:messages.filter(message=>['user','assistant'].includes(message.role)).map(message=>({id:message.id,role:message.role,text:message.content})),artifacts:artifacts.filter(item=>item.artifact_type==='draft_tool').map(item=>({id:item.id,type:'draft_tool',title:isObject(item.content)&&isText(item.content.name)?item.content.name:'Tool draft',complete:true,persistable:true,version:0}))});
 }
 async function listSection(op:Operation,host:ToolsHost,section:Parameters<ToolsRepository['list']>[0]){
  if(section==='tools'){
   const [assigned,listedTools]=await Promise.all([
    host.mainAgentId?assignedTools(op,host.mainAgentId,host.permissions.manage):Promise.resolve([]),
    host.permissions.manage?catalogTools(op):Promise.resolve(null),
   ]);
   const catalog=listedTools??assigned;
   const wire=op.raw.get(host.permissions.manage?'GET /api/v1/tools':`GET /api/v1/agents/${encodeURIComponent(host.mainAgentId!)}/tools`);
   if(!Array.isArray(wire)||wire.length!==catalog.length)throw new Error('Invalid tool catalog.');
   return catalog.map(tool=>{const override=assigned.find(item=>item.id===tool.id);return toolRow({...tool,approval_required:override?override.assignment.approval_required??override.approval_required:tool.approval_required});});
  }
  if(section==='mcp-servers'){
   if(!host.permissions.manage)throw new ToolsOperationError('MCP server management requires a tenant admin.',403);
   (await listMcpServersApiV1McpServersGet(op.request())).data.map(row=>parseMcpServer(row));const raw=op.raw.get('GET /api/v1/mcp-servers');if(!Array.isArray(raw))throw new Error('Invalid MCP list.');return raw.map(mcpRow);
  }
  if(!host.permissions.manage)throw new ToolsOperationError('Integration access requires a tenant admin.',403);
  const {data:wire}=await listIntegrationsApiV1IntegrationsGet(op.request());if(!isObject(wire)||!Array.isArray(wire.integrations))throw new Error('Invalid integration list envelope.');return wire.integrations.map(readIntegration).filter(integrationVisible).map(integrationRow);
 }
 function isRetired(){return !alive||retired.has(options.client)||retired.has(options.session??options.client);}
 function executeHostAndList(section:ToolsSection,signal:AbortSignal){
  return run(null,signal,'read',async(op,host)=>{
   const canList=host.state==='ready'&&(section==='tools'||host.permissions.manage&&(section==='mcp-servers'||host.integrations?.list!==false));
   if(!canList)return{host};
   const startedEpoch=epoch,startedCacheVersion=cacheVersion,startedIdentity=identity(host);
   try{
    const rows=await retryRead(()=>listSection(op,host,section),signal);
    if(!isRetired()&&!revoked&&epoch===startedEpoch&&cacheVersion===startedCacheVersion&&identity(accepted)===startedIdentity){
     const snapshot=structuredClone(rows);
     cachedLists.set(section,{epoch,cacheVersion:startedCacheVersion,identity:startedIdentity,rows:snapshot});
     initialLists.set(section,{epoch,cacheVersion:startedCacheVersion,identity:startedIdentity,at:Date.now(),rows:structuredClone(snapshot)});
    }
    return{host,rows};
   }catch(listError){
    if(signal.aborted)throw listError;
    const status=listError instanceof ToolsOperationError?listError.status:listError instanceof AgentFlowError?listError.status_code??0:0;
    if(status===403&&!(listError instanceof StaleToolsOwnerError))revoke(op.order);
    return{host:accepted??host,listError};
   }
  },false,true);
 }
 const repository:ToolsRepository={mode:'live',subscribeHost(listener){listeners.add(listener);return()=>listeners.delete(listener);},
  cachedHost(requested){
   if(isRetired()||revoked||(requested&&toolsContextKey(requested)!==key)||!accepted||accepted.state!=='ready')return null;
   return structuredClone(accepted);
  },
  cachedList(section,access){
   if(isRetired()||revoked||!accepted||accepted.state!=='ready'||(access.contextKey??key)!==key||identity(access)!==identity(accepted))return null;
   const entry=cachedLists.get(section);
   if(!entry||entry.epoch!==epoch||entry.cacheVersion!==cacheVersion||entry.identity!==identity(accepted))return null;
   return structuredClone(entry.rows);
  },
  consumeInitialList(section,access){
   const entry=initialLists.get(section);
   initialLists.delete(section);
   if(!entry||isRetired()||revoked||!accepted||accepted.state!=='ready'||(access.contextKey??key)!==key||identity(access)!==identity(accepted)||entry.epoch!==epoch||entry.cacheVersion!==cacheVersion||entry.identity!==identity(accepted)||Date.now()-entry.at>5000)return null;
   return structuredClone(entry.rows);
  },
  host:(requested,signal)=>{cancelWarmups();if(requested&&toolsContextKey(requested)!==key)return Promise.reject(new ToolsOperationError('Tools workspace changed.',403));return run(null,signal,'read',async(_op,host)=>host);},
  hostAndList:(requested,section,signal)=>{
   if(requested&&toolsContextKey(requested)!==key)return Promise.reject(new ToolsOperationError('Tools workspace changed.',403));
   const adopted=warmFlights.get(section)?.adopt(signal);
   if(adopted)return adopted;
   return executeHostAndList(section,signal);
  },
  warmUp(section='tools'){
   if(isRetired()||revoked||(accepted?.state==='ready'&&cachedLists.has(section)))return;
   let flight=warmFlights.get(section);
   if(!flight){flight=createWarmFlight();warmFlights.set(section,flight);}
   flight.start(s=>executeHostAndList(section,s));
  },
  retire(){alive=false;cancelWarmups();clearCaches();listeners.clear();},
  list:(section,signal,access)=>read({key:access.contextKey??key,host:access},signal,async(op,host)=>{
   const startedEpoch=epoch,startedCacheVersion=cacheVersion,startedIdentity=identity(host);
   const rows=await listSection(op,host,section);
   if(!isRetired()&&!revoked&&epoch===startedEpoch&&cacheVersion===startedCacheVersion&&identity(accepted)===startedIdentity){
    cachedLists.set(section,{epoch,cacheVersion:startedCacheVersion,identity:startedIdentity,rows:structuredClone(rows)});
    initialLists.delete(section);
   }
   return rows;
  }),
  retrieveTool:(owner,agent,id,signal)=>read(owner,signal,(op,host)=>currentTool(op,agent,id,host.permissions.manage)),
  updateTool:(owner,agent,id,patch,signal)=>write(owner,signal,async op=>{await updateToolApiV1ToolsToolIdPatch({...op.request(),path:{tool_id:id},body:patch});const saved=await currentTool(op,agent,id);if(saved.revision<=patch.expected_revision||Object.hasOwn(patch,'description')&&saved.description!==(patch.description??'')||Object.hasOwn(patch,'group')&&saved.group!==patch.group||patch.tags&&JSON.stringify(saved.tags)!==JSON.stringify(patch.tags))throw new Error('Tool settings not confirmed.');return saved;}),
  setToolApproval:(owner,agent,id,enabled,signal)=>write(owner,signal,async(op,host)=>{if(agent!==host.mainAgentId)throw new ToolsOperationError('MainAgent changed.',403);await assignAgentToolsApiV1AgentsAgentIdToolsToolIdPut({...op.request(),path:{agent_id:agent,tool_id:id},body:{approval_required:enabled}});const saved=await currentTool(op,agent,id);if(saved.requiresApproval!==enabled)throw new Error('Approval not confirmed.');return saved;}),
  setToolAvailability:(owner,id,enabled,signal)=>write(owner,signal,async op=>{await updateToolApiV1ToolsToolIdPatch({...op.request(),path:{tool_id:id},body:{available:enabled}});await catalogTools(op);const raw=op.raw.get('GET /api/v1/tools');const value=Array.isArray(raw)?raw.find(item=>isObject(item)&&item.id===id):null;const saved=settings(parseToolSummary(value));if(saved.enabled!==enabled)throw new Error('Availability not confirmed.');return saved;}),
  runTool:(owner,agent,name,args,signal)=>write(owner,signal,async op=>{
   if(target)await verifyTarget(op,target,signal);
   const request=scopedCoreSession(op.session,context.path,op.fetcher)(signal);
   const {data}=await runToolApiV1AgentsAgentIdToolsToolIdRunPost({...request(),headers:{'Idempotency-Key':null},path:{agent_id:agent,tool_id:name},body:{arguments:jsonObject(args),stream:false}});
   if(!Array.isArray(data.events))throw new Error('Invalid tool execution result.');
   return data.events.map(row=>parseEvent(row));
  },'execute'),
  validateToolkit:(owner,draft,signal)=>write(owner,signal,async op=>{parseToolkitValidationPreview((await validateToolkitApiV1ToolkitsValidatePost({...op.request(),body:{source:draft.source,module_name:draft.module_name,filename:draft.filename??"module.ts"}})).data);return parseModulePreview(op.raw.get('POST /api/v1/toolkits/validate'));}),
  importToolkit:(owner,draft,agent,signal)=>write(owner,signal,async op=>{parseToolkitImportResult((await importToolkitApiV1ToolkitsImportPost({...op.request(),body:{source:draft.source,module_name:draft.module_name,filename:draft.filename??"module.ts",agent_id:agent}})).data);return parseModuleImport(op.raw.get('POST /api/v1/toolkits/import'));}),
  listToolkits:(owner,signal)=>read(owner,signal,async op=>{await op.toolkits();return parseToolkitList(op.raw.get('GET /api/v1/toolkits'));}),
  exportToolkit:(owner,name,signal)=>read(owner,signal,async op=>{parseExport((await exportToolkitApiV1ToolkitsModuleNameExportGet({...op.request(),path:{module_name:name}})).data);return parseToolkitExport(op.raw.get('GET /api/v1/toolkits/'+encoded(name)+'/export'),name);}),
  uninstallToolkit:(owner,name,signal)=>write(owner,signal,async op=>{parseToolkitUninstallResult((await uninstallToolkitApiV1ToolkitsModuleNameDelete({...op.request(),path:{module_name:name}})).data);return parseToolkitUninstall(op.raw.get('DELETE /api/v1/toolkits/'+encoded(name)),name);}),
  deleteAgentTool:(owner,agent,id,signal)=>write(owner,signal,async op=>{await unassignAgentToolsApiV1AgentsAgentIdToolsToolIdDelete({...op.request(),path:{agent_id:agent,tool_id:id}});}),
  deleteCatalogTool:(owner,id,signal)=>write(owner,signal,async op=>{await deleteToolApiV1ToolsToolIdDelete({...op.request(),path:{tool_id:id}});}),
  listMcpCatalog:(owner,signal)=>read(owner,signal,async op=>readMcpCatalog(await mcpCatalog(op))),
  installMcpCatalog:(owner,id,options,signal)=>write(owner,signal,async op=>{const catalog=(await mcpCatalog(op)).find(item=>item.catalog_id===id);if(!catalog||options.default_credential_scope&&options.default_credential_scope!==catalog.default_credential_scope)throw new ToolsOperationError('The selected provider configuration changed.',409);const server=parseMcpServer((await installMcpCatalogEntryApiV1McpServersCatalogCatalogIdInstallPost({...op.request(),path:{catalog_id:id}})).data);return readMcpInstall({catalog,server},id);}),
  createMcpServer:(owner,value,signal)=>write(owner,signal,async op=>{parseMcpServer((await createMcpServerApiV1McpServersPost({...op.request(),body:value})).data);return readMcpServer(op.raw.get('POST /api/v1/mcp-servers'));}),
  updateMcpServer:(owner,id,value,signal)=>write(owner,signal,async op=>{parseMcpServer((await updateMcpServerApiV1McpServersMcpServerIdPatch({...op.request(),path:{mcp_server_id:id},body:value})).data);const saved=readMcpServer(op.raw.get('PATCH /api/v1/mcp-servers/'+encoded(id)));if(saved.id!==id)throw new Error('MCP identity changed.');return saved;}),
  upsertMcpCredential:(owner,id,value,signal)=>write(owner,signal,async op=>{parseMcpCredential((await upsertMcpCredentialApiV1McpServersMcpServerIdCredentialsPost({...op.request(),path:{mcp_server_id:id},body:{...value,payload:value.payload==null?value.payload:jsonObject(value.payload)}})).data);return readMcpCredential(op.raw.get('POST /api/v1/mcp-servers/'+encoded(id)+'/credentials'),id);}),

  readMcpCatalog:async()=>null,
  testMcpServer:(owner,id,_scope,signal)=>discovery(write(owner,signal,async op=>readSavedMcpCatalog(parseMcpDiscovery((await testMcpServerApiV1McpServersMcpServerIdTestPost({...op.request(),path:{mcp_server_id:id}})).data)),'self',true)),
  deleteMcpServer:(owner,id,signal)=>discovery(write(owner,signal,async op=>{await deleteMcpServerApiV1McpServersMcpServerIdDelete({...op.request(),path:{mcp_server_id:id}});return{deleted:true as const,id};})),
  readSelfMcpCredential:(owner,id,signal)=>read(owner,signal,async(op,host)=>readSelfOauth((await listSelfMcpCredentialsApiV1McpServersMcpServerIdCredentialsSelfGet({...op.request(),path:{mcp_server_id:id}})).data.map(row=>parseMcpCredential(row)),id,host.identity!.principalId)),
  startMcpOauth:(owner,id,value,signal)=>write(owner,signal,async op=>readOauthStart((await startMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsPost({...op.request(),path:{mcp_server_id:id},body:{completion_url:value.redirect_uri}})).data),'self',true),
  completeMcpOauth:(owner,id,flowId,code,signal)=>write(owner,signal,async op=>{
   const result=await completeMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdCompletePost({...op.request(),path:{mcp_server_id:id,flow_id:flowId},body:{code}});
   if(parseMcpOauthFlowStatus(result.data).status!=='completed')throw new ToolsOperationError('The connection was not confirmed.',409);
  },'self',true),
  mcpOauthStatus:(owner,id,flowId,signal)=>read(owner,signal,async op=>parseMcpOauthFlowStatus((await getMcpOauthFlowApiV1McpServersMcpServerIdOauthFlowsFlowIdGet({...op.request(),path:{mcp_server_id:id,flow_id:flowId}})).data)),
  exchangeMcpOauth:async()=>{throw new ToolsOperationError('This OAuth return belongs to the previous login flow. Return to Tools and reconnect your account.',409);},
  createIntegration:(owner,value,signal)=>write(owner,signal,async op=>{
   const {data}=await createCustomApiIntegrationApiV1IntegrationsPost({...op.request(),body:value});
   return readIntegrationWrite(data,{slug:value.slug});
  }),
  updateIntegration:(owner,id,value,signal)=>write(owner,signal,async op=>{
   const {data}=await updateCustomApiIntegrationApiV1IntegrationsIntegrationIdPatch({...op.request(),path:{integration_id:id},body:value});
   return readIntegrationWrite(data,{id});
  }),
  configureIntegration:(owner,id,value,signal)=>write(owner,signal,async op=>{
   const request=op.request();
   const {data}=await request.client.put({...request,url:'/api/v1/integrations/{integration_id}',path:{integration_id:id},headers:{'Content-Type':'application/json'},body:{credentials:value.credentials}});
   return readIntegrationWrite(data,{id});
  }),
  removeIntegrationCredential:(owner,id,signal)=>write(owner,signal,async op=>{
   if(!isBuiltInKeyIntegration(id))throw new ToolsOperationError('Credential removal is unavailable for this integration.',422);
   const {data}=await deleteIntegrationApiV1IntegrationsIntegrationIdDelete({...op.request(),path:{integration_id:id}});
   if(data.success!==true)throw new Error('Credential removal was not confirmed.');
  }),
  retrieveIntegration:(owner,id,signal)=>read(owner,signal,async op=>{
   const {data}=await getIntegrationApiV1IntegrationsIntegrationIdGet({...op.request(),path:{integration_id:id}});
   return readIntegrationWrite(data,{id});
  }),
  testIntegration:(owner,id,signal)=>write(owner,signal,async op=>{
   const {data}=await testIntegrationApiV1IntegrationsIntegrationIdTestPost({...op.request(),path:{integration_id:id}});
   return readIntegrationTest(data);
  }),
  readEffectiveResources:(owner,value,signal)=>read(owner,signal,async op=>{await verifyTarget(op,value,signal);await getEffectiveConfigApiV1AdminScopesEffectiveConfigGet({...op.request(),query:{provider_id:value.provider_id,scope_type:value.scope_type,scope_id:value.scope_id}});return readToolsPolicy(op.raw.get('GET /api/v1/admin/scopes/effective-config'),value);}),
  saveLeafBinding:(owner,value,type,id,enabled,signal)=>write(owner,signal,async op=>{await verifyTarget(op,value,signal);await putScopedResourceBindingApiV1AdminScopesResourceBindingsPut({...op.request(),body:{...value,resource_type:type,resource_id:id,binding_action:enabled?'add':'remove',binding_document:{enabled}}});return readLeafBinding(op.raw.get('PUT /api/v1/admin/scopes/resource-bindings'),value,type,id);},'manage',true),
  deleteLeafBinding:(owner,value,type,id,signal)=>write(owner,signal,async op=>{await verifyTarget(op,value,signal);const {data}=await deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete({...op.request(),query:{...value,path:value.path.map(ref=>ref.scope_type+':'+ref.scope_id),resource_type:type,resource_id:id}});if(data.deleted!==true)throw new Error('Binding removal not confirmed.');},'manage',true),
  sendAuthoringMessage:(owner,id,intent,signal)=>write(owner,signal,async(op,host)=>{
   const {resourceAuthorId}=op;
   if(!host.authoring?.send||!resourceAuthorId)throw new ToolsOperationError('Resource Author is unavailable.',403);
   const origin={origin_type:'user_chat' as const,origin_metadata:{surface:'tools_settings'}};
   const conversation=await authoringConversation(op.request,resourceAuthorId,id,origin);
   if(conversation.agent_id!==resourceAuthorId||id&&conversation.id!==id)throw new Error('Conversation identity changed.');
   for await(const event of authoringEvents(op.request,conversation.agent_id,conversation.id,intent.text,intent.id,origin)){
    if(event.type==='error'||event.type==='run_cancelled')throw new Error('Tool authoring did not complete.');
   }
   return authoring(op,conversation.id);
  }),
  readAuthoringConversation:(owner,id,signal)=>read(owner,signal,op=>authoring(op,id)),
  readArtifact:(owner,id,signal)=>read(owner,signal,op=>draftArtifact(op,id)),
  updateArtifactContent:(owner,id,content,signal)=>write(owner,signal,async op=>{
   await updateArtifactContentApiV1ArtifactsArtifactIdContentPatch({...op.request(),path:{artifact_id:id},body:{content:jsonObject(content)}});
   return draftArtifact(op,id);
  }),
  updateArtifactState:(owner,id,state,signal)=>write(owner,signal,async op=>{
   await updateArtifactStateApiV1ArtifactsArtifactIdStatePatch({...op.request(),path:{artifact_id:id},body:{state:jsonObject(state)}});
   return draftArtifact(op,id);
  }),
  validateAuthoringTool:(owner,agent,value,signal)=>write(owner,signal,async op=>readToolDraftValidation((await validateToolDraftApiV1ToolsValidatePost({...op.request(),body:jsonObject(value)})).data)),
  registerTool:(owner,agent,value,signal)=>write(owner,signal,async op=>readToolRegistration((await createToolApiV1ToolsPost({...op.request(),body:value})).data,value.name)),
 };
 return repository;
}
