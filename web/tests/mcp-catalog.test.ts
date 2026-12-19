import {mcpServerWire} from './fixtures/sdk3-contract.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import {mcpProviderInstalled,readMcpCatalog,readMcpInstall,readMcpServer} from '../src/lib/mcp-catalog.ts';
import {parseToolsHost} from '../src/lib/tools-workspace.ts';
import {createDemoToolsRepository} from '../src/lib/demo-tools-repository.ts';
const item={catalog_id:'example',display_name:'Example CRM',category:'CRM',description:'Synthetic catalog entry.',status:'supported',status_reason:'Supported in the synthetic world.',source_urls:['https://example.invalid/reference'],transport:'streamable_http',auth_type:'oauth',endpoint_url:'https://example.invalid/mcp',server_name:'example_crm',icon:null,allowed_credential_scopes:['user'],default_credential_scope:'user',next_action:'oauth',installable:true,risk_tier:'low',read_write_notes:'Read-only',supports_secretless_discovery:false,supports_secretless_oauth_metadata:true,validation_notes:'Fixture only.'};
const server=mcpServerWire({id:'server',name:'example_crm',display_name:'Example CRM',endpoint_url:'https://example.invalid/mcp',status:'active',auth_type:'oauth',allowed_credential_scopes:['user'],default_credential_scope:'user',catalog_tool_count:1,imported_tool_count:1,credentials:[]});
test('catalog readbacks reject malformed and duplicate identities and never accept backend installed flags',()=>{
 const parsed=readMcpCatalog([{...item,installed:true,client_secret:'fictitious'}]);assert.equal(Object.hasOwn(parsed[0]!,'installed'),false);assert.equal(Object.hasOwn(parsed[0]!,'client_secret'),false);assert.equal(mcpProviderInstalled(parsed[0]!,[]),false);
 assert.throws(()=>readMcpCatalog([item,item]),/Duplicate/);assert.throws(()=>readMcpCatalog([{...item,default_credential_scope:'tenant'}]),/Invalid/);assert.throws(()=>readMcpCatalog([{...item,source_urls:[]}]),/Invalid/);
});
test('installed state reconciles endpoint or normalized names independently from server IDs and display labels',()=>{
 const [provider]=readMcpCatalog([item]);const endpoint={id:'different',name:'Alias',description:'',mcpInfo:readMcpServer({...server,name:'other',display_name:'Other'})};assert.equal(mcpProviderInstalled(provider!,[endpoint]),true);
 const name={...endpoint,mcpInfo:readMcpServer({...server,name:' EXAMPLE_CRM ',display_name:'Alias',endpoint_url:'https://other.invalid/mcp'})};assert.equal(mcpProviderInstalled(provider!,[name]),true);assert.equal(mcpProviderInstalled(provider!,[{id:'none',name:'Unrelated',description:''}]),false);
});
test('accepted install response identity and public server read models retain uncertainty and strip write-only secrets',()=>{
 const result={catalog:item,next_action:'oauth',message:'Installed; connect OAuth.',server:{...server,oauth_client_secret:'fictitious-only'},provisioned_tool_names:['lookup']};const parsed=readMcpInstall(result,'example');assert.equal(Object.hasOwn(parsed.server!,'oauth_client_secret'),false);
 assert.throws(()=>readMcpInstall(result,'other'),(error:any)=>error.status===202);assert.throws(()=>readMcpInstall({...result,provisioned_tool_names:[42]},'example'),(error:any)=>error.status===202);assert.throws(()=>readMcpServer({...server,imported_tool_count:-1}),/Invalid/);
});
test('host catalog capabilities and override mode reject malformed metadata and prevent direct install dispatch',async()=>{
 const raw={state:'ready',permissions:{manage:true,approval:true,execute:true},mainAgentId:'main',mcpCatalog:{list:true,install:false},configurationScope:'tenant'};const host=parseToolsHost(raw);raw.mcpCatalog.install=true;assert.equal(host.mcpCatalog?.install,false);assert.throws(()=>parseToolsHost({...raw,mcpCatalog:{list:'yes',install:true}}),/capabilities/);assert.throws(()=>parseToolsHost({...raw,configurationScope:'unknown'}),/scope/);
 const repository=createDemoToolsRepository(),signal=new AbortController().signal;await assert.rejects(repository.installMcpCatalog({key:'fixture',host:{...host,configurationScope:'override'}},'example',{default_credential_scope:'user'},signal),(error:any)=>error.status===403);
});
