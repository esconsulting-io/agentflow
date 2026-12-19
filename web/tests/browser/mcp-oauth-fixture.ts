import {expect,type Page} from '@playwright/test';
import type { McpCredential } from "../../src/lib/responses/mcp.ts";
import {installMcpSettings,panel,deferred} from './mcp-settings-fixture';
import {catalogServer} from './mcp-catalog-fixture';
export {panel,deferred};
export const MCP_ROUTE='/configuration/tools?section=mcp-servers';
export const oauthCredential=(overrides:Partial<McpCredential>={}):McpCredential=>({id:'self-credential',server_id:'oauth-server',credential_scope:'user',user_id:'preview-user',auth_type:'oauth',status:'active',background_safe:false,refreshable:true,needs_reauth:false,token_expires_at:'2027-01-01T00:00:00Z',created_at:null,updated_at:null,...overrides});
const popups=new WeakMap<Page,Page>();
export async function installMcpOauth(page:Page){
 const settings=await installMcpSettings(page),identity={tenantKey:'preview-tenant',principalId:'preview-user'},flowId='fixture-flow-'+Math.random().toString(36).slice(2);
 Object.assign(settings.api.host,{identity});settings.servers.set('oauth-server',catalogServer({id:'oauth-server',name:'personal_docs',display_name:'Personal Docs',allowed_credential_scopes:['user'],default_credential_scope:'user'}));settings.sync();
 const service={settings,identity,self:[] as McpCredential[],calls:[] as Record<string,any>[],failure:new Map<string,number>(),before:async(_operation:string)=>{},status:'pending' as 'pending'|'completed'|'failed',needsReauth:false,expiresIn:600000,sync(){settings.sync();}};
 await page.route('**/demo/tools/manage.json*',async route=>{
  const request=route.request(),url=new URL(request.url()),call=request.method()==='GET'?{operation:url.searchParams.get('operation'),server_id:url.searchParams.get('server_id')}:request.postDataJSON();
  if(!['read-self-mcp-credential','start-mcp-oauth','exchange-mcp-oauth','mcp-oauth-status'].includes(call.operation)){await route.fallback();return;}
  service.calls.push(structuredClone(call));await service.before(call.operation);const status=service.failure.get(call.operation);if(status){await route.fulfill({status,json:{message:'Fixture request rejected.'}});return;}
  if(call.server_id!=='oauth-server'){await route.fulfill({status:404,json:{message:'Unknown server.'}});return;}
  if(call.operation==='read-self-mcp-credential'){await route.fulfill({json:structuredClone(service.self)});return;}
  if(call.operation==='start-mcp-oauth'){await route.fulfill({json:{flow_id:flowId,authorization_url:'https://provider.example.invalid/authorize?flow_id='+flowId,expires_at:new Date(Date.now()+service.expiresIn).toISOString()}});return;}
  if(call.operation==='mcp-oauth-status'){if(call.options?.flow_id!==flowId){await route.fulfill({status:404,json:{message:'Foreign flow'}});return;}await route.fulfill({json:{status:service.status}});return;}
  await route.fulfill({status:409,json:{message:'Provider callbacks are owned by Core.'}});
 });
 await page.context().route('https://provider.example.invalid/**',async route=>{
  if(new URL(route.request().url()).searchParams.get('flow_id')!==flowId){await route.fallback();return;}
  if(new URL(route.request().url()).pathname==='/complete'){if(service.status!=='failed'){service.status='completed';service.self=[oauthCredential({needs_reauth:service.needsReauth})];}await route.fulfill({contentType:'text/html',body:'<!doctype html><title>Provider result</title>Provider completed.'});return;}
  await route.fulfill({contentType:'text/html',body:`<!doctype html><title>Fictitious provider</title><a href="https://provider.example.invalid/complete?flow_id=${flowId}">Return authorization</a>`});
 });
 return service;
}
export async function openPersonal(page:Page){await page.goto(MCP_ROUTE);await page.getByRole('button',{name:'Manage Personal Docs',exact:true}).click();return panel(page);}
export async function connectPopup(page:Page){const popup=page.waitForEvent('popup');await panel(page).getByRole('button',{name:/^(Connect|Reconnect) my account$/}).click();const opened=await popup;popups.set(page,opened);await opened.waitForURL('https://provider.example.invalid/**');return opened;}
export async function beginOauth(page:Page){await openPersonal(page);return connectPopup(page);}
export async function providerReturn(page:Page){await popups.get(page)!.getByRole('link',{name:'Return authorization',exact:true}).click();}
