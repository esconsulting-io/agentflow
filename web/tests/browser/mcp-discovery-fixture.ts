import { chooseDrawerAction, drawerActionTrigger, expectDrawerActionEnabled } from './drawer-actions';
import {openMcpSettings} from './mcp-settings-fixture';
import {expect,type Page} from '@playwright/test';
import type { McpDiscovery as McpDiscoveryResponse, McpServer } from "../../src/lib/responses/mcp.ts";
import {installMcpOauth,panel,deferred} from './mcp-oauth-fixture';
export {panel,deferred};
export function discovery(overrides:Partial<McpDiscoveryResponse>={}):McpDiscoveryResponse{return{server_name:'Fictitious provider',server_version:'1.0',protocol_version:'2025-03-26',catalog_digest:'fixture-stored-digest',tools:[{remote_tool_name:'remote_lookup',title:'Remote lookup',description:'Find synthetic records.',input_schema:{type:'object',properties:{query:{type:'string'}},required:['query']},output_schema:null,tool_digest:'fixture-tool-digest',imported_tool_id:'mcp-tool-imported',imported_tool_name:'remote_lookup',imported_available:false,catalog_status:'active'}],...overrides};}
export async function installMcpDiscovery(page:Page){
 const oauth=await installMcpOauth(page),settings=oauth.settings;
 const service={oauth,settings,calls:[] as Record<string,any>[],catalog:discovery() as McpDiscoveryResponse|null,result:discovery({catalog_digest:'fixture-tested-digest',tools:[...discovery().tools,{...discovery().tools[0]!,remote_tool_name:'fresh_lookup',title:'Fresh lookup',description:'New synthetic discovery.',imported_tool_id:null,imported_tool_name:null,imported_available:false}]}),failure:new Map<string,{status:number;body:unknown}>(),before:async(_operation:string)=>{},failReadAfterTest:false,failReadAfterDelete:false,disconnectAfterDelete:false,disconnectBeforeDelete:false,disconnectAfterTest:false,
  addServer(id:string,patch:Partial<McpServer>){const original=settings.servers.get('static-server')!;settings.servers.set(id,{...structuredClone(original),id,name:id.replaceAll('-','_'),display_name:id,...patch});settings.sync();}
 };
 settings.api.catalogs.tools.push({id:'mcp-tool-imported',name:'Remote lookup',description:'Linked fixture MCP tool.',enabled:'Enabled',group:'MCP tools'});settings.servers.get('static-server')!.catalog_tool_count=1;settings.servers.get('static-server')!.imported_tool_count=1;settings.sync();
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url()),call=request.method()==='GET'?{operation:url.searchParams.get('operation'),server_id:url.searchParams.get('server_id')}:request.postDataJSON();if(!['read-mcp-catalog','test-mcp-server','delete-mcp-server'].includes(call.operation)){await route.fallback();return;}service.calls.push(structuredClone(call));await service.before(call.operation);const failure=service.failure.get(call.operation);if(failure){await route.fulfill({status:failure.status,json:failure.body});return;}
  const server=settings.servers.get(call.server_id);if(!server){await route.fulfill({status:404,json:{message:'Server is unavailable.'}});return;}
  if(call.operation==='read-mcp-catalog'){await route.fulfill(service.catalog?{json:structuredClone(service.catalog)}:{status:404,json:{message:'No persisted discovery.'}});return;}
  if(call.operation==='test-mcp-server'){if(call.credential_scope!==server.default_credential_scope){await route.fulfill({status:422,json:{message:'Unexpected stored credential scope.'}});return;}service.catalog=structuredClone(service.result);server.catalog_tool_count=service.result.tools.length;server.imported_tool_count=service.result.tools.filter(tool=>tool.imported_tool_id).length;settings.sync();if(service.failReadAfterTest)settings.api.failures.set('mcp-servers',503);if(service.disconnectAfterTest){service.disconnectAfterTest=false;await route.abort('failed');return;}await route.fulfill({json:structuredClone(service.result)});return;}
  if(service.disconnectBeforeDelete){service.disconnectBeforeDelete=false;await route.abort('failed');return;}settings.servers.delete(server.id);settings.headers.delete(server.id);settings.api.catalogs['mcp-servers']=settings.api.catalogs['mcp-servers'].filter(row=>row.id!==server.id);const linked=settings.api.catalogs.tools.find(row=>row.id==='mcp-tool-imported');if(linked)linked.enabled='Disabled';if(service.failReadAfterDelete)settings.api.failures.set('mcp-servers',503);if(service.disconnectAfterDelete){service.disconnectAfterDelete=false;await route.abort('failed');return;}await route.fulfill({json:{deleted:true,id:server.id,disabled_imported_tool_count:1}});
 });return service;
}
export const savedTools=(page:Page)=>panel(page).getByRole('region',{name:'Saved MCP tools',exact:true});
const connectionPanel = (page: Page) => panel(page).locator('acorn-panel[slot="companion"][label="Connection test"]');
export const connectionResults = (page: Page) => connectionPanel(page).getByRole('region', { name: 'Connection test results', exact: true });
export async function closeConnectionTest(page: Page) {
  await connectionPanel(page).getByRole('button', { name: /^(Close connection test|Back to details)$/ }).click();
  await expect(connectionResults(page)).toBeHidden();
}
export const testServer=(page:Page)=>panel(page).getByRole('button',{name:'Test connection',exact:true});
export const removeServerTrigger=(page:Page)=>drawerActionTrigger(panel(page));
export const chooseRemoveServer=(page:Page)=>chooseDrawerAction(panel(page), 'Remove server');
export const expectRemoveServerEnabled=(page:Page,enabled:boolean)=>expectDrawerActionEnabled(panel(page), 'Remove server', enabled);
export const refreshServers=(page:Page)=>page.getByRole('button',{name:'Check saved state',exact:true});
export const removal=(page:Page)=>page.getByRole('alertdialog',{name:'Remove MCP server?',exact:true});
export async function openServer(page:Page,name='Static connector'){await page.goto('/configuration/tools?section=mcp-servers');const manage=page.getByRole('button',{name:'Manage '+name,exact:true});await expect(manage).toBeEnabled();await manage.click();await expect(panel(page)).toBeVisible();await openMcpSettings(page);}
export async function confirmRemove(page:Page){await chooseRemoveServer(page);await removal(page).getByRole('button',{name:'Remove server',exact:true}).click();}
