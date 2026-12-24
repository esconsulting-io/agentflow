import { viewportWidths } from './viewport-lanes';
import {test,expect} from '@playwright/test';
import {createIntegration,deferred,editIntegration,fillIntegration,integrationPanel as panel} from './integration-settings-fixture';
import {installIntegrationTesting} from './integration-testing-fixture';
import {openSettingsSection} from './settings-sections';
import {draftPanel,installToolAuthoring,openAuthoringDraft} from './tool-authoring-fixture';
import { clickSettledClose } from './drawer-actions';
test('integration catalog retains a verified session result when the API saves no test timestamp',async({page})=>{
 const api=await installIntegrationTesting(page);api.persistTestMetadata=false;await editIntegration(page);
 const row=page.getByRole('table',{name:'Integrations',exact:true}).getByRole('row').filter({has:page.getByRole('button',{name:'View Inventory API',exact:true})});
 await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toContainText('Connection successful.');await expect(row).toContainText('Passed this session');
 await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));await expect(row).toContainText('Passed this session');await page.getByRole('button',{name:'View Inventory API',exact:true}).click();
 api.result={ok:false,error:'Sensitive upstream details'};await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(row).toContainText('Failed this session');
 api.failure=503;await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText("Couldn't test this connection.");await expect(row).toContainText('No saved result');await expect(row).not.toContainText('Failed this session');
 expect(api.settings.records.get('saved-api')?.last_tested_at).toBeNull();expect(api.calls).toHaveLength(3);await page.reload();await expect(row).toContainText('No saved result');await expect(row).not.toContainText('this session');expect(api.calls).toHaveLength(3);
});
test('local/tool.integration.configure-test',async({page})=>{
 const api=await installIntegrationTesting(page),pending=deferred();api.before=()=>pending.promise;await createIntegration(page);await fillIntegration(page);
 await test.step('TP11/tool.integration.configure-test/01',async()=>{
  const drawer=page.getByRole('dialog',{name:'New integration',exact:true});
  const saveAndTest=drawer.getByRole('button',{name:'Save and test',exact:true});
  await expect(saveAndTest).toBeEnabled();
  await saveAndTest.focus();
  await page.keyboard.press('Enter');
  await expect(panel(page).getByRole('status').filter({hasText:'Testing connection'})).toBeVisible();
  await expect(drawer).toBeHidden();
  await expect(panel(page).getByRole('heading',{name:'Support API',exact:true})).toBeFocused();
  expect(api.settings.calls.filter(call=>call.operation==='create-integration')).toHaveLength(1);
  expect(api.calls).toEqual([{operation:'test-integration',integration_id:'created-support_api'}]);
  await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));
  await expect(panel(page)).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(panel(page)).toBeVisible();
 });
 await test.step('TP11/tool.integration.configure-test/02',async()=>{
  pending.resolve();
  await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();
  await openSettingsSection(panel(page),'Connection settings');
  await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('');
  expect(api.settings.keys.get('created-support_api')).toBe('fixture-only-key');
 });
 await test.step('TP11/tool.integration.configure-test/03',async()=>{api.before=async()=>{};api.result={ok:false,error:'Do not echo fixture-only-key'};await panel(page).getByLabel('Name (required)',{exact:true}).fill('Saved despite test');await panel(page).getByRole('button',{name:'Save and test',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('Connection failed. Check the API URL and authentication.');expect(api.settings.records.get('created-support_api')?.display_name).toBe('Saved despite test');api.failure=503;await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText("Couldn't test this connection. Try again.");expect(api.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);await expect(panel(page)).not.toContainText('fixture-only-key');});
});
test('local/tool.integration.test.saved',async({page})=>{
 const api=await installIntegrationTesting(page),pending=deferred();api.before=()=>pending.promise;await editIntegration(page);await panel(page).getByLabel('Name (required)',{exact:true}).fill('Unsaved local name');await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-unsaved');
 await test.step('TP11/tool.integration.test.saved/01',async()=>{const button=panel(page).getByRole('button',{name:'Test connection',exact:true});await expect(button).toBeEnabled();await button.click();await expect(button).toBeDisabled();await page.keyboard.press('Enter');expect(api.calls).toEqual([{operation:'test-integration',integration_id:'saved-api'}]);expect(api.settings.calls.filter(call=>call.operation!=='retrieve-integration')).toHaveLength(0);expect(api.settings.records.get('saved-api')?.display_name).toBe('Inventory API');await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));await expect(panel(page)).toBeVisible();});
 await test.step('TP11/tool.integration.test.saved/02',async()=>{pending.resolve();await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();await expect(panel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('Unsaved local name');await expect(panel(page).getByLabel('API key',{exact:true})).toHaveValue('fixture-only-unsaved');api.before=async()=>{};api.result={ok:false,error:'Sensitive fixture-only-upstream'};await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('Connection failed.');api.failure=503;await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText("Couldn't test this connection.");api.failure=null;api.result={ok:true,error:null};await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();expect(api.settings.calls.filter(call=>call.operation!=='retrieve-integration')).toHaveLength(0);});
});
test('local/tool.integration.reference.use',async({page})=>{
 const api=await installToolAuthoring(page);await editIntegration(page);
 await test.step('TP11/tool.integration.reference.use/01',async()=>{const reference=panel(page).getByRole('region',{name:'Tool example',exact:true});await expect(reference).toBeVisible();await expect(reference).toContainText('integration.client("inventory_api")');await expect(reference).toContainText('@integrationDependencies.inventory_api required');await expect(reference).toContainText('@allowNet inventory.example.invalid');await expect(reference).not.toContainText('fixture-only');expect(await reference.locator('input[type="password"]').count()).toBe(0);});
 await test.step('TP11/tool.integration.reference.use/02',async()=>{await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));await openAuthoringDraft(page);const references=draftPanel(page).getByRole('region',{name:'Saved integrations',exact:true});await references.getByRole('button',{name:'Select Inventory API',exact:true}).click();await expect(draftPanel(page).getByRole('region',{name:'Tool example',exact:true})).toContainText('integration.client("inventory_api")');await expect(panel(page)).toHaveCount(0);expect(api.calls.filter(call=>call.operation==='register-tool')).toHaveLength(0);});
 await test.step('TP11/tool.integration.reference.use/03',async()=>{api.integration.settings.records.clear();api.integration.settings.sync();await clickSettledClose(draftPanel(page).getByRole('button',{name:'Close tool draft',exact:true}));await page.getByRole('button',{name:'Open draft lookup_account',exact:true}).click();const references=draftPanel(page).getByRole('region',{name:'Saved integrations',exact:true});await expect(references).toContainText('No integrations yet');await expect(references).toContainText(/Choose New integration.*Keep API keys out/i);await expect(draftPanel(page).getByRole('region',{name:'Tool example',exact:true})).toHaveCount(0);});
});
test('local/tool.integration.reference.create',async({page})=>{
 const api=await installToolAuthoring(page);await openAuthoringDraft(page);
 await test.step('TP11/tool.integration.reference.create/01',async()=>{await draftPanel(page).getByLabel('Name (required)',{exact:true}).fill('authoring_draft');await expect(draftPanel(page).getByRole('status').filter({hasText:'Draft saved'})).toBeVisible();await draftPanel(page).getByRole('region',{name:'Saved integrations',exact:true}).getByRole('button',{name:'New integration',exact:true}).click();const dialog=page.getByRole('dialog',{name:'New integration',exact:true});await expect(dialog).toBeVisible();await expect(dialog.locator('acorn-form > form')).toHaveCount(1);await fillIntegration(page,dialog);await dialog.getByRole('button',{name:'Save and test',exact:true}).click();const savedDialog=page.getByRole('dialog',{name:'Support API',exact:true});await expect(savedDialog.getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();await expect(savedDialog.getByLabel('API key',{exact:true})).toHaveValue('');await clickSettledClose(savedDialog.getByRole('button',{name:'Close integration settings',exact:true}));await expect(savedDialog).toBeHidden();await expect(draftPanel(page).getByLabel('Name (required)',{exact:true})).toHaveValue('authoring_draft');const references=draftPanel(page).getByRole('region',{name:'Saved integrations',exact:true});await references.getByRole('button',{name:'Select Support API',exact:true}).click();await expect(draftPanel(page).getByRole('region',{name:'Tool example',exact:true})).toContainText('integration.client("support_api")');expect(api.calls.filter(call=>call.operation==='register-tool')).toHaveLength(0);expect(api.integration.settings.calls.filter(call=>call.operation==='create-integration')).toHaveLength(1);expect(api.integration.calls).toHaveLength(1);});
});
test('local/tool.integration.test.stale',async({page})=>{
 const api=await installIntegrationTesting(page),pending=deferred();api.before=()=>pending.promise;await editIntegration(page);await expect(panel(page).getByRole('button',{name:'Test connection',exact:true})).toBeEnabled();
 await test.step('TP11/tool.integration.test.stale/01',async()=>{await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect.poll(()=>api.calls.length).toBe(1);await page.goto('/configuration/tools?section=integrations&product=commerce');await page.getByRole('button',{name:'View Unversioned API',exact:true}).click();pending.resolve();await expect(panel(page).getByRole('heading',{name:'Unversioned API',exact:true})).toBeVisible();await expect(panel(page)).not.toContainText('Connection successful.');await expect(panel(page)).not.toContainText('Testing connection');});
});
test('integration testing and secret-free example stay reachable with the keyboard at wide and narrow sizes',{ tag: '@viewport-matrix' }, async({page}, testInfo)=>{
 await installIntegrationTesting(page);const warnings:string[]=[],errors:string[]=[];page.on('console',message=>{if(message.type()==='warning'&&/acorn-|Vue warn/.test(message.text()))warnings.push(message.text());});page.on('pageerror',error=>errors.push(error.message));
 for(const width of viewportWidths([1440,390])){await page.setViewportSize({width,height:900});await editIntegration(page);const button=panel(page).getByRole('button',{name:'Test connection',exact:true});await button.focus();await page.keyboard.press('Enter');await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();await expect(panel(page).getByRole('heading',{name:'Connection test',exact:true})).toBeFocused();await panel(page).getByRole('button',{name:width===390?'Back to details':'Close connection test',exact:true}).click();await expect(button).toBeFocused();const example=panel(page).getByRole('region',{name:'Tool example',exact:true});await expect(example).toBeVisible();await example.scrollIntoViewIfNeeded();await page.screenshot({path:testInfo.outputPath(`agentflow-tools-tp11-example-${width}.png`),animations:'disabled'});await expect(panel(page).getByRole('button',{name:'Save and test',exact:true})).toHaveCount(0);expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await page.keyboard.press('Escape');await expect(panel(page)).toHaveCount(0);await expect(page.getByRole('button',{name:'View Inventory API',exact:true})).toBeFocused();}
 expect(warnings).toEqual([]);expect(errors).toEqual([]);
});
test('an unknown integration Test outcome offers request review and is not replayed on reopening',async({page})=>{
 const api=await installIntegrationTesting(page);api.disconnectAfter=true;await editIntegration(page);await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('We couldn’t confirm the test result');await expect(panel(page).getByRole('button',{name:'Test connection',exact:true})).toBeDisabled();await expect(panel(page).getByRole('button',{name:'Check saved integration',exact:true})).toHaveCount(0);await expect(panel(page).getByRole('checkbox')).toBeVisible();await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));await page.getByRole('button',{name:'View Inventory API',exact:true}).click();await expect(panel(page).getByRole('button',{name:'Test connection',exact:true})).toBeDisabled();await expect(panel(page).getByRole('region',{name:'Saved integration status',exact:true})).toContainText('Result unknown');expect(api.calls).toHaveLength(1);expect(api.settings.calls.filter(call=>call.operation!=='retrieve-integration')).toHaveLength(0);
});
test('accepted integration Test survives readback failure and its recovery only reads saved state',async({page})=>{
 const api=await installIntegrationTesting(page);await editIntegration(page);
 const row=page.getByRole('table',{name:'Integrations',exact:true}).getByRole('row').filter({hasText:'Inventory API'});
 const savedStatus=panel(page).getByRole('region',{name:'Saved integration status',exact:true});
 api.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();
 await expect(panel(page).getByRole('alert')).toContainText('The test finished. Refresh the integration');
 await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();
 await expect(row).toContainText('Verifying result');await expect(savedStatus).toContainText('Verifying result');
 api.settings.failure.clear();await panel(page).getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(panel(page).getByRole('alert')).toHaveCount(0);
 await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();
 await expect(row).toContainText('Passed this session');await expect(savedStatus).toContainText('Passed this session');
 expect(api.calls).toHaveLength(1);
});
test('integration test result is withheld when independently read saved metadata changed during the probe',async({page})=>{
 const api=await installIntegrationTesting(page),pending=deferred();api.before=()=>pending.promise;await editIntegration(page);await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect.poll(()=>api.calls.length).toBe(1);api.settings.records.get('saved-api')!.revision=5;api.settings.records.get('saved-api')!.base_url='https://changed.example.invalid/v2';api.settings.sync();pending.resolve();await expect(panel(page).getByRole('alert')).toContainText(/saved integration changed/i);await expect(panel(page)).not.toContainText('Connection successful.');await expect(panel(page).getByRole('button',{name:'Save',exact:true})).toHaveCount(0);expect(api.calls).toHaveLength(1);
});
test('a malformed accepted integration Test response remains unknown and cannot be submitted twice',async({page})=>{
 const api=await installIntegrationTesting(page);api.malformed=true;await editIntegration(page);await panel(page).getByRole('button',{name:'Test connection',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('We couldn’t confirm the test result');await expect(panel(page).getByRole('button',{name:'Test connection',exact:true})).toBeDisabled();await expect(panel(page).getByRole('button',{name:'Check saved integration',exact:true})).toHaveCount(0);await expect(panel(page).getByRole('checkbox')).toBeVisible();expect(api.calls).toHaveLength(1);
});
test('Save and test retries only a known rejected credential stage before starting the first test',async({page})=>{
 const api=await installIntegrationTesting(page);await editIntegration(page);api.settings.failure.set('configure-integration',{status:503,body:{message:'Known rejection.'}});await panel(page).getByLabel('Name (required)',{exact:true}).fill('Metadata accepted first');await panel(page).getByLabel('API key',{exact:true}).fill('fixture-only-new-key');await panel(page).getByRole('button',{name:'Save and test',exact:true}).click();await expect(panel(page).getByRole('alert')).toContainText('The credential couldn’t be replaced');expect(api.calls).toHaveLength(0);expect(api.settings.records.get('saved-api')?.revision).toBe(5);api.settings.failure.clear();await panel(page).getByRole('button',{name:'Save and test',exact:true}).click();await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();expect(api.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);expect(api.settings.calls.filter(call=>call.operation==='configure-integration')).toHaveLength(2);expect(api.calls).toHaveLength(1);expect(api.settings.keys.get('saved-api')).toBe('fixture-only-new-key');
});

test('Save and test keeps an invalid integration field visible and focused on a phone', async ({ page }) => {
 const api = await installIntegrationTesting(page);
 await page.setViewportSize({ width: 390, height: 844 });
 await editIntegration(page);
 const field = panel(page).getByLabel('API URL (required)', { exact: true });
 await field.fill('');
 await panel(page).getByRole('button', { name: 'Save and test', exact: true }).click();
 await expect(field).toHaveAttribute('aria-invalid', 'true');
 await expect(field).toBeFocused();
 await expect(panel(page).getByRole('heading', { name: 'Connection test', exact: true })).toBeHidden();
 expect(api.calls).toHaveLength(0);
 expect(api.settings.calls.filter(call => call.operation === 'update-integration')).toHaveLength(0);
});
