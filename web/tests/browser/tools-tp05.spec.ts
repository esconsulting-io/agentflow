import { chooseDrawerAction, drawerActionTrigger, expectDrawerActionEnabled, clickSettledClose } from './drawer-actions';
import { viewportWidths } from './viewport-lanes';
import {expect,test,type Page} from '@playwright/test';
import {readFile} from 'node:fs/promises';
import {archivedSource,deferred,details,enterMaintenance,installMaintenance} from './tools-maintenance-fixture';
test.use({acceptDownloads:true});
const sourceSection=(page:any)=>details(page).getByRole('region',{name:'Module source',exact:true});
async function ready(page:any){await enterMaintenance(page);await expect(sourceSection(page)).toContainText('customer_tools');}
async function editName(page: Page, value = 'renamed_customer') {
 await ready(page);
 const drawer = details(page);
 await drawer.getByRole('button', { name: 'Edit tool', exact: true }).click();
 await expect(drawer.getByLabel('Description', { exact: true })).toBeFocused();
 const name = drawer.getByLabel('API name', { exact: true });
 await name.fill(value);
 await expect(name).toHaveValue(value);
}
async function closeRenamedTool(page: Page) {
 const drawer = details(page);
 await expect(drawer.getByRole('heading', { name: 'Renamed Customer', exact: true })).toBeVisible();
 await expect(drawer.getByRole('button', { name: 'Edit tool', exact: true })).toBeVisible();
 await clickSettledClose(drawer.getByRole('button', { name: 'Close tool details', exact: true }));
 await expect(page.getByRole('button', { name: 'View Renamed Customer', exact: true })).toBeVisible();
}
test('local/tool.module.source.read',async({page})=>{
 const service=await installMaintenance(page),pending=deferred();service.before=async call=>{if(call.operation==='list-toolkits')await pending.promise;};await enterMaintenance(page);
 await test.step('TP05/tool.module.source.read/01',async()=>{await expect(details(page).getByRole('status').filter({hasText:'Loading module source'})).toBeVisible();});pending.resolve();
 await test.step('TP05/tool.module.source.read/02',async()=>{await expect(sourceSection(page)).toContainText('customer_tools');await expect(sourceSection(page)).toContainText('export function lookup');});
 await clickSettledClose(details(page).getByRole('button',{name:'Close tool details',exact:true}));service.owner=false;await enterMaintenance(page);
 await test.step('TP05/tool.module.source.read/03',async()=>{await expect(sourceSection(page)).toHaveCount(0);await clickSettledClose(details(page).getByRole('button',{name:'Close tool details',exact:true}));const count=service.calls.filter(c=>c.operation==='list-toolkits').length;await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();await expect(details(page)).toBeVisible();expect(service.calls.filter(c=>c.operation==='list-toolkits')).toHaveLength(count);});
 await clickSettledClose(details(page).getByRole('button',{name:'Close tool details',exact:true}));service.failures.set('list-toolkits',{status:503,message:'Archived module lookup unavailable.'});await enterMaintenance(page);
 await test.step('TP05/tool.module.source.read/04',async()=>{await expect(details(page).getByRole('alert').filter({hasText:'Archived module lookup unavailable'})).toBeVisible();});
});
test('local/tool.module.source.download-edit',async({page})=>{
 await installMaintenance(page);await ready(page);
 await test.step('TP05/tool.module.source.download-edit/01',async()=>{const wait=page.waitForEvent('download');await sourceSection(page).getByRole('link',{name:'Download module',exact:true}).click();const result=await wait;expect(result.suggestedFilename()).toBe('customer_tools.ts');expect(await readFile((await result.path())!,'utf8')).toBe(archivedSource);});
 await test.step('TP05/tool.module.source.download-edit/02',async()=>{await sourceSection(page).getByRole('button',{name:'Edit module',exact:true}).click();await expect(page.locator('#tool-upload-panel').getByLabel('Module source',{exact:true})).toHaveValue(archivedSource);await expect(page.locator('#tool-upload-panel')).toContainText(/replace/i);});
 await test.step('TP04/tool.custom-module.open/02',async()=>{const panel=page.locator('#tool-upload-panel');await expect(panel).toContainText('customer_tools');await expect(panel.getByText('Not validated',{exact:true})).toBeVisible();await expect(panel.getByRole('button',{name:'Upload',exact:true})).toBeDisabled();await expect(panel.getByRole('heading')).toBeFocused();});
});
test('local/tool.module.rename',async({page})=>{
 const service=await installMaintenance(page);await editName(page);await details(page).getByLabel('Description',{exact:true}).fill('Changed after rename');const pending=deferred();service.before=async call=>{if(call.operation==='import-toolkit')await pending.promise;};
 await test.step('TP05/tool.module.rename/01',async()=>{await details(page).getByRole('button',{name:'Save tool settings',exact:true}).click();await expect(details(page).getByRole('button',{name:'Save tool settings',exact:true})).toBeDisabled();await expect.poll(()=>service.calls.filter(c=>c.operation==='validate-toolkit').length).toBe(1);expect(service.calls.find(c=>c.operation==='validate-toolkit')?.source).toContain('@name renamed_customer');});pending.resolve();
 await test.step('TP05/tool.module.rename/02',async()=>{await closeRenamedTool(page);expect(service.calls.filter(c=>c.operation==='import-toolkit').map(c=>c.agent_id)).toEqual(['agent-a','agent-b','agent-main']);expect([...service.assignments.get('renamed-lookup')!].sort()).toEqual(['agent-a','agent-b','agent-main']);expect(service.records.get('renamed-lookup')?.description).toBe('Changed after rename');await page.reload();await page.getByRole('button',{name:'View Renamed Customer',exact:true}).click();await expect(details(page)).toContainText('Changed after rename');});
 service.owner=false;await clickSettledClose(details(page).getByRole('button',{name:'Close tool details',exact:true}));await page.getByRole('button',{name:'View Renamed Customer',exact:true}).click();await details(page).getByRole('button',{name:'Edit tool',exact:true}).click();
 await test.step('TP05/tool.module.rename/03',async()=>{await expect(details(page).getByLabel('API name',{exact:true})).toBeDisabled();await expect(details(page)).toContainText('uploaded module');});
});
test('local/tool.module.rename.partial',async({page})=>{
 const service=await installMaintenance(page);service.failures.set('import-toolkit:agent-b',{status:503,message:'Support assignment unavailable.'});await editName(page);await details(page).getByRole('button',{name:'Save tool settings',exact:true}).click();
 await test.step('TP05/tool.module.rename.partial/01',async()=>{await expect(details(page).getByRole('alert')).toContainText(/partially|partial/i);expect(service.calls.filter(c=>c.operation==='import-toolkit').map(c=>c.agent_id)).toEqual(['agent-a','agent-b']);await expect(details(page).getByRole('button',{name:'Reconcile rename',exact:true})).toBeVisible();});
 await test.step('TP05/tool.module.rename.partial/02',async()=>{service.failures.clear();await details(page).getByRole('button',{name:'Reconcile rename',exact:true}).click();await expect(details(page).getByRole('button',{name:'Retry remaining rename',exact:true})).toBeEnabled();await details(page).getByRole('button',{name:'Retry remaining rename',exact:true}).click();await closeRenamedTool(page);expect(service.calls.filter(c=>c.operation==='import-toolkit'&&c.agent_id==='agent-a')).toHaveLength(1);expect([...service.assignments.get('renamed-lookup')!].sort()).toEqual(['agent-a','agent-b','agent-main']);expect(service.calls.filter(c=>c.operation==='list-toolkits').length).toBeGreaterThan(1);expect(service.calls.filter(c=>c.operation==='retrieve'&&c.toolId==='renamed-lookup').length).toBeGreaterThan(0);});
});
test('local/tool.custom.delete',async({page})=>{
 const service=await installMaintenance(page);service.owner=false;await enterMaintenance(page);const remove=drawerActionTrigger(details(page));
 await test.step('TP05/tool.custom.delete/01',async()=>{await expect(remove).toBeEnabled();await chooseDrawerAction(details(page), 'Delete tool');await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true})).toContainText('every agent');});
 await test.step('TP05/tool.custom.delete/02',async()=>{await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Cancel',exact:true}).click();await expect(remove).toBeFocused();expect(service.records.has('t-06')).toBe(true);expect(service.calls.filter(c=>c.operation.startsWith('delete-'))).toHaveLength(0);});
 await test.step('TP05/tool.custom.delete/03',async()=>{await chooseDrawerAction(details(page), 'Delete tool');await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Delete tool',exact:true}).click();await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true})).toBeHidden();await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toHaveCount(0);expect(service.calls.filter(c=>c.operation.startsWith('delete-')).map(c=>[c.operation,c.agentId])).toEqual([['delete-agent-tool','agent-a'],['delete-agent-tool','agent-b'],['delete-agent-tool','agent-main'],['delete-catalog-tool',undefined]]);expect(service.records.has('t-06')).toBe(false);});
});
test('local/tool.custom.delete.error',async({page})=>{
 const service=await installMaintenance(page);service.owner=false;service.failures.set('delete-agent-tool:agent-a',{status:503,message:'First assignment rejected.'});await enterMaintenance(page);await expectDrawerActionEnabled(details(page), 'Delete tool', true);await chooseDrawerAction(details(page), 'Delete tool');await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Delete tool',exact:true}).click();
 await test.step('TP05/tool.custom.delete.error/01',async()=>{await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('alert')).toContainText('First assignment rejected');expect(service.records.has('t-06')).toBe(true);expect(service.assignments.get('t-06')?.size).toBe(3);});
 await test.step('TP05/tool.custom.delete.error/02',async()=>{service.failures.clear();service.failures.set('delete-agent-tool:agent-b',{status:503,message:'Second assignment rejected.'});await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Delete tool',exact:true}).click();await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('alert')).toContainText(/partial/i);service.failures.clear();await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Reconcile deletion',exact:true}).click();await page.getByRole('alertdialog',{name:'Delete tool',exact:true}).getByRole('button',{name:'Retry remaining deletion',exact:true}).click();await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true})).toBeHidden();await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toHaveCount(0);expect(service.calls.filter(c=>c.operation==='delete-agent-tool'&&c.agentId==='agent-a')).toHaveLength(2);expect(service.records.has('t-06')).toBe(false);});
});
test('only-export uninstall uses the module boundary',async({page})=>{
 const service=await installMaintenance(page);service.source=archivedSource.slice(0,archivedSource.indexOf('/**',4));await ready(page);
 await test.step('TP05/tool.custom.delete/04',async()=>{await expectDrawerActionEnabled(details(page), 'Delete tool', true);await chooseDrawerAction(details(page), 'Delete tool');const confirm=page.getByRole('alertdialog',{name:'Delete tool',exact:true});await expect(confirm).toContainText(/Uninstall.*customer_tools/);await confirm.getByRole('button',{name:'Delete tool',exact:true}).click();await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true})).toBeHidden();await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toHaveCount(0);expect(service.calls.filter(c=>c.operation==='uninstall-toolkit')).toHaveLength(1);expect(service.calls.filter(c=>c.operation.startsWith('delete-'))).toHaveLength(0);expect(service.owner).toBe(false);});
});
test('one export retires through validated replacement and preserves its sibling',async({page})=>{
 const service=await installMaintenance(page);await ready(page);
 await test.step('TP05/tool.custom.delete/05',async()=>{await expectDrawerActionEnabled(details(page), 'Delete tool', true);await chooseDrawerAction(details(page), 'Delete tool');const confirm=page.getByRole('alertdialog',{name:'Delete tool',exact:true});await expect(confirm).toContainText('Other tools');await confirm.getByRole('button',{name:'Delete tool',exact:true}).click();await expect(page.getByRole('alertdialog',{name:'Delete tool',exact:true})).toBeHidden();await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toHaveCount(0);await expect(page.getByRole('button',{name:'View Create Ticket',exact:true})).toBeVisible();expect(service.source).not.toContain('export function lookup');expect(service.source).toContain('export async function create_ticket');expect(service.calls.filter(c=>c.operation==='validate-toolkit')).toHaveLength(1);expect(service.calls.filter(c=>c.operation==='import-toolkit')).toHaveLength(1);expect(service.calls.filter(c=>c.operation==='uninstall-toolkit')).toHaveLength(0);await page.reload();await expect(page.getByRole('button',{name:'View Create Ticket',exact:true})).toBeVisible();});
});
test('accepted rename with a lost response reconciles assignments before retry and never reimports the accepted agent',async({page})=>{
 const service=await installMaintenance(page);service.disconnectAfter.add('import-toolkit:agent-a');await editName(page);await details(page).getByRole('button',{name:'Save tool settings',exact:true}).click();await expect(details(page).getByRole('alert')).toContainText(/partially/);expect([...service.assignments.get('renamed-lookup')!]).toEqual(['agent-a']);await details(page).getByRole('button',{name:'Reconcile rename',exact:true}).click();await details(page).getByRole('button',{name:'Retry remaining rename',exact:true}).click();await closeRenamedTool(page);expect(service.calls.filter(c=>c.operation==='import-toolkit').map(c=>c.agent_id)).toEqual(['agent-a','agent-b','agent-main']);
});
test('accepted assignment deletion with a lost response is recovered by readback without replay',async({page})=>{
 const service=await installMaintenance(page);service.owner=false;service.disconnectAfter.add('delete-agent-tool:agent-a');await enterMaintenance(page);await chooseDrawerAction(details(page), 'Delete tool');const confirm=page.getByRole('alertdialog',{name:'Delete tool',exact:true});await confirm.getByRole('button',{name:'Delete tool',exact:true}).click();await expect(confirm.getByRole('alert')).toContainText('partially');expect(service.assignments.get('t-06')?.has('agent-a')).toBe(false);await confirm.getByRole('button',{name:'Reconcile deletion',exact:true}).click();await confirm.getByRole('button',{name:'Retry remaining deletion',exact:true}).click();await expect(confirm).toBeHidden();expect(service.calls.filter(c=>c.operation==='delete-agent-tool'&&c.agentId==='agent-a')).toHaveLength(1);expect(service.records.has('t-06')).toBe(false);
});
test('accepted catalog deletion with failed refresh retries only reads',async({page})=>{
 const service=await installMaintenance(page);service.owner=false;service.before=async call=>{if(call.operation==='delete-catalog-tool')service.api.failures.set('tools',503);};await enterMaintenance(page);await chooseDrawerAction(details(page), 'Delete tool');const confirm=page.getByRole('alertdialog',{name:'Delete tool',exact:true});await confirm.getByRole('button',{name:'Delete tool',exact:true}).click();await expect(confirm.getByRole('alert')).toContainText(/partially/);expect(service.records.has('t-06')).toBe(false);const writes=service.calls.filter(c=>c.operation.startsWith('delete-')).length;service.api.failures.delete('tools');await confirm.getByRole('button',{name:'Reconcile deletion',exact:true}).click();await expect(confirm).toBeHidden();await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toHaveCount(0);expect(service.calls.filter(c=>c.operation.startsWith('delete-'))).toHaveLength(writes);
});
test('module source and destructive confirmation retain native wide/narrow keyboard focus and geometry',{ tag: '@viewport-matrix' }, async({page})=>{
 await installMaintenance(page);const warnings:string[]=[],errors:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&/acorn-|Vue warn/.test(message.text()))warnings.push(message.text());});page.on('pageerror',error=>errors.push(error.message));
 for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:900});await ready(page);await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp05-source-${width}.png`),animations:'disabled'});await sourceSection(page).getByRole('link',{name:'Download module',exact:true}).scrollIntoViewIfNeeded();await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp05-source-actions-${width}.png`),animations:'disabled'});
  const remove=drawerActionTrigger(details(page));
  await remove.focus();
  await page.keyboard.press('ArrowDown');
  const menu=details(page).getByRole('menu',{name:'More actions',exact:true});
  const deleteItem=menu.getByRole('menuitem',{name:'Delete tool',exact:true});
  await expect(deleteItem).toHaveAttribute('id',/\S/);
  await expect(menu).toBeFocused();
  await expect(menu).toHaveAttribute('aria-activedescendant',(await deleteItem.getAttribute('id'))!);
  await page.keyboard.press('Enter');
  const confirm=page.getByRole('alertdialog',{name:'Delete tool',exact:true});await expect(confirm).toBeVisible();await expect(confirm.getByRole('button',{name:'Cancel',exact:true})).toBeFocused();await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp05-delete-${width}.png`),animations:'disabled'});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.keyboard.press('Escape');await expect(confirm).toBeHidden();await expect(remove).toBeFocused();await sourceSection(page).getByRole('button',{name:'Edit module',exact:true}).click();await expect(page.locator('#tool-upload-panel').getByRole('heading')).toBeFocused();await clickSettledClose(page.locator('#tool-upload-panel').getByRole('button',{name:'Close tool module',exact:true}));await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toBeFocused();
 }
 expect(warnings).toEqual([]);expect(errors).toEqual([]);
});
test('a click on Edit tool survives the module lookup finishing before the button is released',async({page})=>{
 await page.setViewportSize({width:1440,height:900});
 const service=await installMaintenance(page),lookup=deferred();service.before=async call=>{if(call.operation==='list-toolkits')await lookup.promise;};
 await enterMaintenance(page);await expect(details(page).getByRole('status').filter({hasText:'Loading module source'})).toBeVisible();
 await expectDrawerActionEnabled(details(page),'Delete tool',false);
 const edit=details(page).getByRole('button',{name:'Edit tool',exact:true});
 const box=(await edit.boundingBox())!;
 await edit.hover({position:{x:box.width*0.9,y:box.height/2}});
 await page.mouse.down();lookup.resolve();await expect(sourceSection(page)).toContainText('customer_tools');await page.mouse.up();
 await expect(details(page).getByLabel('Description',{exact:true})).toHaveValue('Find one customer.');
});
test('a toolkit without archived ownership cannot fall through to custom catalog deletion',async({page})=>{
 const service=await installMaintenance(page);service.owner=false;service.records.get('t-06')!.source='toolkit';service.sync();await enterMaintenance(page);await expect.poll(()=>service.calls.filter(c=>c.operation==='list-toolkits').length).toBe(1);await expect(details(page).getByRole('status')).toHaveCount(0);await expectDrawerActionEnabled(details(page),'Delete tool',false);await details(page).getByRole('button',{name:'Edit tool',exact:true}).click();await expect(details(page).getByLabel('API name',{exact:true})).toBeDisabled();expect(service.calls.filter(c=>c.operation.startsWith('delete-'))).toHaveLength(0);
});
test('rename metadata stays on the captured edit agent when the returned tool owner differs',async({page})=>{
 const service=await installMaintenance(page);service.recordAgentIdFromImport=true;service.records.get('t-06')!.agents=[{id:'agent-a',name:'Sales'},{id:'agent-main',name:'Main'},{id:'agent-b',name:'Support'}];service.sync();await editName(page);await details(page).getByLabel('Description',{exact:true}).fill('Captured edit agent');await details(page).getByRole('button',{name:'Save tool settings',exact:true}).click();await closeRenamedTool(page);expect(service.calls.filter(c=>c.operation==='import-toolkit').map(c=>c.agent_id)).toEqual(['agent-a','agent-main','agent-b']);expect(service.calls.find(c=>c.operation==='update')?.agentId).toBe('agent-main');expect(service.records.get('renamed-lookup')?.description).toBe('Captured edit agent');
});
