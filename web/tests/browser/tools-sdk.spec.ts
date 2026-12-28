import { chooseDrawerAction, drawerActionTrigger, clickSettledClose } from './drawer-actions';
import { viewportWidths } from './viewport-lanes';
import {addMcpVia} from './mcp-add-actions';
import {openSettingsSection} from './settings-sections';
import {openMcpSettings} from './mcp-settings-fixture';
import {createToolVia} from './tools-creation-actions';
import {expect,test,type BrowserContext,type Page} from '@playwright/test';
import {connect} from './sdk-workspace-fixture';
import {sdkToolsApi} from '../fixtures/sdk-tools-api';
import {productId} from '../fixtures/sdk-agents-api';
import demoIntegrations from '../../public/demo/tools/integrations.json' with { type: 'json' };
const details=(page:Page)=>page.locator('#tool-details-panel');
async function setup(context:BrowserContext,page:Page,section='tools',prepare=(wire:ReturnType<typeof sdkToolsApi>)=>{}){
 const wire=sdkToolsApi();prepare(wire);await connect(context,page,'provider=standalone&scopeType=tenant'+(section==='tools'?'':'&section='+section),api=>{api.fetcher=wire.fetcher;},'/configuration/tools');
 await expect(page.getByRole('tab',{name:'MCPs',exact:true})).toBeVisible();return wire;
}
async function discoverySetup(context:BrowserContext,page:Page){
 const wire=await setup(context,page,'tools',wire=>wire.enableDiscoveryImport());await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Echo');
 await page.getByRole('tab',{name:'MCPs',exact:true}).click();await addMcpVia(page,'Custom');const panel=page.locator('#mcp-server-panel');
 await panel.getByLabel('Name (required)',{exact:true}).fill('SDK Discovery Probe');await panel.getByLabel('Endpoint URL (required)',{exact:true}).fill('https://mcp.example.com');await panel.getByRole('button',{name:'Create MCP',exact:true}).click();await expect(panel).toHaveCount(0);
 await page.getByRole('button',{name:'Manage SDK Discovery Probe',exact:true}).click();await openMcpSettings(page);return{wire,panel};
}

test('SDK MCP discovery refreshes a Tools collection that was already loaded',async({page,context})=>{
 const {wire,panel}=await discoverySetup(context,page);await panel.getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel).toContainText('Connection succeeded.');expect(wire.inspect().tools.some(tool=>tool.name==='sdk_discovered_lookup')).toBe(true);
 await clickSettledClose(panel.getByRole('button',{name:'Close MCP settings',exact:true}));await page.getByRole('tab',{name:'Tools',exact:true}).click();await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Discovered Lookup');
});
test('SDK imported Tools refresh failure stays unconfirmed and recovers without repeating discovery',async({page,context})=>{
 const {wire,panel}=await discoverySetup(context,page);wire.failures.set('GET /api/v1/tools',503);await panel.getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel).toContainText(/unconfirmed/);
 wire.failures.clear();await page.getByRole('button',{name:'Check saved state',exact:true}).click();await expect(panel).not.toContainText(/unconfirmed/);await clickSettledClose(panel.getByRole('button',{name:'Close MCP settings',exact:true}));await page.getByRole('tab',{name:'Tools',exact:true}).click();await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Discovered Lookup');expect(wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/test'))).toHaveLength(1);
});

test('SDK Tools opens the real live catalog without reading demo assets',async({page,context})=>{
 const demoReads:string[]=[];
 page.on('request',request=>{if(new URL(request.url()).pathname.startsWith('/demo/'))demoReads.push(new URL(request.url()).pathname);});
 const wire=sdkToolsApi();await connect(context,page,undefined,api=>{api.fetcher=wire.fetcher;});
 await expect(page.getByRole('link',{name:'SDK Specialist',exact:true})).toBeVisible();
 await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Tools',exact:true}).click();
 await expect(page.getByRole('tab',{name:'MCPs',exact:true})).toBeVisible();
 await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Echo');
 expect(wire.calls.some(call=>call.path==='/api/v1/tools')).toBe(true);
 expect(wire.calls.every(call=>call.authenticated&&call.scopeHeaders.length===0)).toBe(true);
 expect(demoReads).toEqual([]);
});

test('SDK Tools deep link saves real metadata and reloads its independent HTTP state',async({page,context})=>{
 const wire=await setup(context,page);await page.getByRole('button',{name:'View SDK Echo',exact:true}).click();
 await details(page).getByRole('button',{name:'Edit tool',exact:true}).click();await details(page).getByLabel('Description',{exact:true}).fill('Reviewed through native SDK form');await details(page).getByRole('button',{name:'Save tool settings',exact:true}).click();
 await expect(details(page)).toContainText('Reviewed through native SDK form');await expect.poll(()=>wire.inspect().tools[0]?.description).toBe('Reviewed through native SDK form');expect(wire.calls.filter(call=>call.method==='PATCH')).toHaveLength(1);
 await clickSettledClose(details(page).getByRole('button',{name:'Close tool details',exact:true}));await page.reload();await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('Reviewed through native SDK form');
});
test('SDK MCP creation and saved server metadata use the native form and independent readback',async({page,context})=>{
 const wire=await setup(context,page,'mcp-servers'),panel=page.locator('#mcp-server-panel');await addMcpVia(page,'Custom');
 await panel.getByLabel('Name (required)',{exact:true}).fill('SDK browser probe');await panel.getByLabel('Endpoint URL (required)',{exact:true}).fill('https://mcp.example.com');await panel.getByRole('button',{name:'Create MCP',exact:true}).click();
 await expect(panel).toHaveCount(0);expect(wire.inspect().servers).toHaveLength(1);await page.getByRole('button',{name:'Manage SDK browser probe',exact:true}).click();await openMcpSettings(page);
 await expect(panel.getByText('Not required',{exact:true})).toBeVisible();
 await panel.screenshot({path:test.info().outputPath('sdk-compatible-mcp-settings.png')});
 await panel.getByLabel('Display name (required)',{exact:true}).fill('SDK renamed probe');await panel.getByRole('button',{name:'Save',exact:true}).click();await expect(panel).toContainText('Server saved');expect(wire.inspect().servers[0]?.display_name).toBe('SDK renamed probe');
});
test('SDK integration create and blank-secret metadata update do not replay credentials',async({page,context})=>{
 const wire=await setup(context,page,'integrations'),panel=page.locator('#integration-panel'),secret='fixture-browser-tools-key';await page.getByRole('button',{name:'Add integration',exact:true}).click();
 await panel.getByLabel('Name (required)',{exact:true}).fill('SDK Browser API');await panel.getByLabel('API URL (required)',{exact:true}).fill('https://api.example.com');await panel.getByLabel('Header name (required)',{exact:true}).fill('X-API-Key');await panel.getByLabel('API key (required)',{exact:true}).fill(secret);await panel.getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();
 await expect(panel).toHaveCount(0);const saved=wire.inspect().integrations[0]!;expect(wire.hasSecret(String(saved.id),secret)).toBe(true);
 await page.getByRole('button',{name:'View SDK Browser API',exact:true}).click();await openSettingsSection(page.locator('#integration-panel'),'Connection settings');await expect(panel.getByLabel('API key',{exact:true})).toHaveValue('');await panel.getByLabel('Name (required)',{exact:true}).fill('Reviewed SDK API');await panel.getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();await expect(panel).toHaveCount(0);
 expect(wire.inspect().integrations[0]?.display_name).toBe('Reviewed SDK API');expect(wire.calls.filter(call=>call.path.endsWith(String(saved.id))&&call.method==='PUT')).toHaveLength(0);expect(JSON.stringify(wire.calls)).not.toContain(secret);
});
async function openBuiltInIntegration(page:Page,context:BrowserContext,id='perplexity',overrides:Record<string,unknown>={}){
 const record=demoIntegrations.find(row=>row.id===id)?.integrationInfo;
 if(!record)throw new Error('Built-in integration fixture is missing.');
 const wire=await setup(context,page,'integrations',wire=>wire.seedIntegration({...record,...overrides},true));
 const trigger=page.getByRole('button',{name:'View '+record.display_name,exact:true});
 await trigger.click();
 const panel=page.locator('#integration-panel');
 return{wire,trigger,panel,key:panel.getByLabel('API key (required)',{exact:true}),status:panel.getByRole('region',{name:'Saved integration status',exact:true}),path:'/api/v1/integrations/'+id};
}

test('SDK built-in credential rollback cancels safely and restores the platform key after a lost response',async({page,context})=>{
 const {wire,trigger,panel,key,status,path}=await openBuiltInIntegration(page,context);
 const secret='fixture-only-organization-key';
 await expect(status).toContainText('Platform key');
 await key.fill(secret);
 await panel.getByRole('button',{name:'Save API key',exact:true}).click();
 await expect(trigger).toBeFocused();
 expect(wire.hasSecret('perplexity',secret)).toBe(true);

 await trigger.click();
 await expect(status).toContainText('Organization key saved');
 const remove=drawerActionTrigger(panel);
 const dialog=page.getByRole('alertdialog',{name:'Remove the Perplexity organization key?',exact:true});
 await chooseDrawerAction(panel, 'Remove organization key');
 await dialog.getByRole('button',{name:'Cancel',exact:true}).click();
 await expect(remove).toBeFocused();
 expect(wire.calls.filter(call=>call.method==='DELETE'&&call.path===path)).toHaveLength(0);

 wire.lostAfter.add('DELETE '+path);
 await chooseDrawerAction(panel, 'Remove organization key');
 await dialog.getByRole('button',{name:'Remove key',exact:true}).click();
 await expect(panel.getByRole('alert')).toContainText('We couldn’t confirm the removal');
 await expect(key).toBeDisabled();
 await panel.getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(panel.getByRole('status').filter({hasText:'This integration now uses the platform key.'})).toBeVisible();
 await expect(status).toContainText('Platform key');
 await expect(remove).toHaveCount(0);
 await expect(key).toBeFocused();
 expect(wire.hasSecret('perplexity',secret)).toBe(false);
 expect(wire.calls.filter(call=>call.method==='DELETE'&&call.path===path)).toHaveLength(1);
});

test('SDK a concurrent built-in credential change adopts the saved key and unlocks the editor',async({page,context})=>{
 const {wire,trigger,panel,key,status,path}=await openBuiltInIntegration(page,context);
 const {promise: rotation, resolve: finishRotation}=Promise.withResolvers<Response>();
 let rotating=false;
 wire.setBefore(async (requestPath,method)=>{
  if(method!=='GET'||(requestPath!==path&&requestPath!=='/api/v1/integrations'))return;
  if(!wire.calls.some(call=>call.method==='PUT'&&call.path===path))return;
  if(requestPath===path&&!rotating){
   rotating=true;
   finishRotation(wire.fetcher('https://api.example.invalid'+path,{
    method:'PUT',body:JSON.stringify({credentials:{api_key:'fixture-concurrent-key-NEW2'}}),
   }));
  }
  expect((await rotation).ok).toBe(true);
 });
 await key.fill('fixture-first-key-OLD1');
 await panel.getByRole('button',{name:'Save API key',exact:true}).click();
 await expect(panel.getByRole('alert')).toContainText('The credential changed during verification');
 await expect(status).toContainText('Organization key saved');
 await expect(key).toBeEnabled();
 await expect(panel.getByRole('button',{name:'Check saved integration',exact:true})).toHaveCount(0);
 await clickSettledClose(panel.getByRole('button',{name:'Close integration settings',exact:true}));
 await trigger.click();
 await expect(key).toBeEnabled();
 expect(wire.hasSecret('perplexity','fixture-concurrent-key-NEW2')).toBe(true);
 expect(wire.calls.filter(call=>call.method==='PUT'&&call.path===path)).toHaveLength(2);
});

test('SDK a rotated built-in key shows no saved connection result until it is tested again',async({page,context})=>{
 const {wire,trigger,panel,key,status,path}=await openBuiltInIntegration(page,context,'openweather',{
  source:'tenant',field_status:[{id:'api_key',configured:true,last_four:'OLD1',source:'tenant'}],
  last_tested_at:'2026-11-20T15:00:00Z',last_test_error:null,
 });
 await expect(status).toContainText('Passed');
 await key.fill('fixture-only-replacement-key');
 await panel.getByRole('button',{name:'Save API key',exact:true}).click();
 await expect(panel).toHaveCount(0);
 await page.reload();
 await trigger.click();
 await expect(status).toContainText('No saved result');
 await panel.getByRole('button',{name:'Test connection',exact:true}).click();
 await expect(panel.getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();
 await expect(status).toContainText('Passed this session');
 expect(wire.calls.filter(call=>call.method==='POST'&&call.path===path+'/test')).toHaveLength(1);
 await page.reload();
 await trigger.click();
 await expect(status).toContainText('Passed');

 wire.setBefore(async (requestPath,method)=>{
  if(requestPath!==path+'/test'||method!=='POST')return;
  wire.setBefore(null);
  const response=await wire.fetcher('https://api.example.invalid'+path,{
   method:'PUT',body:JSON.stringify({credentials:{api_key:'fixture-only-concurrent-key'}}),
  });
  expect(response.ok).toBe(true);
  wire.failures.set('POST '+requestPath,409);
 });
 await panel.getByRole('button',{name:'Test connection',exact:true}).click();
 await expect(panel.getByRole('alert')).toContainText('The saved key changed during the test');
 await expect(status).toContainText('No saved result');
 await expect(panel.getByRole('button',{name:'Test connection',exact:true})).toBeEnabled();
});

test('SDK permission loss clears an open credential draft before stale dispatch',async({page,context})=>{
 const wire=await setup(context,page,'integrations'),panel=page.locator('#integration-panel');await page.getByRole('button',{name:'Add integration',exact:true}).click();await panel.getByLabel('Name (required)',{exact:true}).fill('Unsaved API');await panel.getByLabel('API key (required)',{exact:true}).fill('fixture-secret-that-must-clear');wire.identity.admin=false;
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(panel).toHaveCount(0);expect(wire.calls.filter(call=>call.method==='POST'&&call.path.startsWith('/api/v1/integrations'))).toHaveLength(0);await expect(page.locator('input[type="password"]')).toHaveCount(0);
});
test('SDK authoring sends once through the conversation stream and independently restores its messages',async({page,context})=>{
 const wire=await setup(context,page);await createToolVia(page,'Create via chat');await expect(page.getByRole('heading',{name:'Tool authoring',exact:true})).toBeVisible();await expect(page.getByText('Demo workspace · Tool authoring preview',{exact:true})).toHaveCount(0);await expect(page.getByText('Describe the inputs for your SDK tool.',{exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.path.endsWith('/chat'))).toHaveLength(1);
 await page.getByLabel('Message',{exact:true}).fill('Use a text input.');await page.getByRole('button',{name:'Send message',exact:true}).click();await expect(page.getByLabel('Message',{exact:true})).toBeEnabled();expect(wire.calls.filter(call=>call.path.endsWith('/chat'))).toHaveLength(2);
 await page.reload();
 await expect(page.getByRole('heading', { name: 'Tool authoring', exact: true })).toBeVisible();
 await expect(page.getByText('Use a text input.', { exact: true })).toBeVisible();
 expect(wire.calls.filter(call => call.path.endsWith('/chat'))).toHaveLength(2);
});
test('SDK personal OAuth completes a Core handoff, recovers a lost acknowledgement and refuses a legacy callback',async({page,context})=>{
 const wire=await setup(context,page,'mcp-servers',wire=>{wire.seedOauth();wire.holdOauth();}),origin=new URL(page.url()).origin,panel=page.locator('#mcp-server-panel');
 await context.route('https://provider.example.invalid/**',route=>route.fulfill({contentType:'text/html',body:'Synthetic OAuth provider'}));await page.getByRole('button',{name:'Manage SDK Personal Docs',exact:true}).click();
 const popupEvent=page.waitForEvent('popup');await panel.getByRole('button',{name:'Connect my account',exact:true}).click();const popup=await popupEvent;await popup.waitForURL('https://provider.example.invalid/**');expect(await popup.evaluate(()=>window.opener===null)).toBe(true);
 const start=wire.calls.find(call=>call.method==='POST'&&call.path.endsWith('/oauth-flows'))!;
 expect(start.body).toEqual({completion_url:origin+'/mcp/oauth/callback'});
 wire.lostAfter.add('POST /api/v1/mcp-servers/oauth-sdk-server/oauth-flows/sdk-flow-oauth-sdk-server/complete');
 await popup.goto(String(start.body.completion_url)+'#'+new URLSearchParams({mcp_server_id:'oauth-sdk-server',flow_id:'sdk-flow-oauth-sdk-server',code:'synthetic-provider-response'}).toString());
 await expect.poll(()=>wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/oauth-flows/sdk-flow-oauth-sdk-server/complete')).length).toBe(1);
 await expect(panel).toContainText('Connected');expect(wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/oauth-flows'))).toHaveLength(1);expect(wire.calls.filter(call=>call.path.endsWith('/oauth/exchange'))).toHaveLength(0);if(!popup.isClosed())await popup.close();
 await page.goto(origin+'/mcp/oauth/callback?code=synthetic-sensitive-code&state=sdk-tools-oauth-state');await expect(page.getByRole('alert')).toContainText(/expired|already used|previous|flow/i);expect(wire.calls.filter(call=>call.path.endsWith('/oauth/exchange'))).toHaveLength(0);expect(JSON.stringify(wire.calls)).not.toContain('synthetic-sensitive-code');
});
for(const tenantHost of ['standalone','tenantSwitching'] as const)test(`SDK ${tenantHost} OAuth preserves and reauthorizes the selected tenant during Core flow polling`,async({page,context})=>{
 await context.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();if(tenantHost==='standalone')config.agentflow.tenantMode='standalone';else config.agentflow.tenantSwitching=true;await route.fulfill({json:config});});
 const wire=sdkToolsApi();wire.seedOauth();wire.holdOauth();await connect(context,page,'tenant=sdk-tools-a&provider=standalone&scopeType=tenant&section=mcp-servers',api=>{api.fetcher=wire.fetcher;},'/configuration/tools');
 const panel=page.locator('#mcp-server-panel');await context.route('https://provider.example.invalid/**',route=>route.fulfill({contentType:'text/html',body:'Synthetic OAuth provider'}));await page.getByRole('button',{name:'Manage SDK Personal Docs',exact:true}).click();const popupEvent=page.waitForEvent('popup');await panel.getByRole('button',{name:'Connect my account',exact:true}).click();const popup=await popupEvent;await popup.waitForURL('https://provider.example.invalid/**');wire.completeOauth();
 await expect(panel).toContainText('Connected');expect(new URL(page.url()).searchParams.get('tenant')).toBe('sdk-tools-a');const flow=wire.calls.filter(call=>call.path.includes('/oauth-flows'));expect(flow.length).toBeGreaterThan(1);expect(flow.every(call=>call.tenant==='sdk-tools-a')).toBe(true);expect(wire.calls.filter(call=>call.path==='/api/v1/settings').length).toBeGreaterThanOrEqual(2);if(!popup.isClosed()){expect(await popup.evaluate(()=>window.opener===null)).toBe(true);await popup.close();}
});
test('SDK scope availability writes only the accepted leaf path and confirms policy independently',async({page,context})=>{
 const wire=sdkToolsApi();await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>{api.fetcher=wire.fetcher;},'/configuration/tools');
 await openSettingsSection(page,/^Availability at/);const region=page.getByRole('region',{name:'Scope availability',exact:true}),toggle=region.getByRole('switch',{name:'SDK Echo availability',exact:true});await expect(toggle).toBeEnabled();await toggle.click();await page.getByRole('alertdialog',{name:'Change availability?',exact:true}).getByRole('button',{name:'Confirm change',exact:true}).click();await expect(toggle).not.toBeChecked();
 const call=wire.calls.find(call=>call.method==='PUT'&&call.path.endsWith('/resource-bindings'))!;expect(call.body.scope_id).toBe(productId);expect(call.body.path).toEqual([{provider:'standalone',scope_type:'product',scope_id:productId}]);expect(wire.inspect().tools[0]?.enabled).toBe(true);
});
test('SDK direct tool testing runs with the selected scope instead of tenant defaults',async({page,context})=>{
 const wire=sdkToolsApi();await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>{api.fetcher=wire.fetcher;},'/configuration/tools');
 await page.getByRole('button',{name:'View SDK Echo',exact:true}).click();await details(page).getByRole('button',{name:'Configure tool test',exact:true}).click();
 const drawer=page.locator('acorn-panel[slot="companion"][label="Test SDK Echo"]');await drawer.getByLabel('Text').fill('synthetic');await drawer.getByRole('button',{name:'Run tool',exact:true}).click();await expect(drawer).toContainText('Synthetic tool completed.');
 const calls=wire.calls.filter(call=>call.path.endsWith('/sdk_echo/run'));expect(calls).toHaveLength(1);expect(calls[0]!.scopeValues['x-agentflow-scope-id']).toBe(productId);expect(JSON.parse(calls[0]!.scopeValues['x-agentflow-scope-path']!)).toEqual([{provider:'standalone',scopeType:'product',scopeId:productId}]);
});
test('SDK native credential form, keyboard leave decisions and focus work at wide and narrow sizes',{ tag: '@viewport-matrix' }, async({page,context})=>{
 const warnings:string[]=[],errors:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&/acorn-|Vue warn/.test(message.text()))warnings.push(message.text());});page.on('pageerror',error=>errors.push(error.message));
 await setup(context,page,'integrations');const panel=page.locator('#integration-panel');
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:900});const add=page.getByRole('button',{name:'Add integration',exact:true});await add.click();await expect(panel.getByRole('heading',{name:'New integration',exact:true})).toBeFocused();await panel.getByLabel('Name (required)',{exact:true}).fill('SDK native form');await panel.getByLabel('API URL (required)',{exact:true}).fill('https://api.example.com');await panel.getByLabel('Header name (required)',{exact:true}).fill('X-API-Key');await panel.getByLabel('API key (required)',{exact:true}).fill('fixture-only-native-key');
  await panel.getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.screenshot({path:test.info().outputPath(`agentflow-tools-sdk-native-${width}.png`),animations:'disabled'});
  await clickSettledClose(panel.getByRole('button',{name:'Close integration settings',exact:true}));const decision=page.getByRole('alertdialog',{name:'Unsaved changes',exact:true});await expect(decision.getByRole('button',{name:'Keep editing',exact:true})).toBeFocused();await page.keyboard.press('Escape');await expect(decision).toBeHidden();await expect(panel.getByLabel('API key (required)',{exact:true})).toHaveValue('fixture-only-native-key');await clickSettledClose(panel.getByRole('button',{name:'Close integration settings',exact:true}));await decision.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(panel).toHaveCount(0);await expect(add).toBeFocused();
 }
 expect(warnings).toEqual([]);expect(errors).toEqual([]);
});
test('SDK persisted draft validates, registers once without assignment, and confirms its Created marker',async({page,context})=>{
 const wire=await setup(context,page,'tools',wire=>wire.seedDraft());await createToolVia(page,'Create via chat');await page.getByRole('button',{name:'Open draft new_sdk_tool',exact:true}).click();await page.getByRole('textbox',{name:'JavaScript (required)',exact:true}).fill('export async function new_sdk_tool() { return "okay"; }');await expect(page.getByText('Draft saved.',{exact:true})).toBeVisible();await page.getByRole('button',{name:'Validate',exact:true}).click();await expect(page.getByText('Structure validated. Execution has not been tested.',{exact:true})).toBeVisible();await page.getByRole('button',{name:'Save tool',exact:true}).click();await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Draft Tool');await page.getByRole('searchbox',{name:'Search tools',exact:true}).fill('new_sdk_tool');await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('SDK Draft Tool');
 const calls=wire.calls.filter(call=>call.method==='POST'&&call.path==='/api/v1/tools');expect(calls).toHaveLength(1);expect(calls[0]!.body).not.toHaveProperty('assign_to_agent');expect(calls[0]!.body).not.toHaveProperty('secure_execution');expect(calls[0]!.body.supports_async).toBe(false);expect(calls[0]!.body.function_code).toContain('export async function');expect(calls[0]!.body).not.toHaveProperty('auth');expect(wire.inspect().artifacts[0]?.state).toMatchObject({created:true,tool_id:'registered-sdk-tool'});expect(wire.inspect().tools.find(item=>item.id==='registered-sdk-tool')?.agents).toEqual([]);
});
test('SDK assigned MCP tool testing stays available to members without an admin module archive read',async({page,context})=>{
 await setup(context,page,'tools',wire=>{wire.identity.admin=false;wire.asMcpTool();});await page.getByRole('button',{name:'View SDK Echo',exact:true}).click();await expect(details(page)).toBeVisible();await expect(details(page).getByText('Loading module source…',{exact:true})).toHaveCount(0);await expect(details(page).getByRole('button',{name:'Configure tool test',exact:true})).toBeEnabled();
});
test('SDK members retain assigned-tool execution while unsupported MCP administration stays gated',async({page,context})=>{
 const wire=await setup(context,page,'tools',wire=>{wire.identity.admin=false;wire.seedOauth();wire.asMcpTool();});await page.getByRole('button',{name:'View SDK Echo',exact:true}).click();await expect(details(page).getByRole('button',{name:'Configure tool test',exact:true})).toBeEnabled();expect(wire.calls.filter(call=>call.path==='/api/v1/mcp-servers')).toHaveLength(0);await expect(page.getByRole('button',{name:'Add MCP',exact:true})).toHaveCount(0);
});
test('SDK hosted MCP catalog reads the published items envelope and displays its provider',async({page,context})=>{
 await setup(context,page,'mcp-servers');await addMcpVia(page,'From catalog');await expect(page.getByRole('heading',{name:'SDK Hosted Docs',exact:true})).toBeVisible();await expect(page.getByRole('article',{name:'SDK Hosted Docs',exact:true}).getByRole('button',{name:'Install',exact:true})).toBeEnabled();
 await expect(page.getByRole('article',{name:'SDK Hosted Docs',exact:true}).getByText('Not required',{exact:true})).toBeVisible();
 await page.locator('#mcp-catalog-panel').screenshot({path:test.info().outputPath('sdk-compatible-mcp-catalog.png')});
});
test('SDK Core OAuth keeps a stable principal identity after a verified permission role cycle',async({page,context})=>{
 const wire=await setup(context,page,'mcp-servers',wire=>{wire.seedOauth();wire.holdOauth();}),panel=page.locator('#mcp-server-panel');
 wire.identity.admin=false;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await expect(page.getByRole('button',{name:'Manage SDK Personal Docs',exact:true})).toHaveCount(0);
 wire.identity.admin=true;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await page.getByRole('button',{name:'Manage SDK Personal Docs',exact:true}).click();
 await context.route('https://provider.example.invalid/**',route=>route.fulfill({contentType:'text/html',body:'Synthetic OAuth provider'}));const popupEvent=page.waitForEvent('popup');await panel.getByRole('button',{name:'Connect my account',exact:true}).click();const popup=await popupEvent;await popup.waitForURL('https://provider.example.invalid/**');wire.completeOauth();
 await expect(panel).toContainText('Connected');expect(wire.calls.filter(call=>call.path.endsWith('/oauth/exchange'))).toHaveLength(0);expect(wire.calls.filter(call=>call.method==='POST'&&call.path.endsWith('/oauth-flows'))).toHaveLength(1);if(!popup.isClosed()){expect(await popup.evaluate(()=>window.opener===null)).toBe(true);await popup.close();}
});

test('SDK Tools automatically retries a temporary catalog error', async ({ page, context }) => {
  const endpoint = '/api/v1/tools';
  const requestKey = 'GET ' + endpoint;
  const wire = sdkToolsApi(), statuses: number[] = [];
  let releaseFirst!: () => void, finishFirst!: () => void, requests = 0;
  const mounted = new Promise<void>(resolve => { releaseFirst = resolve; });
  const firstFinished = new Promise<void>(resolve => { finishFirst = resolve; });
  wire.failures.set(requestKey, 503);
  await connect(context, page, 'provider=standalone&scopeType=tenant', api => {
    api.fetcher = async (input, init) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input : input.url);
      if (!url.pathname.endsWith(endpoint) || (init?.method ?? 'GET') !== 'GET') return wire.fetcher(input, init);
      if (++requests === 1) {
        await mounted;
        const response = await wire.fetcher(input, init);
        statuses.push(response.status);
        wire.failures.delete(requestKey); finishFirst();
        return response;
      }
      await firstFinished;
      const response = await wire.fetcher(input, init); statuses.push(response.status);
      return response;
    };
  }, '/configuration/tools');
  try { await expect(page.getByRole('tab', { name: 'MCPs', exact: true, includeHidden: true })).toBeAttached(); }
  finally { releaseFirst(); }

  await expect(page.getByRole('table', { name: 'Tools', exact: true })).toContainText('SDK Echo');
  await expect(page.getByRole('button', { name: 'Reload tool list', exact: true })).toHaveCount(0);
  expect(wire.calls.filter(call => call.path === endpoint)).toHaveLength(2);
  expect(statuses).toEqual([503, 200]);
});

test('SDK Tools initial catalog failure uses one retry owner and can recover manually', async ({ page, context }) => {
  const endpoint = '/api/v1/tools';
  const wire = await setup(context, page, 'tools', wire => { wire.failures.set('GET ' + endpoint, 503); });
  const retry = page.getByRole('button', { name: 'Reload tool list', exact: true });
  await expect(retry).toBeVisible();
  expect(wire.calls.filter(call => call.path === endpoint)).toHaveLength(2);
  wire.failures.clear();
  await retry.click();
  await expect(page.getByRole('table', { name: 'Tools', exact: true })).toContainText('SDK Echo');
  expect(wire.calls.filter(call => call.path === endpoint)).toHaveLength(3);
});

test('SDK 3 tool testing blocks execution when its detail schema cannot be verified',async({page,context})=>{
 const wire=sdkToolsApi();await connect(context,page,`provider=standalone&scopeType=product&scopeId=${productId}`,api=>{api.fetcher=wire.fetcher;},'/configuration/tools');
 await page.getByRole('button',{name:'View SDK Echo',exact:true}).click();wire.malformed.add('GET /api/v1/tools/tool-sdk-one');
 await details(page).getByRole('button',{name:'Configure tool test',exact:true}).click();const drawer=page.locator('acorn-panel[slot="companion"][label="Test SDK Echo"]');
 await expect(drawer.getByRole('alert')).toContainText('Couldn’t load tool inputs');await expect(drawer.getByRole('button',{name:'Run test again',exact:true})).toHaveCount(0);await expect(drawer.getByRole('button',{name:'Run tool',exact:true})).toHaveCount(0);
 expect(wire.calls.filter(call=>call.path.endsWith('/run'))).toHaveLength(0);
});
