import {mcpServerWire} from '../fixtures/sdk3-contract.ts';
import {addMcpVia} from './mcp-add-actions';
import type {Page} from '@playwright/test';
import type { McpCatalogEntry as McpCatalogItem, McpServer } from "../../src/lib/responses/mcp.ts";
import {installTools,openToolsSection} from './tools-fixture';
import {deferred} from './tools-settings-fixture';
export {deferred};
export function catalogItem(overrides:Partial<McpCatalogItem>={}):McpCatalogItem{return{catalog_id:'example-crm',display_name:'Example CRM',category:'Customer support',description:'Synthetic hosted CRM provider.',status:'supported',status_reason:'Synthetic provider is eligible.',source_urls:['https://crm.example.invalid/reference'],transport:'streamable_http',auth_type:'oauth',endpoint_url:'https://crm.example.invalid/mcp',server_name:'example_crm',icon:null,allowed_credential_scopes:['user','tenant'],default_credential_scope:'user',next_action:'oauth',installable:true,risk_tier:'low',read_write_notes:'Read-only synthetic example.',supports_secretless_discovery:false,supports_secretless_oauth_metadata:true,validation_notes:'Fixture provider only.',...(overrides.catalog_id?{endpoint_url:'https://'+overrides.catalog_id+'.example.invalid/mcp',server_name:overrides.catalog_id.replaceAll('-','_')}:{}),...overrides};}
export function catalogServer(overrides:Partial<McpServer>={}):McpServer{return mcpServerWire({id:'fixture-crm-server',name:'example_crm',display_name:'Example CRM',description:'Synthetic hosted CRM provider.',icon:null,endpoint_url:'https://crm.example.invalid/mcp',status:'active',auth_type:'oauth',allowed_credential_scopes:['user','tenant'],default_credential_scope:'user',tenant_context_header:null,oauth_issuer:null,oauth_client_id:null,oauth_scopes:null,has_oauth_client_secret:false,catalog_digest:null,last_discovered_at:null,catalog_tool_count:1,imported_tool_count:1,credentials:[],...overrides}) as unknown as McpServer;}
type CatalogCall={operation:string;catalog_id?:string;default_credential_scope?:'user'|'tenant'};
export async function installMcpCatalog(page:Page){
 const api=await installTools(page);api.host.operationsUrl='/demo/tools/manage.json';
 const capabilities={list:true,install:true};(api.host as any).mcpCatalog=capabilities;
 const service={api,capabilities,catalog:[catalogItem()],calls:[] as CatalogCall[],failures:new Map<string,{status:number;message:string}>(),before:async(_call:CatalogCall)=>{},disconnectBeforeCommit:false,disconnectAfterCommit:false,result:{catalog:catalogItem(),next_action:'oauth',message:'Provider installed; connect OAuth to use it.',server:catalogServer(),provisioned_tool_names:['example_lookup']},servers:new Map<string,McpServer>(),
  syncServer(server:McpServer){service.servers.set(server.id,structuredClone(server));api.catalogs['mcp-servers']=[...api.catalogs['mcp-servers'].filter(row=>row.id!==server.id),{id:server.id,name:server.display_name,description:server.description??'',status:server.available?'Active':'Disabled',credentials:'User · Missing',connection:'Not tested',tools:server.imported_tool_count,mcpInfo:structuredClone(server)} as any];},
 };
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url()),call=(request.method()==='GET'?{operation:url.searchParams.get('operation')??''}:request.postDataJSON()) as CatalogCall;
  if(!['list-mcp-catalog','install-mcp-catalog'].includes(call.operation)){await route.fallback();return;}
  service.calls.push(structuredClone(call));const failure=service.failures.get(call.operation);await service.before(call);if(failure){await route.fulfill({status:failure.status,json:{message:failure.message}});return;}
  if(call.operation==='list-mcp-catalog'){await route.fulfill({json:structuredClone(service.catalog)});return;}
  if(call.catalog_id!=='example-crm'||call.default_credential_scope!=='user'){await route.fulfill({status:422,json:{message:'Unexpected catalog identity or default credential scope.'}});return;}
  if(service.disconnectBeforeCommit){service.disconnectBeforeCommit=false;await route.abort('failed');return;}const result=structuredClone(service.result);if(result.server){service.syncServer(result.server);for(const name of result.provisioned_tool_names)api.catalogs.tools.push({id:'provisioned:'+name,name:name.replaceAll('_',' ').replace(/\b\w/g,c=>c.toUpperCase()),description:'Provisioned by the fixture MCP provider.',enabled:'Enabled',group:'MCP tools'});}
  if(service.disconnectAfterCommit){service.disconnectAfterCommit=false;await route.abort('failed');return;}await route.fulfill({json:result});
 });return service;
}
export const catalog=(page:Page)=>page.getByRole('region',{name:'MCP Catalog',exact:true});
export const card=(page:Page,name='Example CRM')=>catalog(page).getByRole('article').filter({has:page.getByRole('heading',{name,exact:true})});
export const install=(page:Page)=>card(page).getByRole('button',{name:'Install',exact:true});
export const showMcpCatalog=(page:Page)=>addMcpVia(page,'From catalog');
export async function openMcpCatalog(page:Page){await openToolsSection(page,'mcp-servers');await showMcpCatalog(page);}
