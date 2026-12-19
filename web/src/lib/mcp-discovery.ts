export interface McpDeleteResult {deleted:true;id:string}
import { AgentFlowError, isMcpReauthRequired } from "./responses/errors.ts";
import { parseMcpDiscovery as parseMcpDiscoveryResponse } from "./responses/mcp.ts";
import type { McpCredential as McpCredentialResponse, McpCredentialScope, McpDiscovery as McpDiscoveryResponse, McpServer } from "./responses/mcp.ts";
import type { McpReauthRequiredDetails } from "./responses/errors.ts";
import {mcpAuthReady} from './mcp-settings.ts';
import {ToolsOperationError} from './tool-settings.ts';

export class McpDiscoveryError extends ToolsOperationError{
 readonly reauth:McpReauthRequiredDetails|null;
 constructor(message:string,status=0,reauth:McpReauthRequiredDetails|null=null){super(message,status);this.reauth=reauth;}
}
export function readSavedMcpCatalog(value:unknown):McpDiscoveryResponse{
 const result=parseMcpDiscoveryResponse(value);
 if(!result||new Set(result.tools.map(tool=>tool.remote_tool_name)).size!==result.tools.length)throw new McpDiscoveryError('The saved MCP catalog could not be verified.');
 return{server_name:result.server_name,server_version:result.server_version,protocol_version:result.protocol_version,catalog_digest:result.catalog_digest,tools:result.tools.map(tool=>({remote_tool_name:tool.remote_tool_name,title:tool.title,description:tool.description,input_schema:structuredClone(tool.input_schema),output_schema:tool.output_schema?structuredClone(tool.output_schema):null,tool_digest:tool.tool_digest,imported_tool_id:tool.imported_tool_id,imported_tool_name:tool.imported_tool_name,imported_available:tool.imported_available,catalog_status:tool.catalog_status}))};
}
export function readMcpDeletion(value:unknown,serverId:string):McpDeleteResult{if(!value||typeof value!=='object'||!('deleted'in value)||value.deleted!==true||!('id'in value)||value.id!==serverId)throw new McpDiscoveryError('Removal could not be verified. Check saved servers before another write.',202);return{deleted:true,id:serverId};}
export function mcpStoredScope(server:McpServer):McpCredentialScope|null{if(server.auth_type==='none'&&!server.allowed_credential_scopes.length)return null;if(server.default_credential_scope!==null&&server.allowed_credential_scopes.includes(server.default_credential_scope))return server.default_credential_scope;const first=server.allowed_credential_scopes[0];if(!first)throw new McpDiscoveryError('This server has no saved credential scope.');return first;}
export function mcpCanTest(server:McpServer,self:McpCredentialResponse|null,selfState:'checking'|'ready'|'error'):boolean{return server.available&&mcpAuthReady(server)&&(server.auth_type!=='oauth'||selfState==='ready'&&self?.auth_type==='oauth'&&self.status==='active'&&!self.needs_reauth);}
export function mcpDiscoveryApiError(value:unknown,status:number,serverId:string):McpDiscoveryError{
 const details=isMcpReauthRequired(new AgentFlowError('MCP request rejected.',{status_code:status,body:value}));
 if(details&&(details.server_id===null||details.server_id===serverId))return new McpDiscoveryError(details.message||'Saved credentials need re-authorization.',status,details);
 return new McpDiscoveryError('The MCP request failed.',status);
}
