import { viewportWidths } from './viewport-lanes';
import {toolCreateButton} from './tools-creation-actions';
import {expect,test} from '@playwright/test';
import {readFile} from 'node:fs/promises';
import {chooseModule,deferred,installModules,openUpload,panel,source} from './tools-module-fixture';
import type {Page} from '@playwright/test';
import { clickSettledClose } from './drawer-actions';
test.use({acceptDownloads:true});
const validate=(page:Page)=>panel(page).getByRole('button',{name:'Validate',exact:true});
const upload=(page:Page)=>panel(page).getByRole('button',{name:'Upload',exact:true});
async function enter(page:Page){const add=await openUpload(page);await expect(add).toBeEnabled();await add.click();await page.getByRole('menuitem',{name:'Upload tool',exact:true}).click();await expect(panel(page)).toBeVisible();return add;}
async function loaded(page:Page){await enter(page);await chooseModule(page);await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);}
async function validated(page:Page){await loaded(page);await validate(page).click();await expect(panel(page).getByText('Ready to upload 2 tools',{exact:true})).toBeVisible();}

test('local/tool.catalog.create.choose',async({page})=>{
 const service=await installModules(page);const add=await openUpload(page);await expect(add).toBeEnabled();await page.getByRole('searchbox',{name:'Search tools',exact:true}).fill('customer');
 await test.step('TP04/tool.catalog.create.choose/02',async()=>{await add.click();await expect(page.getByRole('menuitem',{name:'Upload tool',exact:true})).toBeVisible();await expect(page.getByRole('menuitem',{name:'Create via chat',exact:true})).toBeVisible();});
 await test.step('TP04/tool.catalog.create.choose/01',async()=>{await page.getByRole('menuitem',{name:'Upload tool',exact:true}).click();await expect(panel(page)).toHaveCount(1);await expect(page.getByRole('table',{name:'Tools',exact:true,includeHidden:true})).toBeVisible();await expect(page.getByRole('searchbox',{name:'Search tools',exact:true,includeHidden:true})).toHaveValue('customer');});
 await clickSettledClose(panel(page).getByRole('button',{name:'Close tool module',exact:true}));service.api.host.permissions.manage=false;await page.reload();
 await test.step('TP04/tool.catalog.create.choose/03',async()=>{await expect(toolCreateButton(page)).toBeDisabled();await toolCreateButton(page).hover();await expect(toolCreateButton(page)).toHaveAccessibleDescription(/admin/i);expect(service.moduleCalls).toHaveLength(0);});
});

test('local/tool.custom-module.open',async({page})=>{
 await installModules(page);await enter(page);
 await test.step('TP04/tool.custom-module.open/01',async()=>{await expect(panel(page).getByRole('heading',{name:'Upload tool',exact:true})).toBeFocused();await expect(panel(page).locator('acorn-disclosure[label="Requirements and examples"]')).toHaveJSProperty('open',false);await expect(panel(page).getByLabel('Tool module file',{exact:true})).toHaveValue('');await expect(validate(page)).toBeDisabled();await expect(upload(page)).toBeDisabled();});
});

test('local/tool.custom-module.guidance',async({page})=>{
 await installModules(page);await enter(page);const disclosure=panel(page).locator('acorn-disclosure[label="Requirements and examples"] summary');
 await test.step('TP04/tool.custom-module.guidance/01',async()=>{await disclosure.click();await expect(panel(page)).toContainText('500 KB');await expect(panel(page)).toContainText('@allowNet');await disclosure.click();await expect(panel(page).getByRole('link',{name:'Tool docs',exact:true})).toBeHidden();await disclosure.click();});
 await test.step('TP04/tool.custom-module.guidance/02',async()=>{for(const filename of ['member_lookup.ts','studio_operations.ts','booking_status.ts']){const link=panel(page).getByRole('link',{name:`Download ${filename}`,exact:true});const wait=page.waitForEvent('download');await link.click();const download=await wait;expect(download.suggestedFilename()).toBe(filename);const body=await readFile((await download.path())!,'utf8');expect(body).toContain('export');expect(body).toContain('@group');}const docs=panel(page).getByRole('link',{name:'Tool docs',exact:true});await expect(docs).toHaveAttribute('href','https://docs.useagentflow.co/concepts/tools');await expect(docs).toHaveAttribute('target','_blank');await page.context().route('https://docs.useagentflow.co/concepts/tools',route=>route.fulfill({contentType:'text/plain',body:'Explicit external documentation boundary.'}));const popupWait=page.waitForEvent('popup');await docs.click();const popup=await popupWait;await popup.waitForURL('https://docs.useagentflow.co/concepts/tools');await expect(panel(page)).toBeVisible();await popup.close();});
});

test('local/tool.custom-module.file.read',async({page})=>{
 await installModules(page);await page.addInitScript(()=>{const read=File.prototype.text;File.prototype.text=function(){if(this.name==='broken.ts')return Promise.reject(new Error('Explicit file read failure.'));if(this.name==='customer_tools.ts')return new Promise(resolve=>(globalThis as any).__releaseToolFile=()=>read.call(this).then(resolve));return read.call(this);};});await enter(page);
 await test.step('TP04/tool.custom-module.file.read/01',async()=>{await chooseModule(page);await expect(panel(page).getByText('Reading module…',{exact:true})).toBeVisible();await expect(validate(page)).toBeDisabled();await page.evaluate(()=>(globalThis as any).__releaseToolFile());await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);await expect(panel(page).getByText('customer_tools',{exact:true})).toBeVisible();await expect(panel(page).getByText('Not validated',{exact:true})).toBeVisible();});
 await test.step('TP04/tool.custom-module.file.read/02',async()=>{for(const [name,body]of[['bad.exe','not a module'],['empty.ts',''],['broken.ts','export function broken(){}']]){await chooseModule(page,body,name);await expect(panel(page).getByRole('alert')).toBeVisible();await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);await expect(upload(page)).toBeDisabled();}});
});

test('local/tool.custom-module.source.change',async({page})=>{
 const service=await installModules(page);await validated(page);
 await test.step('TP04/tool.custom-module.source.change/01',async()=>{await panel(page).getByLabel('Module source',{exact:true}).fill(source+'\n// revised');await expect(upload(page)).toBeDisabled();await expect(panel(page).locator('acorn-disclosure[label="Lookup Customer"] summary')).toHaveCount(0);await expect(panel(page).getByText('Not validated',{exact:true})).toBeVisible();});
 await test.step('TP04/tool.custom-module.source.change/02',async()=>{await panel(page).getByRole('button',{name:'Upload a different file',exact:true}).click();await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveCount(0);await expect(validate(page)).toBeDisabled();await expect(panel(page).getByRole('button',{name:'Choose a module file',exact:true})).toBeVisible();expect(service.moduleCalls.filter(call=>call.operation==='import-toolkit')).toHaveLength(0);});
});

test('local/tool.custom-module.validation.success',async({page})=>{
 const service=await installModules(page),pending=deferred();service.beforeModule=async call=>{if(call.operation==='validate-toolkit')await pending.promise;};await loaded(page);
 await test.step('TP04/tool.custom-module.validation.success/01',async()=>{await validate(page).click();await expect(validate(page)).toBeDisabled();await expect(upload(page)).toBeDisabled();await expect(panel(page).getByLabel('Module source',{exact:true})).toBeDisabled();await expect(panel(page).getByLabel('Tool module file',{exact:true})).toBeDisabled();expect(service.moduleCalls[0]).toEqual({operation:'validate-toolkit',filename:'customer_tools.ts',module_name:'customer_tools',source});});
 pending.resolve();await test.step('TP04/tool.custom-module.validation.success/02',async()=>{await expect(panel(page).getByText('Ready to upload 2 tools',{exact:true})).toBeVisible();await panel(page).locator('acorn-disclosure[label="Lookup Customer"] summary').click();await expect(panel(page)).toContainText('Customer identifier.');await expect(panel(page)).toContainText('crm');await expect(upload(page)).toBeEnabled();});
});

test('local/tool.custom-module.validation.failure',async({page})=>{
 const service=await installModules(page);service.failures.set('validate-toolkit',{status:422,message:'Module syntax rejected.'});await loaded(page);
 await test.step('TP04/tool.custom-module.validation.failure/01',async()=>{await validate(page).click();await expect(panel(page).getByRole('alert')).toContainText('Module syntax rejected');await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);await expect(upload(page)).toBeDisabled();});
 await test.step('TP04/tool.custom-module.validation.failure/02',async()=>{service.failures.clear();await panel(page).getByLabel('Module source',{exact:true}).fill(source+'\n// corrected');await validate(page).click();await expect(panel(page).getByRole('alert')).toHaveCount(0);await expect(upload(page)).toBeEnabled();});
});

test('local/tool.custom-module.preview.edit',async({page})=>{
 const service=await installModules(page);await validated(page);const first=panel(page).locator('acorn-disclosure[label="Lookup Customer"] summary'),second=panel(page).locator('acorn-disclosure[label="Create Ticket"] summary');
 await test.step('TP04/tool.custom-module.preview.edit/01',async()=>{await first.click();await expect(panel(page).locator('acorn-disclosure[label="Lookup Customer"]')).toHaveJSProperty('open',true);await expect(panel(page).getByLabel('Exported function',{exact:true})).toHaveValue('lookup');await expect(panel(page).getByLabel('Exported function',{exact:true})).not.toBeEditable();await second.click();await expect(panel(page).locator('acorn-disclosure[label="Lookup Customer"]')).toHaveJSProperty('open',false);await expect(panel(page).locator('acorn-disclosure[label="Create Ticket"]')).toHaveJSProperty('open',true);await second.click();await expect(panel(page).locator('acorn-disclosure[label="Create Ticket"]')).toHaveJSProperty('open',false);await first.click();});
 await test.step('TP04/tool.custom-module.preview.edit/02',async()=>{await panel(page).getByLabel('Tool name',{exact:true}).fill('bad name!');await expect(panel(page).getByRole('alert')).toContainText('Tool name');await expect(upload(page)).toBeDisabled();});
 await test.step('TP04/tool.custom-module.preview.edit/03',async()=>{await panel(page).getByLabel('Tool name',{exact:true}).fill('renamed_lookup');await upload(page).click();await expect(panel(page)).toHaveCount(0);const calls=service.moduleCalls;expect(calls.map(call=>call.operation)).toEqual(['validate-toolkit','validate-toolkit','import-toolkit']);expect(calls[1]!.source).toContain('@name renamed_lookup');expect(calls[2]!.source).toBe(calls[1]!.source);expect(calls[2]!.source).toContain('export async function create_ticket');await expect(page.getByRole('button',{name:'View Renamed Lookup',exact:true})).toBeVisible();});
});

test('local/tool.custom-module.import',async({page})=>{
 const service=await installModules(page);await validated(page);const pending=deferred();service.beforeModule=async call=>{if(call.operation==='import-toolkit')await pending.promise;};
 await test.step('TP04/tool.custom-module.import/01',async()=>{await upload(page).click();await expect(upload(page)).toBeDisabled();await page.keyboard.press('Enter');await expect.poll(()=>service.moduleCalls.filter(call=>call.operation==='import-toolkit')).toEqual([{operation:'import-toolkit',filename:'customer_tools.ts',module_name:'customer_tools',source,agent_id:'agent-main'}]);});
 pending.resolve();await test.step('TP04/tool.custom-module.import/02',async()=>{await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'View Lookup Customer',exact:true})).toBeVisible();await expect(toolCreateButton(page)).toBeFocused();await expect(page.getByRole('status').filter({hasText:'created'})).toContainText('updated');expect(service.modules.get('customer_tools')?.source).toBe(source);await page.reload();await expect(page.getByRole('button',{name:'View Lookup Customer',exact:true})).toBeVisible();});
 Object.assign(service.api.host,{mainAgentId:null});await enter(page);await chooseModule(page);await validate(page).click();await test.step('TP04/tool.custom-module.import/03',async()=>{await expect(panel(page).getByRole('button',{name:'Review replacement',exact:true})).toBeDisabled();await expect(panel(page)).toContainText('target agent');});
});

test('local/tool.custom-module.import.error',async({page})=>{
 const service=await installModules(page);service.failures.set('import-toolkit',{status:503,message:'Import service rejected this module.'});await validated(page);
 await test.step('TP04/tool.custom-module.import.error/01',async()=>{await upload(page).click();await expect(panel(page).getByRole('alert')).toContainText('Import service rejected');await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);await expect(upload(page)).toBeEnabled();expect(service.modules.size).toBe(0);});
 await test.step('TP04/tool.custom-module.import.error/02',async()=>{service.failures.clear();await upload(page).click();await expect(panel(page)).toHaveCount(0);const calls=service.moduleCalls.filter(call=>call.operation==='import-toolkit');expect(calls).toHaveLength(2);expect(calls[0]).toEqual(calls[1]);expect(service.modules.get('customer_tools')?.source).toBe(source);});
});

test('local/tool.custom-module.close',async({page})=>{
 const service=await installModules(page);await loaded(page);await panel(page).getByLabel('Module source',{exact:true}).fill(source+'\n// uncommitted');
 await test.step('TP04/tool.custom-module.close/01',async()=>{await clickSettledClose(panel(page).getByRole('button',{name:'Close tool module',exact:true}));await expect(page.getByRole('alertdialog').getByRole('button',{name:'Keep editing',exact:true})).toBeFocused();await page.keyboard.press('Escape');await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source+'\n// uncommitted');await clickSettledClose(panel(page).getByRole('button',{name:'Close tool module',exact:true}));await page.getByRole('alertdialog').getByRole('button',{name:'Discard changes',exact:true}).click();await expect(panel(page)).toHaveCount(0);await expect(toolCreateButton(page)).toBeFocused();expect(service.moduleCalls).toHaveLength(0);await enter(page);await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveCount(0);});
});

test('native module controls support keyboard, settled wide and narrow rendering and one form',{ tag: '@viewport-matrix' }, async({page})=>{
 await installModules(page);const warnings:string[]=[],errors:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&/acorn-|Vue warn/.test(message.text()))warnings.push(message.text());});page.on('pageerror',error=>errors.push(error.message));
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:900});const add=await openUpload(page);await expect(add).toBeEnabled();await add.focus();await add.press('ArrowDown');const menu=page.getByRole('menu',{name:'Create tool',exact:true});await expect(menu).toBeFocused();await page.keyboard.press('ArrowDown');await expect(menu).toHaveAttribute('aria-activedescendant',(await menu.getByRole('menuitem',{name:'Upload tool',exact:true}).getAttribute('id'))!);await page.keyboard.press('Enter');await expect(panel(page).getByRole('heading',{name:'Upload tool',exact:true})).toBeFocused();
  await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp04-empty-${width}.png`),animations:'disabled'});await chooseModule(page);await validate(page).click();await expect(upload(page)).toBeEnabled();await panel(page).locator('acorn-disclosure[label="Lookup Customer"] summary').focus();await page.keyboard.press('Enter');await expect(panel(page).getByLabel('Tool name',{exact:true})).toBeVisible();
  await expect(validate(page)).toBeInViewport();await expect(upload(page)).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);expect(await panel(page).locator('acorn-form > form').count()).toBe(1);expect(await panel(page).locator('form form').count()).toBe(0);await expect(panel(page).getByRole('textbox',{name:'Module name',exact:true})).toHaveCount(0);
  await panel(page).getByLabel('Tool name',{exact:true}).focus();await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp04-preview-${width}.png`),animations:'disabled'});await clickSettledClose(panel(page).getByRole('button',{name:'Close tool module',exact:true}));await page.getByRole('alertdialog').getByRole('button',{name:'Discard changes',exact:true}).click();await expect(add).toBeFocused();
 }
 expect(warnings).toEqual([]);expect(errors).toEqual([]);
});

test('supported extensions, native drop and enforced size limit preserve the module contract',async({page})=>{
 const service=await installModules(page);await enter(page);
 for(const extension of ['js','mjs','ts','mts']){await chooseModule(page,source,'01 Customer.'+extension);await expect(panel(page).getByText('toolkit-01-customer',{exact:true})).toBeVisible();await expect(validate(page)).toBeEnabled();}
 const dropped=await page.evaluateHandle(body=>{const transfer=new DataTransfer();transfer.items.add(new File([body],'Dropped tools.mjs',{type:'text/javascript'}));return transfer;},source);await panel(page).locator('acorn-file-upload').dispatchEvent('drop',{dataTransfer:dropped});await expect(panel(page).getByText('dropped-tools',{exact:true})).toBeVisible();await dropped.dispose();
 const large=source+'\n/*'+('x'.repeat(513000))+'*/';await chooseModule(page,large,'large.ts');await expect(panel(page).getByLabel('Module source',{exact:true})).toHaveValue(source);await expect(validate(page)).toBeDisabled();await expect(panel(page).getByRole('alert')).toContainText('500 KB');expect(service.moduleCalls).toHaveLength(0);
});

test('a valid empty preview and no-tool import return accurate completion feedback',async({page})=>{
 const service=await installModules(page);service.preview.tools=[];service.importResult.tools=[];await loaded(page);await validate(page).click();await expect(panel(page).getByText('Ready to upload 0 tools',{exact:true})).toBeVisible();await expect(panel(page)).toContainText('No exported tools were returned.');await expect(upload(page)).toBeEnabled();await upload(page).click();await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('status').filter({hasText:'No tools were returned'})).toBeVisible();expect(service.modules.size).toBe(1);
});

test('a completed import with failed catalog read retries only that read',async({page})=>{
 const service=await installModules(page);await validated(page);service.beforeModule=async call=>{if(call.operation==='import-toolkit')service.api.failures.set('tools',503);};await upload(page).click();await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('alert').filter({hasText:'Imported customer_tools'})).toContainText('could not be refreshed');const retry=page.getByRole('button',{name:'Retry tool list',exact:true});await retry.click();await expect(retry).toBeVisible();service.api.failures.delete('tools');await retry.click();await expect(retry).toHaveCount(0);await expect(page.getByRole('button',{name:'View Lookup Customer',exact:true})).toBeVisible();expect(service.moduleCalls.filter(call=>call.operation==='import-toolkit')).toHaveLength(1);
});

test('default demo module import persists through independent catalog and settings reads',async({page})=>{
 await page.route('**/api/runtime-config',async route=>{const response=await route.fetch(),config=await response.json();await route.fulfill({json:{...config,mode:'preview',agentflow:{...config.agentflow,enabled:false}}});});await loaded(page);await validate(page).click();await expect(upload(page)).toBeEnabled();await upload(page).click();await expect(panel(page)).toHaveCount(0);await page.getByRole('button',{name:'View Lookup Customer',exact:true}).click();const detail=page.locator('#tool-details-panel');await detail.getByRole('button',{name:'Edit tool',exact:true}).click();await expect(detail.getByLabel('Description',{exact:true})).toHaveValue('Find one customer.');await expect(detail.getByLabel('Group',{exact:true})).toHaveValue('Customer data');
});
