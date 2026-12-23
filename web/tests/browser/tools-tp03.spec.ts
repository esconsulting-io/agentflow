import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import {installSettings,openTool,panel,deferred,edit} from './tools-settings-fixture';
import type {Page} from '@playwright/test';
import { clickSettledClose } from './drawer-actions';

async function installExecution(page:Page){
 const base=await installSettings(page);
 const schema={type:'object',properties:{account_name:{type:'string'},limit:{type:'integer',default:10},include_archived:{type:'boolean'},filters:{type:'object'},labels:{type:'array',items:{type:'string'}}},required:['account_name']};
 Object.assign(base.api.host,{agents:[{id:'agent-main',name:'MainAgent'},{id:'agent-B',name:'Specialist'}]});
 base.api.catalogs.tools=base.api.catalogs.tools.map(row=>row.id==='t-06'?{...row,toolInfo:{source:'custom',agentId:'agent-main',name:'fetch_customer',revision:8,inputSchema:schema}}:row.id==='t-07'?{...row,toolInfo:{source:'custom',agentId:null,agentName:'Specialist',name:'update_customer',revision:2,inputSchema:{type:'object',properties:{}}}}:row.id==='t-01'?{...row,toolInfo:{source:'system',agentId:null,agentName:'Unknown',name:'search_knowledge',revision:3,inputSchema:{type:'object',properties:{}}}}:row);
 const service={...base,runCalls:[] as {operation:string;agentId:string;toolName:string;arguments:Record<string,unknown>}[],result:{found:true} as unknown,failure:null as string|null,beforeRun:async()=>{}};
 Object.defineProperty(service,'beforeOperation',{get:()=>base.beforeOperation,set:(operation)=>{base.beforeOperation=operation;}});
 await page.route('**/demo/tools/manage.json*',async route=>{
  const body=route.request().method()==='POST'?route.request().postDataJSON():null;
  if(body?.operation!=='run'){await route.fallback();return;}
  service.runCalls.push(structuredClone(body));const result=structuredClone(service.result),failure=service.failure;await service.beforeRun();
  await route.fulfill(failure?{status:503,json:{message:failure}}:result===undefined?{status:204,body:''}:{json:result});
 });
 return service;
}
const drawer=(page:Page,name='Fetch customer')=>page.locator(`acorn-panel[slot="companion"][label="Test ${name}"]`);
async function openTest(page:Page,name='Fetch customer'){
 await page.getByRole('button',{name:`View ${name}`,exact:true}).click();
 const button=panel(page).getByRole('button',{name:'Configure tool test',exact:true});await expect(button).toBeVisible();await button.click();await expect(drawer(page,name)).toBeVisible();
}

test('local/tool.assigned.test',async({page})=>{
 const service=await installExecution(page);await page.goto('/configuration/tools');await openTest(page);
 const testPanel=drawer(page),run=testPanel.getByRole('button',{name:'Run tool',exact:true});
 await test.step('TP03/tool.assigned.test/01',async()=>{await expect(testPanel.getByLabel('Account name')).toHaveValue('');await expect(testPanel.getByLabel('Limit')).toHaveValue('10');});
 await test.step('TP03/tool.assigned.test/02',async()=>{await expect(run).toBeDisabled();expect(service.runCalls).toHaveLength(0);});
 const pending=deferred();service.beforeRun=async()=>pending.promise;
 await testPanel.getByLabel('Account name').fill('ACME');await testPanel.getByLabel('Limit').fill('0');await testPanel.getByLabel('Filters').fill('{"region":"east"}');await testPanel.getByLabel('Labels').fill('priority');
 await test.step('TP03/tool.assigned.test/03',async()=>{await run.click();await expect(run).toBeDisabled();expect(service.runCalls).toEqual([{operation:'run',agentId:'agent-main',toolName:'fetch_customer',arguments:{account_name:'ACME',limit:0,include_archived:false,filters:{region:'east'},labels:['priority']}}]);});
 pending.resolve();await test.step('TP03/tool.assigned.test/04',async()=>{await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();await expect(testPanel).toContainText('"found": true');});
 await testPanel.getByRole('button',{name:'Close tool test',exact:true}).click();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close tool details',exact:true}));
 await openTest(page,'Update customer');await expect(drawer(page,'Update customer')).toContainText('This tool has no input parameters.');await drawer(page,'Update customer').getByRole('button',{name:'Run tool',exact:true}).click();await expect(drawer(page,'Update customer').getByRole('heading',{name:'Result',exact:true})).toBeVisible();expect(service.runCalls.at(-1)).toMatchObject({agentId:'agent-B',toolName:'update_customer',arguments:{}});
 await drawer(page,'Update customer').getByRole('button',{name:'Close tool test',exact:true}).click();await clickSettledClose(panel(page).getByRole('button',{name:'Close tool details',exact:true}));await openTest(page,'Search knowledge');await drawer(page,'Search knowledge').getByRole('button',{name:'Run tool',exact:true}).click();await expect(drawer(page,'Search knowledge').getByRole('heading',{name:'Result',exact:true})).toBeVisible();expect(service.runCalls.at(-1)).toMatchObject({agentId:'agent-main',toolName:'search_knowledge',arguments:{}});
});

test('tool details retrieve omitted parameters before opening a test',async({page})=>{
 const service=await installExecution(page);
 const schema={type:'object',properties:{expression:{type:'string',description:'Arithmetic expression to evaluate.'}},required:['expression']};
 Object.assign(service.records.get('t-01')!,{inputSchema:schema});
 service.failures.set('retrieve',{status:503,message:'Temporary tool read failure'});
 let failFirstRead=true;
 service.beforeOperation=async call=>{if(call.operation==='retrieve'&&failFirstRead){failFirstRead=false;service.failures.delete('retrieve');}};
 const catalogTool=service.api.catalogs.tools.find(row=>row.id==='t-01')!;
 delete catalogTool.toolInfo!.inputSchema;
 await page.setViewportSize({width:1440,height:900});
 await page.goto('/configuration/tools');
 await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();
 const details=panel(page);
 await expect(details.getByRole('table',{name:'Parameters',exact:true})).toContainText('expression');
 await expect(details).not.toContainText('Parameter information is unavailable for this tool.');
 await page.screenshot({path:test.info().outputPath('tool-parameters-in-details-desktop.png'),animations:'disabled'});
 await page.setViewportSize({width:390,height:844});
 await expect(details.getByRole('table',{name:'Parameters',exact:true})).toContainText('expression');
 await page.screenshot({path:test.info().outputPath('tool-parameters-in-details-phone.png'),animations:'disabled'});
 const formats = details.getByRole('tablist', { name: 'Parameters representation' });
 const tableTab = formats.getByRole('tab', { name: 'Table' });
 await details.getByRole('heading', { name: 'Search knowledge', exact: true }).focus();
 for (let i = 0; i < 6 && !await tableTab.evaluate(el => el.matches(':focus')); i++) {
   await page.keyboard.press('Tab');
 }
 await expect(tableTab).toBeFocused();
 await page.keyboard.press('ArrowRight');
 await expect(formats.getByRole('tab', { name: 'JSON', selected: true })).toBeFocused();
 await expect(details.getByRole('table', { name: 'Parameters', exact: true })).toBeHidden();
 await expect(details.locator('acorn-code-viewer').getByText(/expression/).first()).toBeVisible();
 await formats.getByRole('tab', { name: 'JSON' }).press('Home');
 await expect(details.getByRole('table', { name: 'Parameters', exact: true })).toContainText('expression');
 await page.setViewportSize({width:1440,height:900});
 expect(service.calls.filter(call=>call.operation==='retrieve')).toHaveLength(2);
 const launch=details.getByRole('button',{name:'Configure tool test',exact:true});
 await launch.click();
 const companion=drawer(page,'Search knowledge');
 await expect(companion.getByLabel('Expression')).toBeVisible();
 expect(service.calls.filter(call=>call.operation==='retrieve')).toHaveLength(3);
});

test('local/tool.test.error-retry',async({page})=>{
 const service=await installExecution(page);service.failure='Execution failed.';await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await testPanel.getByLabel('Account name').fill('Retry account');await testPanel.getByLabel('Limit').fill('3');await testPanel.getByLabel('Filters').fill('{"region":"east"}');
 const run = testPanel.getByRole('button', { name: 'Run tool', exact: true });
 const recovery = testPanel.locator('acorn-inline-alert').getByRole('button', { name: 'Run test again', exact: true });
 await test.step('TP03/tool.test.error-retry/01',async()=>{
  await run.click();
  await expect(testPanel.getByRole('alert')).toContainText('Execution failed');
   await expect(run).toHaveCount(0);
   await expect(recovery).toBeFocused();
  await expect(testPanel.getByLabel('Account name')).toHaveValue('Retry account');
   expect(service.runCalls[0]!.arguments).toEqual({account_name:'Retry account',limit:3,include_archived:false,filters:{region:'east'}});
 });
 await test.step('TP03/tool.test.error-retry/02',async()=>{
  service.failure=null;
  await recovery.press('Enter');
  await expect(testPanel.getByRole('alert')).toHaveCount(0);
  await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();
  await expect(run).toBeFocused();
 });
});

test('local/tool.test.close',async({page})=>{
 await installExecution(page);await page.goto('/configuration/tools');await openTest(page);await drawer(page).getByLabel('Account name').fill('Uncommitted arguments');
 await test.step('TP03/tool.test.close/01',async()=>{await drawer(page).getByRole('button',{name:'Close tool test',exact:true}).click();await expect(drawer(page)).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Configure tool test',exact:true})).toBeFocused();await expect(page.getByRole('table',{name:'Tools',exact:true})).toBeHidden();});
 await panel(page).getByRole('button',{name:'Configure tool test',exact:true}).click();await expect(drawer(page).getByLabel('Account name')).toHaveValue('');
});

test('local/tool.test.stale.ignore',async({page})=>{
 const service=await installExecution(page),pending=deferred();service.beforeRun=async()=>pending.promise;service.result={old_tool_result:true};await page.goto('/configuration/tools');await openTest(page);await drawer(page).getByLabel('Account name').fill('A');await drawer(page).getByRole('button',{name:'Run tool',exact:true}).click();
 await test.step('TP03/tool.test.stale.ignore/01',async()=>{const close=drawer(page).getByRole('button',{name:'Close tool test',exact:true});await close.click();await expect(drawer(page)).toBeVisible();service.api.host.identity={tenantKey:'demo-tools',principalId:'other-demo-admin'};await page.evaluate(()=>window.dispatchEvent(new FocusEvent('focus')));await expect(drawer(page)).toHaveCount(0);await page.getByRole('button',{name:'View Update customer',exact:true}).click();pending.resolve();await expect(panel(page).getByRole('heading',{name:'Update customer',exact:true})).toBeVisible();await expect(page.getByText('old_tool_result',{exact:false})).toHaveCount(0);await expect(drawer(page)).toHaveCount(0);});
});

test('local/tool.test.result.empty',async({page})=>{
 const service=await installExecution(page);await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await testPanel.getByLabel('Account name').fill('No result');
 await test.step('TP03/tool.test.result.empty/01',async()=>{for(const result of [null,undefined]){service.result=result;await testPanel.getByRole('button',{name:'Run tool',exact:true}).click();await expect(testPanel.getByText('Completed. No result returned.',{exact:true})).toBeVisible();await expect(testPanel.getByRole('button',{name:'Run tool',exact:true})).toBeEnabled();}});
});

test('native execution drawer fits wide and narrow screens and restores keyboard focus',{ tag: '@viewport-matrix' }, async({page})=>{
 const service=await installExecution(page),warnings:string[]=[],errors:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&(/acorn-|Vue warn/.test(message.text())))warnings.push(message.text());});page.on('pageerror',error=>errors.push(error.message));
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:844});await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await expect(testPanel.getByRole('button',{name:'Close tool test',exact:true})).toHaveCount(1);
  await testPanel.getByLabel('Account name').fill('Keyboard account');const run=testPanel.getByRole('button',{name:'Run tool',exact:true});await expect(run).toBeInViewport();await run.focus();await run.press('Enter');await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();
  await testPanel.getByRole('heading',{name:'Result',exact:true}).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);expect(await testPanel.locator('acorn-form > form').count()).toBe(1);expect(await testPanel.locator('form form').count()).toBe(0);
  await expect(testPanel).toBeInViewport({ratio:0.85});await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp03-${width}.png`),animations:'disabled'});await page.keyboard.press('Escape');await expect(testPanel).toHaveCount(0);await expect(panel(page).getByRole('button',{name:'Configure tool test',exact:true})).toBeFocused();
 }
 expect(service.runCalls).toHaveLength(viewportWidths([1440,390]).length);expect(warnings).toEqual([]);expect(errors).toEqual([]);
});

test('the tool drawer keeps its width for both editing and testing', async ({ page }) => {
  await installExecution(page);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/configuration/tools');
  const opener = page.getByRole('button', { name: 'View Fetch customer', exact: true });
  await opener.click();

  const surface = panel(page);
  const title = surface.getByRole('heading', { name: 'Fetch customer', exact: true });
  const rail = surface.getByRole('complementary', { name: 'Tool details' });
  const main = surface.locator('[data-drawer-region="split"] .drawer-region-main');
  await expect(rail).toBeVisible();
  const mainBounds = (await main.boundingBox())!;
  const railBounds = (await rail.boundingBox())!;
  expect(railBounds.x).toBeGreaterThan(mainBounds.x + mainBounds.width);
  expect(railBounds.width).toBeCloseTo(320);
  await expect(rail.locator('acorn-information-list')).toHaveAttribute('layout', 'stacked');
  expect(await main.evaluate(element => getComputedStyle(element).padding))
    .toBe(await rail.locator('acorn-box').evaluate(element => getComputedStyle(element).padding));
  await page.locator('html').evaluate((element: HTMLElement) => { element.dir = 'rtl'; });
  const rtlMain = (await main.boundingBox())!;
  expect((await rail.boundingBox())!.x).toBeGreaterThan(rtlMain.x + rtlMain.width);
  await page.locator('html').evaluate((element: HTMLElement) => { element.dir = 'ltr'; });
  const width = (await surface.boundingBox())!.width;

  const launch = surface.getByRole('button', { name: 'Configure tool test', exact: true });
  await launch.click();
  const testPanel = drawer(page);
  await expect(testPanel).toBeVisible();
  expect((await surface.boundingBox())!.width).toBeCloseTo(width);
  expect(Math.abs((await testPanel.boundingBox())!.y - (await title.boundingBox())!.y)).toBeLessThan(48);
  await expect.poll(async () => (await rail.boundingBox())!.y).toBeGreaterThan(mainBounds.y + 24);
  await testPanel.getByRole('button', { name: 'Close tool test', exact: true }).click();
  await expect(launch).toBeFocused();

  await surface.getByRole('button', { name: 'Edit tool', exact: true }).click();
  await expect(surface.getByLabel('Description', { exact: true })).toBeVisible();
  await expect(rail).toHaveCount(0);
  expect((await surface.boundingBox())!.width).toBeCloseTo(width);
});

test('zero, false and string results remain visible completed values',async({page})=>{
 const service=await installExecution(page);await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await testPanel.getByLabel('Account name').fill('Primitive results');
 for(const result of [0,false,'A result']){service.result=result;await testPanel.getByRole('button',{name:'Run tool',exact:true}).click();await expect(testPanel.locator('pre')).toHaveText(JSON.stringify(result));await expect(testPanel.getByText('Completed. No result returned.',{exact:true})).toHaveCount(0);}
});

test('nullable schemas use their concrete type and enum values stay raw strings',async({page})=>{
 const service=await installExecution(page);service.api.catalogs.tools=service.api.catalogs.tools.map(row=>row.id==='t-06'?{...row,toolInfo:{...row.toolInfo!,inputSchema:{properties:{maybe_count:{anyOf:[{type:'null'},{type:'integer',default:12}]},optional_amount:{type:['number','null']},optional_flag:{type:['null','boolean']},choice:{type:'string',enum:['true','false']},rows:{anyOf:[{type:'null'},{type:'array',items:{type:'object'}}]}},required:['maybe_count']}}}:row);
 await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await expect(testPanel.getByLabel('Maybe count')).toHaveValue('12');await expect(testPanel.getByRole('button',{name:'Run tool',exact:true})).toBeEnabled();await testPanel.getByLabel('Maybe count').fill('3');await testPanel.getByLabel('Optional amount').fill('4.5');await testPanel.getByRole('combobox',{name:'Choice',exact:true}).click();await page.getByRole('option',{name:'false',exact:true}).click();await testPanel.getByLabel('Rows').fill('[{"id":1}]');await testPanel.getByRole('button',{name:'Run tool',exact:true}).click();await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();expect(service.runCalls[0]?.arguments).toEqual({maybe_count:3,optional_amount:4.5,optional_flag:false,choice:'false',rows:[{id:1}]});
});

test('missing target and revoked execution capability do not dispatch a run',async({page})=>{
 const service=await installExecution(page);Object.assign(service.api.host,{mainAgentId:null,agents:[]});await page.goto('/configuration/tools');await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();const action=panel(page).getByRole('button',{name:'Configure tool test',exact:true});await expect(action).toBeDisabled();await expect(action).toHaveAccessibleDescription('No agent is available to run this tool.');expect(service.runCalls).toHaveLength(0);
 service.api.host.permissions.execute=false;await page.reload();await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();await expect(action).toHaveCount(0);await expect(panel(page).getByRole('heading',{name:'Search knowledge',exact:true})).toBeVisible();expect(service.runCalls).toHaveLength(0);
});

test('the default demo runs through the same public execution controls',async({page})=>{
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});
 await page.goto('/configuration/tools');await openTest(page);const testPanel=drawer(page);await testPanel.getByLabel('Customer id').fill('preview-customer');await testPanel.getByRole('button',{name:'Run tool',exact:true}).click();await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();await expect(testPanel).toContainText('"preview": true');await expect(testPanel).toContainText('"customer_id": "preview-customer"');
});

test('saved metadata retains the selected tool execution schema',async({page})=>{
 const service=await installExecution(page);await openTool(page);await edit(page);await panel(page).getByLabel('Description',{exact:true}).fill('Saved while retaining schema');await panel(page).getByRole('button',{name:'Save tool settings',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();expect(service.inspect().description).toBe('Saved while retaining schema');await panel(page).getByRole('button',{name:'Configure tool test',exact:true}).click();const testPanel=drawer(page);await testPanel.getByLabel('Account name').fill('After save');await testPanel.getByLabel('Limit').fill('4');await testPanel.getByRole('button',{name:'Run tool',exact:true}).click();await expect(testPanel.getByRole('heading',{name:'Result',exact:true})).toBeVisible();expect(service.runCalls[0]?.arguments).toEqual({account_name:'After save',limit:4,include_archived:false});
});
