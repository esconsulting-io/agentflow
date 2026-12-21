import {viewportWidths} from './viewport-lanes';
import {test,expect} from '@playwright/test';
import {beginOauth,connectPopup,deferred,installMcpOauth,MCP_ROUTE,oauthCredential,openPersonal,panel,providerReturn} from './mcp-oauth-fixture';
import { clickSettledClose } from './drawer-actions';

test('local/tool.mcp.oauth.connect',async({page})=>{
 const api=await installMcpOauth(page);await openPersonal(page);
 await expect(panel(page).getByRole('button',{name:'Connect my account',exact:true})).toBeEnabled();
 await expect(panel(page).getByLabel(/token|secret/i)).toHaveCount(0);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close MCP settings',exact:true}));api.self=[oauthCredential({needs_reauth:true})];await page.getByRole('button',{name:'Manage Personal Docs',exact:true}).click();
 const connect=panel(page).getByRole('button',{name:'Reconnect my account',exact:true});await expect(connect).toBeEnabled();
 api.failure.set('start-mcp-oauth',503);await connect.click();await expect(panel(page).getByRole('alert')).toContainText(/could not start/i);await expect(connect).toBeEnabled();api.failure.clear();
 await connectPopup(page);expect(api.calls.filter(call=>call.operation==='start-mcp-oauth').at(-1)).toMatchObject({server_id:'oauth-server',options:{credential_scope:'user'}});await expect(page).toHaveURL(/configuration\/tools/);
 await providerReturn(page);await expect(panel(page).getByRole('status').filter({hasText:'Connected'})).toBeVisible();expect(api.calls.some(call=>call.operation==='exchange-mcp-oauth')).toBe(false);
});
test('local/tool.mcp.oauth.callback',async({page})=>{
 const api=await installMcpOauth(page);await beginOauth(page);await providerReturn(page);await expect(panel(page)).toContainText('Connected');
 expect(api.calls.filter(call=>call.operation==='mcp-oauth-status').length).toBeGreaterThan(0);expect(api.calls.filter(call=>call.operation==='exchange-mcp-oauth')).toHaveLength(0);
 await page.reload();await page.getByRole('button',{name:'Manage Personal Docs',exact:true}).click();await expect(panel(page)).toContainText('Connected');
});
test('local/tool.mcp.oauth.return',async({page})=>{
 const api=await installMcpOauth(page);await beginOauth(page);api.needsReauth=true;await providerReturn(page);
 await expect(panel(page).getByRole('alert')).toContainText(/credential could not be verified/);await expect(panel(page).getByRole('button',{name:'Connect my account',exact:true})).toBeEnabled();
 expect(api.calls.filter(call=>call.operation==='exchange-mcp-oauth')).toHaveLength(0);
});
test('OAuth pending start blocks duplicate dispatch and dismissal without storing authorization responses',async({page})=>{
 const api=await installMcpOauth(page),pending=deferred();api.before=async operation=>{if(operation==='start-mcp-oauth')await pending.promise;};await openPersonal(page);
 const connect=panel(page).getByRole('button',{name:'Connect my account',exact:true});await connect.click();await expect(connect).toBeDisabled();await connect.press('Enter');expect(api.calls.filter(call=>call.operation==='start-mcp-oauth')).toHaveLength(1);
 await expect(panel(page).getByRole('button',{name:'Close MCP settings',exact:true})).toBeEnabled();pending.resolve();
 expect(await page.evaluate(()=>Object.keys(sessionStorage).filter(key=>/mcp-oauth/.test(key)))).toEqual([]);
});
test('OAuth status recovery and provider refusals remain honest',async({page})=>{
 const api=await installMcpOauth(page);api.failure.set('read-self-mcp-credential',503);await openPersonal(page);await expect(panel(page).getByRole('alert')).toContainText('status could not be checked');
 api.failure.clear();await panel(page).getByRole('button',{name:'Retry account status',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Connect my account',exact:true})).toBeEnabled();
 await connectPopup(page);api.status='failed';await providerReturn(page);await expect(panel(page).getByRole('alert')).toContainText('provider did not complete');expect(api.self).toEqual([]);
});
test('OAuth native connection controls work at wide and narrow sizes',{tag:'@viewport-matrix'},async({page})=>{
 const api=await installMcpOauth(page),errors:string[]=[];page.on('pageerror',error=>errors.push(error.message));
 for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:900});api.self=[];api.status='pending';await openPersonal(page);const connect=panel(page).getByRole('button',{name:'Connect my account',exact:true});await connect.focus();await expect(connect).toBeInViewport();const popup=await connectPopup(page);api.status='failed';await providerReturn(page);await expect(panel(page).getByRole('alert')).toContainText('provider did not complete');if(!popup.isClosed()){expect(await popup.evaluate(()=>window.opener===null)).toBe(true);await popup.close();}}
 expect(errors).toEqual([]);
});
test('an unavailable OAuth provider cannot claim a connection',async({page})=>{
 const api=await installMcpOauth(page);api.failure.set('start-mcp-oauth',501);await openPersonal(page);await panel(page).getByRole('button',{name:'Connect my account',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText(/could not start/i);expect(api.self).toEqual([]);
});
test('OAuth keeps selected context and rejects stale frontend provider codes without exchange',async({page})=>{
 const api=await installMcpOauth(page);await beginOauth(page);const original=page.url();await providerReturn(page);await expect(panel(page)).toContainText('Connected');await expect(page).toHaveURL(original);
 await page.goto('/mcp/oauth/callback?code=fixture-code&state=wrong-state');await expect(page.getByRole('alert')).toBeVisible();expect(api.calls.filter(call=>call.operation==='exchange-mcp-oauth')).toHaveLength(0);
});
test('an expired Core OAuth response is rejected before polling',async({page})=>{
 const api=await installMcpOauth(page);api.expiresIn=-1;await openPersonal(page);await panel(page).getByRole('button',{name:'Connect my account',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('authorization response is invalid');expect(api.calls.filter(call=>call.operation==='mcp-oauth-status')).toEqual([]);expect(api.self).toEqual([]);expect(api.calls.filter(call=>call.operation==='exchange-mcp-oauth')).toHaveLength(0);
});
test('closing a provider popup releases the pending UI without claiming a credential',async({page})=>{
 const api=await installMcpOauth(page),popup=await beginOauth(page);await popup.close();await expect(panel(page).getByRole('alert')).toContainText('window was closed');await expect(panel(page).getByRole('button',{name:'Connect my account',exact:true})).toBeEnabled();expect(api.self).toEqual([]);
});
test('leaving the selected workspace aborts a pending OAuth flow without verifying a stale credential',async({page})=>{
 const api=await installMcpOauth(page),gate=deferred(),entered=deferred();api.before=async operation=>{if(operation==='mcp-oauth-status'){entered.resolve();await gate.promise;}};const popup=await beginOauth(page);await entered.promise;
 await page.goto('/configuration/agents');api.status='completed';gate.resolve();if(!popup.isClosed()){expect(await popup.evaluate(()=>window.opener===null)).toBe(true);await popup.close();}expect(api.calls.filter(call=>call.operation==='read-self-mcp-credential')).toHaveLength(1);await expect(page.getByRole('heading',{name:'Agents',exact:true,level:1})).toBeVisible();
});
test('an unauthorized status response cannot verify a personal credential',async({page})=>{
 const api=await installMcpOauth(page);await beginOauth(page);api.failure.set('mcp-oauth-status',403);await expect(panel(page).getByRole('alert')).toContainText('failed');expect(api.self).toEqual([]);expect(api.calls.filter(call=>call.operation==='exchange-mcp-oauth')).toHaveLength(0);
});
