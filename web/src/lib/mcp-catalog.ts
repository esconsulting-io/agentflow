import { parseMcpCatalogEntry as parseMcpCatalogItem, parseMcpServer } from "./responses/mcp.ts";
import type { McpCatalogEntry as McpCatalogItem, McpServer } from "./responses/mcp.ts";
export interface McpCatalogInstallOptions { default_credential_scope?: import("./responses/mcp.ts").McpCredentialScope | null }
export interface McpCatalogInstallResponse {catalog:McpCatalogItem;next_action:McpCatalogItem['next_action'];message:string;server:McpServer|null;provisioned_tool_names:string[]}
import type {CatalogRow} from './tools-catalog.ts';
import {ToolsOperationError} from './tool-settings.ts';
const itemFields=['catalog_id','display_name','category','description','status','status_reason','source_urls','transport','auth_type','endpoint_url','server_name','icon','allowed_credential_scopes','default_credential_scope','next_action','installable','risk_tier','read_write_notes','supports_secretless_discovery','supports_secretless_oauth_metadata','validation_notes'] as const;
export function readMcpCatalogItem(value:unknown):McpCatalogItem{const item=parseMcpCatalogItem(value);if(!item||!item.source_urls.length||(item.default_credential_scope===null?item.allowed_credential_scopes.length>0:!item.allowed_credential_scopes.includes(item.default_credential_scope)))throw new Error('Invalid hosted MCP provider.');return structuredClone(Object.fromEntries(itemFields.map(key=>[key,item[key]]))) as unknown as McpCatalogItem;}
export function readMcpCatalog(value:unknown):McpCatalogItem[]{if(!Array.isArray(value))throw new Error('Invalid hosted MCP catalog.');const items=value.map(readMcpCatalogItem);if(new Set(items.map(item=>item.catalog_id)).size!==items.length)throw new Error('Duplicate hosted MCP provider identity.');return items;}
export function readMcpServer(value:unknown):McpServer{
 let server:McpServer;try{server=parseMcpServer(value);}catch{throw new Error('Invalid saved MCP server.');}
 if(server.default_credential_scope===null?server.allowed_credential_scopes.length>0:!server.allowed_credential_scopes.includes(server.default_credential_scope))throw new Error('Invalid saved MCP credential scope.');
 const {id,name,display_name,description,icon,endpoint_url,available,auth_type,allowed_credential_scopes,default_credential_scope,tenant_context_header,oauth_issuer,oauth_client_id,oauth_scopes,oauth_resource,has_oauth_client_secret,catalog_digest,last_discovered_at,catalog_tool_count,imported_tool_count}=server;
 return structuredClone({id,name,display_name,description,icon,endpoint_url,available,auth_type,allowed_credential_scopes,default_credential_scope,tenant_context_header,oauth_issuer,oauth_client_id,oauth_scopes,oauth_resource,has_oauth_client_secret,catalog_digest,last_discovered_at,catalog_tool_count,imported_tool_count,credentials:server.credentials.map(({credential_scope,user_id,auth_type,status,background_safe,refreshable})=>({credential_scope,user_id,auth_type,status,background_safe,refreshable}))});
}
export function readMcpInstall(value:unknown,catalogId:string):McpCatalogInstallResponse{
 if(!value||typeof value!=='object'||!('catalog'in value)||!('server'in value))throw new ToolsOperationError('The install result could not be verified. Check saved MCPs before retrying.',202);
 if('provisioned_tool_names'in value&&(!Array.isArray(value.provisioned_tool_names)||value.provisioned_tool_names.some(name=>typeof name!=='string')))throw new ToolsOperationError('The install receipt could not be verified.',202);
 const catalog=readMcpCatalogItem(value.catalog);if(catalog.catalog_id!==catalogId)throw new ToolsOperationError('The installed provider identity changed.',202);
 const server=value.server===null?null:readMcpServer(value.server);
 return{catalog,next_action:catalog.next_action,message:server?'MCP server installed.':'This provider needs setup before installation.',server,provisioned_tool_names:[]};
}
const matchKey=(value:string|null|undefined)=>value?.trim().toLowerCase()||null;
export function mcpProviderInstalled(item:McpCatalogItem,rows:readonly CatalogRow[]):boolean{
 const endpoint=matchKey(item.endpoint_url),names=[item.server_name,item.catalog_id,item.display_name].map(matchKey).filter(Boolean);
 return rows.some(row=>{const server=row.mcpInfo;return Boolean(endpoint&&endpoint===matchKey(server?.endpoint_url)||[server?.name,server?.display_name,row.name].map(matchKey).some(name=>name&&names.includes(name)));});
}
export function mcpInstallLabel(item:McpCatalogItem,installed:boolean,installAvailable:boolean):string{if(installed)return'Installed';if(!installAvailable)return'Install unavailable';if(item.installable)return'Install';return{oauth:'Connect OAuth',static_headers:'Add credentials',discover:'Discover tools',blocked:'Blocked',unsupported:'Unsupported'}[item.next_action];}
