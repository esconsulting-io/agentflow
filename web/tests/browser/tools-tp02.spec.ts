import { availabilityButton, changeAvailability, expectAvailability } from './availability-actions';
import { viewportWidths } from './viewport-lanes';
import { expect,test } from '@playwright/test';
import { deferred,edit,installSettings,openTool,panel } from './tools-settings-fixture';
import { clickSettledClose } from './drawer-actions';

async function start(page:Parameters<typeof installSettings>[0]){const service=await installSettings(page);await openTool(page);return service;}
const save=(page:Parameters<typeof panel>[0])=>panel(page).getByRole('button',{name:'Save tool settings',exact:true});
const field=(page:Parameters<typeof panel>[0],name:string)=>panel(page).getByLabel(name,{exact:true});

test('local/tool.metadata.edit.open',async({page})=>{
 const service=await installSettings(page),pending=deferred();
 service.api.catalogs.tools.find(row=>row.id==='t-06')!.toolInfo!.inputSchema={type:'object',properties:{}};
 await openTool(page);
 service.beforeOperation=async call=>{if(call.operation==='retrieve')await pending.promise;};
 await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);
 await test.step('TP02/tool.metadata.edit.open/01',async()=>{await expect(panel(page).getByText('Loading current tool values…',{exact:true})).toBeVisible();expect(service.calls.map(c=>c.operation)).toEqual(['retrieve']);});
 pending.resolve();
 await test.step('TP02/tool.metadata.edit.open/02',async()=>{await expect(field(page,'Description')).toHaveValue('Authoritative description');await expect(field(page,'Description')).toBeFocused();await expect(field(page,'Group')).toHaveValue('Current group');expect(service.calls.filter(c=>c.operation!=='retrieve')).toHaveLength(0);});
 await clickSettledClose(panel(page).getByRole('button',{name:'Close tool details',exact:true}));
 await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();await edit(page);
 await test.step('TP02/tool.metadata.edit.open/03',async()=>{await expect(field(page,'Require Approval')).toBeEnabled();expect(await panel(page).getByRole('textbox').evaluateAll(nodes=>nodes.filter(n=>!(n as HTMLInputElement).disabled).length)).toBe(0);});
});

test('local/tool.metadata.edit.error',async({page})=>{
 const service=await start(page);service.failures.set('retrieve',{status:403,message:'This tool is read-only.'});
 await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);
 await test.step('TP02/tool.metadata.edit.error/01',async()=>{await expect(panel(page).getByRole('alert')).toContainText('read-only');await expect(save(page)).toHaveCount(0);expect(service.calls.filter(c=>c.operation!=='retrieve')).toHaveLength(0);});
 service.failures.clear();service.records.get('t-06')!.revision=0;await edit(page);await expect(panel(page).getByRole('alert')).toContainText('revision');
 service.records.get('t-06')!.revision=9;
 await test.step('TP02/tool.metadata.edit.error/02',async()=>{await edit(page);await expect(field(page,'Description')).toHaveValue('Authoritative description');});
});

test('local/tool.metadata.draft.change',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);
 await test.step('TP02/tool.metadata.draft.change/02',async()=>{await expect(save(page)).toHaveCount(0);});
 await test.step('TP02/tool.metadata.draft.change/01',async()=>{await field(page,'Description').fill('New description');await field(page,'Group').fill('Billing');await field(page,'Tags').fill(' billing, billing, priority ');await field(page,'Enabled').uncheck();await field(page,'Require Approval').check();await expect(save(page)).toBeEnabled();expect(service.inspect()).toMatchObject({description:'Authoritative description',enabled:true,requiresApproval:false,tags:['current']});expect(service.calls.filter(c=>c.operation!=='retrieve')).toHaveLength(0);});
});

test('local/tool.metadata.cancel',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Discard me');
 await test.step('TP02/tool.metadata.cancel/01',async()=>{await panel(page).getByRole('button',{name:'Discard tool changes',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Fetch customer',exact:true})).toBeFocused();expect(service.calls.filter(c=>c.operation!=='retrieve')).toHaveLength(0);});
 await expect(field(page,'Description')).toHaveValue('Authoritative description');await field(page,'Description').fill('Save me');const pending=deferred();service.beforeOperation=async c=>{if(c.operation==='update')await pending.promise;};await save(page).click();
 await test.step('TP02/tool.metadata.cancel/02',async()=>{await expect(panel(page).getByRole('button',{name:'Discard tool changes',exact:true})).toBeDisabled();});pending.resolve();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();
});

test('local/tool.metadata.save',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Saved description');await field(page,'Group').fill('');await field(page,'Tags').fill(' billing, billing, priority ');const pending=deferred();service.beforeOperation=async c=>{if(c.operation==='update')await pending.promise;};
 await test.step('TP02/tool.metadata.save/01',async()=>{await save(page).click();await expect(save(page)).toBeDisabled();await page.keyboard.press('Enter');expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(1);expect(service.calls.find(c=>c.operation==='update')).toMatchObject({agentId:'agent-main',toolId:'t-06',patch:{expected_revision:8,description:'Saved description',group:null,tags:['billing','priority']}});expect(Object.keys(service.calls.find(c=>c.operation==='update')!.patch!).sort()).toEqual(['description','expected_revision','group','tags']);});
 pending.resolve();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();
 await test.step('TP02/tool.metadata.save/02',async()=>{await page.reload();await page.getByRole('button',{name:'View Fetch customer',exact:true}).click();await edit(page);await expect(field(page,'Description')).toHaveValue('Saved description');await expect(field(page,'Tags')).toHaveValue('billing, priority');expect(service.inspect().revision).toBe(9);});
 await field(page,'Description').fill('');await field(page,'Tags').fill('');await save(page).click();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();expect(service.calls.filter(c=>c.operation==='update').at(-1)?.patch).toEqual({expected_revision:9,description:null,tags:[]});await edit(page);await expect(field(page,'Description')).toHaveValue('');await expect(field(page,'Tags')).toHaveValue('');expect(service.inspect()).toMatchObject({revision:10,description:'',group:null,tags:[]});
});

test('local/tool.metadata.save.error',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Retained rejected draft');
 await test.step('TP02/tool.metadata.save.error/01',async()=>{for(const status of [422,503]){service.failures.set('update',{status,message:status===422?'Description rejected.':'Service unavailable.'});await save(page).click();await expect(panel(page).getByRole('alert')).toContainText(status===422?'Description rejected':'Service unavailable');await expect(field(page,'Description')).toHaveValue('Retained rejected draft');await expect(save(page)).toBeEnabled();}});
 await test.step('TP02/tool.metadata.save.error/02',async()=>{service.failures.set('update',{status:403,message:'This tool is read-only.'});await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('read-only');await expect(save(page)).toBeDisabled();expect(service.inspect().description).toBe('Authoritative description');});
});

test('local/tool.metadata.conflict.reload',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Old draft');Object.assign(service.records.get('t-06')!,{revision:10,description:'Changed elsewhere'});
 await test.step('TP02/tool.metadata.conflict.reload/01',async()=>{await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('changed elsewhere');await expect(field(page,'Description')).toHaveValue('Old draft');});
 await test.step('TP02/tool.metadata.conflict.reload/02',async()=>{await panel(page).getByRole('button',{name:'Reload current values',exact:true}).click();await expect(field(page,'Description')).toHaveValue('Changed elsewhere');await expect(save(page)).toHaveCount(0);});
});

test('local/tool.metadata.refresh.retry',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Committed before refresh');service.beforeOperation=async c=>{if(c.operation==='update')service.api.failures.set('tools',503);};
 await test.step('TP02/tool.metadata.refresh.retry/01',async()=>{await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('saved');expect(service.inspect().description).toBe('Committed before refresh');});
 await test.step('TP02/tool.metadata.refresh.retry/02',async()=>{const retry=panel(page).getByRole('button',{name:'Retry tool refresh',exact:true});await retry.click();await expect(retry).toBeVisible();service.api.failures.delete('tools');await retry.click();await expect(retry).toHaveCount(0);expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(1);await clickSettledClose(panel(page).getByRole('button',{name:'Close tool details',exact:true}));await expect(page.getByRole('table',{name:'Tools',exact:true})).toContainText('Committed before refresh');});
});

test('local/tool.availability.toggle',async({page})=>{
 const service=await installSettings(page);await page.goto('/configuration/tools');const control=availabilityButton(page,'Fetch customer');
 await test.step('TP02/tool.availability.toggle/01',async()=>{await expect(control).toBeVisible({timeout:45_000});await control.click();await expect(page.getByRole('dialog')).toContainText('assignments');});
 await test.step('TP02/tool.availability.toggle/02',async()=>{await page.getByRole('dialog').getByRole('button',{name:'Cancel',exact:true}).click();expect(service.calls.filter(c=>c.operation==='availability')).toHaveLength(0);await expectAvailability(control, true);});
 const pending=deferred();service.beforeOperation=async c=>{if(c.operation==='availability')await pending.promise;};
 await test.step('TP02/tool.availability.toggle/03',async()=>{await changeAvailability(control);await expectAvailability(control, false);await expect(control).toBeDisabled();pending.resolve();await expect(control).toBeEnabled();expect(service.inspect().enabled).toBe(false);});
 await test.step('TP02/tool.availability.toggle/04',async()=>{service.failures.set('availability',{status:503,message:'Could not change availability.'});await changeAvailability(control);await expect(page.getByRole('alert')).toContainText('availability');await expectAvailability(control, false);expect(service.inspect().enabled).toBe(false);});
});

test('local/tool.approval.toggle',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Require Approval').check();
 await test.step('TP02/tool.approval.toggle/01',async()=>{await save(page).click();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();expect(service.calls.find(c=>c.operation==='approval')).toMatchObject({agentId:'agent-main',toolId:'t-06',enabled:true,timeout:300});expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(0);await edit(page);await expect(field(page,'Require Approval')).toBeChecked();});
 await field(page,'Require Approval').uncheck();service.failures.set('approval',{status:503,message:'Approval change failed.'});
 await test.step('TP02/tool.approval.toggle/02',async()=>{await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('Approval');expect(service.inspect().requiresApproval).toBe(true);});
});

test('local/tool.metadata.save.partial',async({page})=>{
 const service=await start(page);await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();await edit(page);await field(page,'Description').fill('Committed metadata');await field(page,'Require Approval').check();service.failures.set('approval',{status:503,message:'Approval step failed.'});
 await test.step('TP02/tool.metadata.save.partial/01',async()=>{await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('Approval');expect(service.inspect()).toMatchObject({description:'Committed metadata',revision:9,requiresApproval:false});await expect(field(page,'Description')).toHaveValue('Committed metadata');});
 await test.step('TP02/tool.metadata.save.partial/02',async()=>{service.failures.delete('approval');await save(page).click();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(1);expect(service.inspect()).toMatchObject({revision:9,requiresApproval:true});});
});

test('tool settings keep native keyboard focus and fit wide and narrow companion panes',{ tag: '@viewport-matrix' }, async({page})=>{
 await installSettings(page);const errors:string[]=[];page.on('pageerror',error=>errors.push(error.message));const dialogWarnings:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&message.text().startsWith('acorn-dialog:'))dialogWarnings.push(message.text());});
 for(const width of viewportWidths([1440,390])){
  await page.setViewportSize({width,height:900});await openTool(page);
  const editButton=panel(page).getByRole('button',{name:'Edit tool',exact:true});await editButton.focus();await editButton.press('Enter');
  const description=field(page,'Description');await description.fill('Keyboard draft');await description.focus();await expect(description).toBeFocused();await page.keyboard.press('Shift+Tab');await expect(field(page,'Require Approval')).toBeFocused();await expect(field(page,'Require Approval')).toBeInViewport();await page.keyboard.press('Shift+Tab');await expect(field(page,'Enabled')).toBeFocused();await page.keyboard.press('Tab');await expect(field(page,'Require Approval')).toBeFocused();await page.keyboard.press('Tab');await expect(description).toBeFocused();await page.keyboard.press('Tab');await expect(field(page,'Group')).toBeFocused();
  await page.keyboard.press('Tab');await expect(field(page,'Tags')).toBeFocused();
  await page.keyboard.press('Tab');await expect(panel(page).getByRole('button',{name:'More actions',exact:true})).toBeFocused();
  await expect(save(page)).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  expect(await panel(page).locator('acorn-form > form').count()).toBe(1);expect(await panel(page).locator('form form').count()).toBe(0);
  await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp02-${width}.png`)});
  await panel(page).getByRole('button',{name:'Discard tool changes',exact:true}).click();await expect(panel(page).getByRole('heading',{name:'Fetch customer',exact:true})).toBeFocused();
  await clickSettledClose(page.getByRole('button',{name:'Close tool details',exact:true}));
  await expect(page.getByRole('button',{name:'View Fetch customer',exact:true})).toBeFocused();
  await expect.poll(()=>page.evaluate(()=>document.getAnimations().some(animation=>animation.playState==='running'&&animation.effect?.getTiming().iterations!==Infinity))).toBe(false);
  const toggle=availabilityButton(page,'Fetch customer');await toggle.focus();await toggle.press('Space');await expect(page.getByRole('dialog').getByRole('switch')).toBeFocused();await expect(page.getByRole('dialog')).toContainText('tenant');await expect(page.getByRole('dialog')).toContainText('assignments');await expect(page.getByRole('dialog').getByRole('button',{name:'Save',exact:true})).toBeInViewport();await page.screenshot({path:test.info().outputPath(`agentflow-tools-tp02-confirm-${width}.png`)});await page.keyboard.press('Escape');await expect(page.getByRole('dialog')).toHaveCount(0);await expect(toggle).toBeFocused();await expectAvailability(toggle, true);
  await page.getByRole('tab',{name:'MCPs',exact:true}).click();await page.getByRole('tab',{name:'Tools',exact:true}).click();await expect(toggle).toBeVisible();
 }
 expect(errors).toEqual([]);
 expect(dialogWarnings).toEqual([]);
});

test('readers retain tool details and a missing MainAgent explains unavailable approval',async({page})=>{
 const service=await installSettings(page);Object.assign(service.api.host.permissions,{manage:false,approval:false});await openTool(page,'Search knowledge');
 await expect(panel(page).getByRole('heading',{name:'Search knowledge',exact:true})).toBeVisible();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toHaveCount(0);await expect(page.getByRole('switch')).toHaveCount(0);
 Object.assign(service.api.host,{mainAgentId:null});Object.assign(service.api.host.permissions,{manage:true,approval:true});await openTool(page);await edit(page);await expect(panel(page)).toContainText('no MainAgent');await expect(field(page,'Require Approval')).toHaveCount(0);await expect(field(page,'Description')).toBeEnabled();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close tool details',exact:true}));await page.getByRole('button',{name:'View Search knowledge',exact:true}).click();await expect(panel(page)).toContainText('no MainAgent');await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toHaveCount(0);
});

test('an availability failure after metadata and approval retries only the remaining write',async({page})=>{
 const service=await start(page);await edit(page);await field(page,'Description').fill('Accepted metadata');await field(page,'Require Approval').check();await field(page,'Enabled').uncheck();service.failures.set('availability',{status:503,message:'Availability step failed.'});
 await save(page).click();await expect(panel(page).getByRole('alert')).toContainText('Availability');expect(service.inspect()).toMatchObject({revision:9,description:'Accepted metadata',requiresApproval:true,enabled:true});
 service.failures.delete('availability');await save(page).click();await expect(panel(page).getByRole('button',{name:'Edit tool',exact:true})).toBeVisible();expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(1);expect(service.calls.filter(c=>c.operation==='approval')).toHaveLength(1);expect(service.inspect()).toMatchObject({revision:9,requiresApproval:true,enabled:false});
});

for(const outcome of ['invalid-response','disconnect'] as const)test(`an accepted metadata write with ${outcome} requires verification before retry`,async({page})=>{
 const service=await start(page);await edit(page);await field(page,'Description').fill('Accepted independently');service.unverifiedAfterCommit=outcome;await save(page).click();await expect(panel(page).getByRole('alert')).toContainText(outcome==='disconnect'?'unknown':'could not be verified');await expect(save(page)).toBeDisabled();expect(service.inspect()).toMatchObject({revision:9,description:'Accepted independently'});
 service.unverifiedAfterCommit=null;await panel(page).getByRole('button',{name:'Reload current values',exact:true}).click();await expect(field(page,'Description')).toHaveValue('Accepted independently');await expect(save(page)).toHaveCount(0);expect(service.calls.filter(c=>c.operation==='update')).toHaveLength(1);
});
