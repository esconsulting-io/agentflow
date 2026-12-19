import test from 'node:test';
import assert from 'node:assert/strict';
import { fixtureSession } from "./fixtures/workspace-session.ts";
import {createSdkToolsRepository,retireSdkToolsSession} from '../src/lib/sdk-tools-repository.ts';
import {ToolsOperationError} from '../src/lib/tool-settings.ts';
import {toolsContextKey} from '../src/lib/tools-workspace.ts';
import {toolsScopeTarget} from '../src/lib/tools-scope.ts';
import {toolRegistrationPayload,toolDraftForm,toolDraftContent} from '../src/lib/tool-authoring.ts';
import {McpDiscoveryError} from '../src/lib/mcp-discovery.ts';
import {sdkToolsApi} from './fixtures/sdk-tools-api.ts';
import {authorizedPath,rootId} from './fixtures/sdk-agents-api.ts';
import type {McpServerCreateRequest} from '@es-agentflow/sdk';
const signal=()=>new AbortController().signal;
async function setup(scoped=false){
 const wire=sdkToolsApi(),provider=wire.core.scopeProviders[0]!,context={provider,path:scoped?authorizedPath:null};
 const client=fixtureSession({endpoint:'https://sdk.example.invalid',strategy:{headers:async()=>({Authorization:'Bearer fixture-tools'}),refresh:async()=>{}},extra_headers:{'x-agentflow-scope-id':'stale-leaf','x-agentflow-scope-path':'[]'} });
 const repository=createSdkToolsRepository({client,context,fetch:wire.fetcher}),host=await repository.host(context,signal());return{wire,client,repository,context,owner:{key:toolsContextKey(context),host}};
}
const writes=(wire:ReturnType<typeof sdkToolsApi>)=>wire.calls.filter(call=>['PUT','PATCH','POST','DELETE'].includes(call.method)&&!call.path.endsWith('/validate'));
const status=(code:number)=>(error:unknown)=>error instanceof ToolsOperationError&&error.status===code;

test('SDK Tools uses server identity, exact MainAgent and admin authority, without selected-scope headers',async()=>{
 const {wire,repository,owner}=await setup();assert.equal(owner.host.identity?.tenantKey,'sdk-tools-a');assert.equal(owner.host.mainAgentId,rootId);assert.equal(owner.host.permissions.manage,true);
 const rows=await repository.list('tools',signal(),{...owner.host,contextKey:owner.key});assert.equal(rows[0]?.name,'SDK Echo');assert.equal(rows[0]?.toolInfo?.revision,1);
 assert(wire.calls.every(call=>call.authenticated&&call.scopeHeaders.length===0));assert.equal(writes(wire).length,0);
});
test('SDK tool metadata uses optimistic revision and independently confirms saved values',async()=>{
 const {wire,repository,owner}=await setup();const saved=await repository.updateTool(owner,rootId,'tool-sdk-one',{expected_revision:1,description:'Reviewed description',tags:['reviewed']},signal());
 assert.equal(saved.description,'Reviewed description');assert.equal(saved.revision,2);assert.deepEqual(wire.inspect().tools[0]?.tags,['reviewed']);
 await assert.rejects(repository.updateTool(owner,rootId,'tool-sdk-one',{expected_revision:1,description:'stale'},signal()),status(409));assert.equal(wire.inspect().tools[0]?.description,'Reviewed description');
});
test('SDK direct execution carries the verified selected path and rejects changed ancestry before dispatch',async()=>{
 const {wire,repository,owner,context}=await setup(true);
 await repository.runTool(owner,rootId,'sdk_echo',{text:'synthetic'},signal());
 const call=wire.calls.find(call=>call.path.endsWith('/sdk_echo/run'))!;
 assert.equal(call.scopeValues['x-agentflow-scope-provider'],context.path!.scope.provider);
 assert.equal(call.scopeValues['x-agentflow-scope-id'],context.path!.scope.scope_id);
 assert.deepEqual(JSON.parse(call.scopeValues['x-agentflow-scope-path']!),context.path!.path.map(ref=>({provider:ref.provider,scopeType:ref.scope_type,scopeId:ref.scope_id})));
 assert(wire.calls.filter(call=>!call.path.endsWith('/run')).every(call=>call.scopeHeaders.length===0));
 wire.core.scopePaths.set(context.path!.scope.scope_id,{...authorizedPath,path:[]});
 await assert.rejects(repository.runTool(owner,rootId,'sdk_echo',{text:'must not run'},signal()),status(403));
 assert.equal(wire.calls.filter(call=>call.path.endsWith('/sdk_echo/run')).length,1);
});
test('SDK approval and availability remain separate authoritative writes',async()=>{
 const {wire,repository,owner}=await setup();assert.equal((await repository.setToolApproval(owner,rootId,'tool-sdk-one',true,signal())).requiresApproval,true);assert.equal((await repository.setToolAvailability(owner,'tool-sdk-one',false,signal())).enabled,false);
 assert.deepEqual(writes(wire).map(call=>[call.method,call.body]),[['PUT',{approval_required:true}],['PATCH',{available:false}]]);
});
test('SDK principal change is rejected before metadata or credential dispatch',async()=>{
 const {wire,repository,owner}=await setup();wire.identity.user='different-user';await assert.rejects(repository.updateTool(owner,rootId,'tool-sdk-one',{expected_revision:1,description:'must not save'},signal()),status(403));assert.equal(writes(wire).length,0);
});
test('SDK permission revocation publishes read-only access and performs no stale mutation',async()=>{
 const {wire,repository,owner}=await setup();let manage=true;repository.subscribeHost!(host=>{manage=host.permissions.manage;});wire.identity.admin=false;
 await assert.rejects(repository.setToolAvailability(owner,'tool-sdk-one',false,signal()),status(403));assert.equal(manage,false);assert.equal(writes(wire).length,0);
});
test('SDK applied loss stays unconfirmed and is never automatically replayed',async()=>{
 const {wire,repository,owner}=await setup();wire.lostAfter.add('PATCH /api/v1/tools/tool-sdk-one');
 await assert.rejects(repository.updateTool(owner,rootId,'tool-sdk-one',{expected_revision:1,description:'Applied once'},signal()),status(202));assert.equal(wire.inspect().tools[0]?.description,'Applied once');assert.equal(writes(wire).length,1);
 const saved=await repository.retrieveTool(owner,rootId,'tool-sdk-one',signal());assert.equal(saved.description,'Applied once');assert.equal(writes(wire).length,1);
});
test('SDK acknowledged write followed by denied readback stays unconfirmed',async()=>{
 const {wire,repository,owner}=await setup();wire.failures.set('GET /api/v1/tools/tool-sdk-one',403);
 await assert.rejects(repository.updateTool(owner,rootId,'tool-sdk-one',{expected_revision:1,description:'Applied before denied readback'},signal()),status(202));assert.equal(writes(wire).length,1);assert.equal(wire.inspect().tools[0]?.revision,2);
});
test('SDK rejects malformed catalog instead of parser-synthesized empty success',async()=>{
 const {wire,repository,owner}=await setup();wire.malformed.add('GET /api/v1/tools');await assert.rejects(repository.list('tools',signal(),{...owner.host,contextKey:owner.key}));assert.equal(writes(wire).length,0);
});
test('SDK MCP metadata and replace-all credential writes are separate and public results omit headers',async()=>{
 const {wire,repository,owner}=await setup();const server=await repository.createMcpServer(owner,{name:'sdk_probe',display_name:'SDK probe',endpoint_url:'https://mcp.example.com',auth_type:'static_headers',allowed_credential_scopes:['tenant'],default_credential_scope:'tenant'} as McpServerCreateRequest,signal());
 const secret='fixture-only-tools-header';const credential=await repository.upsertMcpCredential(owner,server.id,{auth_type:'static_headers',credential_scope:'tenant',payload:{headers:{Authorization:secret}}},signal());
 assert(wire.hasSecret(server.id,secret));assert(!JSON.stringify(credential).includes(secret));assert(!JSON.stringify(wire.calls).includes(secret));assert.equal(writes(wire).length,2);
 const rows=await repository.list('mcp-servers',signal(),owner.host);assert.equal(rows[0]?.credentials,'Organization · Saved');assert.equal(await repository.readMcpCatalog(owner,server.id,signal()),null);
 const result=await repository.testMcpServer(owner,server.id,'tenant',signal());assert.equal(result.catalog_digest,'sdk-digest');await repository.deleteMcpServer(owner,server.id,signal());assert.equal(wire.inspect().servers.length,0);
});
test('SDK integrations preserve blank-key omission, revision and secret projection across distinct calls',async()=>{
 const {wire,repository,owner}=await setup();const secret='fixture-only-tools-api-key';const item=await repository.createIntegration(owner,{slug:'sdk_api',display_name:'SDK API',description:'SDK API',base_url:'https://api.example.com',auth_type:'api_key',auth_header_name:'X-API-Key',api_key:secret},signal());
 assert(wire.hasSecret(item.id,secret));assert(!JSON.stringify(item).includes(secret));const saved=await repository.updateIntegration(owner,item.id,{expected_revision:1,display_name:'Reviewed API',description:'Reviewed API',base_url:'https://api.example.com/v2',auth_header_name:'X-API-Key'},signal());assert.equal(saved.revision,2);assert(wire.hasSecret(item.id,secret));assert(!Object.hasOwn(writes(wire)[1]!.body,'credentials'));
 await repository.configureIntegration(owner,item.id,{credentials:{api_key:'replacement-fixture-only'}},signal());assert(wire.hasSecret(item.id,'replacement-fixture-only'));assert.equal((await repository.retrieveIntegration(owner,item.id,signal())).display_name,'Reviewed API');assert(!JSON.stringify(wire.calls).includes(secret));
});
test('SDK leaf binding dispatch validates the accepted ancestry and never modifies tenant resource defaults',async()=>{
 const {wire,repository,owner,context}=await setup(true),target=toolsScopeTarget(context)!;
 const before=wire.inspect();await repository.saveLeafBinding(owner,target,'tool','tool-sdk-one',false,signal());const call=writes(wire)[0]!;assert.deepEqual(call.body.path,target.path);assert.equal(call.body.binding_action,'remove');assert.deepEqual(call.body.binding_document,{enabled:false});assert.deepEqual(wire.inspect(),before);
 await assert.rejects(repository.saveLeafBinding(owner,{...target,path:[]},'tool','tool-sdk-one',true,signal()),status(403));assert.equal(writes(wire).length,1);
});
test('SDK caller cancellation before dispatch sends no request',async()=>{
 const {wire,repository,context}=await setup();const controller=new AbortController();controller.abort();const count=wire.calls.length;await assert.rejects(repository.host(context,controller.signal));assert.equal(wire.calls.length,count);
});
test('SDK owner epochs reject a stale A operation after an observed A/B/A change',async()=>{
 const {wire,repository,owner,context}=await setup();let published=owner.host;repository.subscribeHost!(host=>{published=host;});wire.identity.user='second-principal';await repository.host(context,signal());wire.identity.user='sdk-tools-user';const restored=await repository.host(context,signal());assert.notEqual(restored.identity?.authEpoch,owner.host.identity?.authEpoch);
 await assert.rejects(repository.setToolAvailability(owner,'tool-sdk-one',false,signal()),status(403));assert.equal(writes(wire).length,0);assert.equal(published.permissions.manage,true);assert.equal(published.identity?.authEpoch,restored.identity?.authEpoch);
});
test('SDK sign-out retires captured Tools owners before another request',async()=>{
 const {wire,repository,owner,client}=await setup();retireSdkToolsSession(client);const count=wire.calls.length;await assert.rejects(repository.setToolAvailability(owner,'tool-sdk-one',false,signal()),status(401));assert.equal(wire.calls.length,count);
});
test('SDK authoring consumes a real SDK conversation stream and reads persisted messages independently',async()=>{
 const {wire,repository,owner}=await setup();const result=await repository.sendAuthoringMessage(owner,null,{id:'user-sdk-intent',text:'Design an echo tool',autoSend:false},signal());assert.equal(result.conversation_id,'conversation-sdk-tools');assert.equal(result.messages.at(-1)?.text,'Describe the inputs for your SDK tool.');assert.equal(wire.calls.filter(call=>call.path.endsWith('/chat')).length,1);
 const opened=wire.calls.find(call=>call.path==='/api/v1/conversations'&&call.method==='POST')!;
 assert.deepEqual(opened.body.origin_metadata,{surface:'tools_settings'});
 assert.equal(opened.body.agent_id,wire.core.roots.find(agent=>agent.name==='ResourceAuthorAgent')!.id);
 const restored=await repository.readAuthoringConversation(owner,result.conversation_id,signal());assert.equal(restored.messages.length,2);assert.equal(wire.calls.filter(call=>call.path.endsWith('/chat')).length,1);
});
test('SDK uploaded module validates, imports, archives, exports and uninstalls through independent server records',async()=>{
 const {wire,repository,owner}=await setup(),draft={module_name:'sdk_checks',filename:'sdk_checks.ts',source:'export function sdk_module() { return "okay"; }'};
 const preview=await repository.validateToolkit(owner,draft,signal()),saved=await repository.importToolkit(owner,draft,rootId,signal());assert.equal(preview.sha256,saved.sha256);assert.equal(wire.inspect().modules.length,1);assert.equal((await repository.listToolkits(owner,signal()))[0]?.tools[0]?.id,saved.tools[0]?.tool_id);assert.equal((await repository.exportToolkit(owner,draft.module_name,signal())).source,draft.source);
 await repository.uninstallToolkit(owner,draft.module_name,signal());assert.equal(wire.inspect().modules.length,0);assert.equal(wire.inspect().tools.length,1);
});
test('SDK OAuth polls a Core-owned flow and verifies the current-user credential without exchanging a code',async()=>{
 const {wire,repository,owner}=await setup();wire.seedOauth();assert.equal(await repository.readSelfMcpCredential(owner,'oauth-sdk-server',signal()),null);
 const start=await repository.startMcpOauth(owner,'oauth-sdk-server',{redirect_uri:'https://app.example.com/mcp/oauth/callback',credential_scope:'user'},signal());assert.ok(start.flow_id);const flow=await repository.mcpOauthStatus!(owner,'oauth-sdk-server',start.flow_id,signal());assert.equal(flow.status,'completed');const saved=await repository.readSelfMcpCredential(owner,'oauth-sdk-server',signal());assert.equal(saved?.user_id,owner.host.identity?.principalId);await assert.rejects(repository.exchangeMcpOauth(owner,'oauth-sdk-server',{code:'synthetic-sensitive-code',state:'stale-state',redirect_uri:'https://app.example.com/mcp/oauth/callback'},signal()),/previous login flow/);assert(!JSON.stringify(wire.calls).includes('synthetic-sensitive-code'));
});
test('SDK draft registration keeps the typed create envelope and persists a separately verified marker',async()=>{
 const {wire,repository,owner}=await setup();wire.seedDraft();const draft=await repository.readArtifact(owner,'draft-sdk-tool',signal()),content=toolDraftContent(toolDraftForm(draft))!,payload=toolRegistrationPayload(content);assert.equal((await repository.validateAuthoringTool(owner,rootId,payload,signal())).valid,true);
 const asynchronous={...payload,function_code:payload.function_code.replace('export function','export async function')};
 const receipt=await repository.registerTool(owner,rootId,asynchronous,signal());assert.equal(receipt.id,'registered-sdk-tool');await repository.updateArtifactState(owner,draft.id,{created:true,tool_id:receipt.id},signal());const persisted=await repository.readArtifact(owner,draft.id,signal());assert.equal(persisted.state.tool_id,receipt.id);assert.deepEqual(wire.inspect().tools.find(item=>item.id===receipt.id)?.agents,[]);const calls=wire.calls.filter(call=>call.method==='POST'&&call.path==='/api/v1/tools');assert.equal(calls.length,1);assert.equal(calls[0]!.body.supports_async,false);assert.equal(calls[0]!.body.function_code,asynchronous.function_code);assert(!Object.hasOwn(calls[0]!.body,'auth'));
});
test('SDK MCP uncertain tests preserve the domain error needed to lock the existing journal',async()=>{
 const {wire,repository,owner}=await setup();wire.seedOauth();wire.failures.set('POST /api/v1/mcp-servers/oauth-sdk-server/test',503);await assert.rejects(repository.testMcpServer(owner,'oauth-sdk-server','user',signal()),error=>error instanceof McpDiscoveryError&&error.status===202);assert.equal(wire.calls.filter(call=>call.path.endsWith('/test')).length,1);
});
test('SDK hosted MCP items envelope installs a provider and independently reads its server and provisioned tool',async()=>{
 const {wire,repository,owner}=await setup();const catalog=await repository.listMcpCatalog(owner,signal());assert.equal(catalog[0]?.catalog_id,'sdk-hosted-docs');const installed=await repository.installMcpCatalog(owner,'sdk-hosted-docs',{},signal());assert.equal(installed.server?.id,'sdk-hosted-server');assert.equal(wire.inspect().servers.length,1);assert.equal((await repository.list('mcp-servers',signal(),owner.host))[0]?.name,'SDK Hosted Docs');assert((await repository.list('tools',signal(),owner.host)).some(row=>row.toolInfo?.name==='sdk_hosted_lookup'));
});
test('SDK catalog reads the published integrations envelope without fabricating empty data',async()=>{
 const {repository,owner}=await setup();const created=await repository.createIntegration(owner,{slug:'sdk_catalog_api',display_name:'SDK Catalog API',description:'Synthetic catalog record',base_url:'https://api.example.com',auth_type:'none'},signal());const rows=await repository.list('integrations',signal(),owner.host);assert.equal(rows.length,1);assert.equal(rows[0]?.id,created.id);assert.equal(rows[0]?.name,'SDK Catalog API');assert.equal(rows[0]?.connection,'No saved result');
});

test('SDK unassigned custom tools retain catalog metadata editing and deletion',async()=>{
 const {wire,repository,owner}=await setup();await repository.deleteAgentTool(owner,rootId,'tool-sdk-one',signal());
 const loaded=await repository.retrieveTool(owner,'','tool-sdk-one',signal());assert.equal(loaded.agentId,null);assert.deepEqual(loaded.agents,[]);
 const saved=await repository.updateTool(owner,'',loaded.id,{expected_revision:loaded.revision,description:'Unassigned catalog edit'},signal());assert.equal(saved.description,'Unassigned catalog edit');assert.equal(saved.agentId,null);
 await repository.deleteCatalogTool(owner,loaded.id,signal());assert.equal(wire.inspect().tools.some(tool=>tool.id===loaded.id),false);
});
