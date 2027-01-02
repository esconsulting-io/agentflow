import { startupStatus } from "./startup-status";
import {test,expect,type Page} from '@playwright/test';
import {editIntegration,createIntegration,fillIntegration,integrationPanel as panel} from './integration-settings-fixture';
import {installIntegrationTesting} from './integration-testing-fixture';
import {installToolAuthoring,openAuthoringDraft,draftPanel} from './tool-authoring-fixture';
import {openSettingsSection} from './settings-sections';
import { clickSettledClose } from './drawer-actions';

const route='/configuration/tools?section=integrations';
const catalog=(page:Page)=>page.locator('[data-acorn-tabs-panel="integrations"]');
const addIntegration=(page:Page)=>page.getByRole('button',{name:'Add integration',exact:true});
const testButton=(page:Page)=>panel(page).getByRole('button',{name:'Test connection',exact:true});
const capture=async(page:Page,name:string)=>{if(process.env.AGENTFLOW_DESIGN_EVIDENCE){await page.evaluate(()=>document.fonts.ready);await page.screenshot({path:process.env.AGENTFLOW_DESIGN_EVIDENCE+'/'+name+'.png',animations:'disabled'});}};

test('Integrations uses Collection search, actions and results around its priority table',async({page})=>{
 const service=await installIntegrationTesting(page);
 await page.goto(route);
 const collection=catalog(page).locator('acorn-collection');
 await expect(collection).toHaveCount(1);
 await expect(page.getByRole('heading',{name:'Tools',exact:true,level:1})).toBeVisible();
 await expect(addIntegration(page)).toBeEnabled();
 const search=collection.getByRole('searchbox',{name:'Search integrations',exact:true});
 await capture(page,'collection-wide');
 await search.fill('unmatched integration');
 await expect(collection.getByRole('heading',{name:'No matching integrations',exact:true})).toBeVisible();
 await expect(collection).toContainText('Try a different search.');
 await capture(page,'no-results');
 await collection.getByRole('button',{name:'Show all integrations',exact:true}).last().click();
 await expect(search).toHaveValue('');
 await expect(collection.getByRole('table',{name:'Integrations',exact:true})).toBeVisible();
 service.settings.api.failures.set('integrations',503);
 await page.reload();
 await expect(collection.getByRole('heading',{name:'Couldn’t load integrations',exact:true})).toBeVisible();
 await capture(page,'collection-error');
 service.settings.api.failures.clear();
 await collection.getByRole('button',{name:'Retry',exact:true}).click();
 await expect(collection.getByRole('table',{name:'Integrations',exact:true})).toBeVisible();
 service.settings.api.host.permissions.manage=false;
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
 await expect(addIntegration(page)).toBeDisabled();
 await addIntegration(page).focus();
 await expect(addIntegration(page)).toHaveAccessibleDescription('Only an admin can add integrations.');
});

test('narrow tables preserve identity and connection outcome while details retain every saved status',async({page})=>{
 await installIntegrationTesting(page);
 await page.setViewportSize({width:390,height:844});
 await page.goto(route);
 const table=catalog(page).getByRole('table',{name:'Integrations',exact:true});
 await expect(table).toBeVisible();
 await expect(table.getByRole('columnheader',{name:'Installation',exact:true})).toHaveCount(0);
 await expect(table.getByRole('columnheader',{name:'Credentials',exact:true})).toHaveCount(0);
 await table.getByRole('columnheader',{name:'Connection test',exact:true}).scrollIntoViewIfNeeded();
 await expect(table.getByRole('columnheader',{name:'Connection test',exact:true})).toBeInViewport({ratio:0.99});
 await table.getByRole('button',{name:'View Inventory API',exact:true}).scrollIntoViewIfNeeded();
 await expect(table.getByRole('button',{name:'View Inventory API',exact:true})).toBeInViewport({ratio:0.99});
 await capture(page,'collection-narrow');
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.getByRole('button',{name:'View Inventory API',exact:true}).click();
 const facts=panel(page).getByRole('region',{name:'Saved integration status',exact:true});
 await expect(facts).toContainText('Custom API');
 await expect(facts).toContainText('Configured');
 await expect(facts).toContainText('No saved result');
 await expect(facts).toContainText('Fixture inventory description.');
 await capture(page,'details-narrow');
});

test('phone editing uses the work area and returns to the retained collection search',async({page})=>{
 await installIntegrationTesting(page);await page.setViewportSize({width:390,height:844});await page.goto(route);
 const collection=catalog(page).locator('acorn-collection'),search=collection.getByRole('searchbox',{name:'Search integrations',exact:true});
 await search.fill('Inventory');
 const source=collection.getByRole('button',{name:'View Inventory API',exact:true});await source.click();
 await expect(collection).toBeHidden();
 await expect.poll(()=>panel(page).evaluate(element=>element.getBoundingClientRect().height)).toBeGreaterThan(700);
 await openSettingsSection(panel(page),'Connection settings');
 const name=panel(page).getByLabel('Name',{exact:true});await name.fill('Retained phone draft');
 await page.setViewportSize({width:1440,height:900});await expect(collection).toBeVisible();await expect(name).toHaveValue('Retained phone draft');
 await page.setViewportSize({width:390,height:844});await expect(collection).toBeHidden();await expect(name).toHaveValue('Retained phone draft');
 await expect(panel(page).getByLabel('API key',{exact:true})).toBeInViewport();
 await expect(panel(page).getByRole('button',{name:'Save',exact:true})).toBeInViewport();
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await capture(page,'editing-narrow');
 await panel(page).getByRole('button',{name:'Clear',exact:true}).click();
 await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));
 await expect(search).toHaveValue('Inventory');await expect(collection).toBeVisible();await expect(source).toBeFocused();
});

test('integration examples use CodeViewer and copy only the generated public reference',async({page})=>{
 await page.addInitScript(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async(value:string)=>{(window as any).__integrationCopy=value;}}}));
 await installIntegrationTesting(page);await editIntegration(page);
 const viewer=panel(page).locator('acorn-code-viewer');
 await expect(viewer).toHaveCount(1);
 await viewer.scrollIntoViewIfNeeded();await capture(page,'code-viewer');
 await viewer.hover();
 await viewer.getByRole('button',{name:/copy/i}).click();
 await expect.poll(()=>page.evaluate(()=>(window as any).__integrationCopy)).toContain('integration.client("inventory_api")');
 const copied=await page.evaluate(()=>(window as any).__integrationCopy as string);
 expect(copied).toContain('@integrationDependencies.inventory_api required');
 expect(copied).not.toContain('fixture-only');
 await expect(panel(page).getByRole('button',{name:'Cancel',exact:true})).toHaveCount(0);
});

test('the create drawer Close returns focus after Keep editing',async({page})=>{
 await installIntegrationTesting(page);await createIntegration(page);
 await panel(page).getByLabel('Name',{exact:true}).fill('Retained draft');
 const close=panel(page).getByRole('button',{name:'Close integration settings',exact:true});
 await clickSettledClose(close);
 const decision=page.getByRole('alertdialog',{name:'Unsaved changes',exact:true});
 await expect(decision.getByRole('button',{name:'Keep editing',exact:true})).toBeFocused();
 await decision.getByRole('button',{name:'Keep editing',exact:true}).click();
 await expect(close).toBeFocused();
 await expect(panel(page).getByLabel('Name',{exact:true})).toHaveValue('Retained draft');
 await clickSettledClose(close);await decision.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(page.getByRole('button',{name:'Add integration',exact:true})).toBeFocused();
});

test('a lost test response permits metadata saves while preserving the no-replay guard',async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 await editIntegration(page);await panel(page).getByLabel('Name',{exact:true}).fill('Saved while waiting');
 await testButton(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('couldn’t confirm');
 await expect(panel(page).getByLabel('Name',{exact:true})).toBeEditable();
 await expect(panel(page).getByRole('button',{name:'Save and test',exact:true})).toBeDisabled();
 await panel(page).getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 await page.getByRole('button',{name:'View Saved while waiting',exact:true}).click();
 await expect(testButton(page)).toBeDisabled();
 await expect(panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true})).toContainText('check the API’s request logs');
 expect(service.calls).toHaveLength(1);
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);
});

test('manual test recovery requires review and never sends a request by itself',async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 await editIntegration(page);await testButton(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('couldn’t confirm');
 const row=catalog(page).getByRole('row').filter({hasText:'Inventory API'});
 await expect(row).toContainText('Result unknown');await expect(row).not.toContainText('Passed');
 await expect(panel(page).getByRole('button',{name:'Check saved integration',exact:true})).toHaveCount(0);
 await expect(testButton(page)).toBeDisabled();
 const recovery=panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true});
 const allow=recovery.getByRole('button',{name:'Allow a new test',exact:true});
 await expect(recovery.getByRole('checkbox')).toBeVisible();
 await capture(page,'unknown-test-recovery');
 await expect(allow).toBeDisabled();
 const checked=recovery.getByRole('checkbox');await checked.focus();await page.keyboard.press('Space');
 await expect(allow).toBeEnabled();await allow.click();
 await expect(recovery).toHaveCount(0);
 await expect(testButton(page)).toBeFocused();
 await expect(panel(page).getByRole('status').filter({hasText:'No test was sent'})).toBeVisible();
 const savedStatus=()=>panel(page).getByRole('region',{name:'Saved integration status',exact:true});
 await expect(savedStatus()).toContainText('Result unknown');
 await expect(row).toContainText('Result unknown');
 await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toHaveCount(0);
 expect(service.calls).toHaveLength(1);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));
 await page.getByRole('button',{name:'View Inventory API',exact:true}).click();
 await expect(testButton(page)).toBeEnabled();await expect(savedStatus()).toContainText('Result unknown');
 await expect(row).toContainText('Result unknown');
 await testButton(page).click();
 await expect(panel(page).getByRole('status').filter({hasText:'Connection successful.'})).toBeVisible();
 await expect(savedStatus()).toContainText('Passed this session');await expect(row).toContainText('Passed this session');
 expect(service.calls).toHaveLength(2);
});

test('request review preserves an unsaved draft without adopting newer saved data',async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 await editIntegration(page);await panel(page).getByLabel('Name',{exact:true}).fill('Local draft');
 await testButton(page).click();await expect(panel(page).getByRole('alert')).toContainText('couldn’t confirm');
 Object.assign(service.settings.records.get('saved-api')!,{revision:5,display_name:'Newer saved name'});service.sync();
 const recovery=panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true});
 await recovery.getByRole('checkbox').check();await recovery.getByRole('button',{name:'Allow a new test',exact:true}).click();
 const row=catalog(page).getByRole('row').filter({hasText:'Inventory API'});await expect(row).toContainText('Result unknown');
 await expect(panel(page).getByRole('button',{name:'Check saved integration',exact:true})).toHaveCount(0);
 await expect(panel(page).getByLabel('Name',{exact:true})).toHaveValue('Local draft');
 await expect(panel(page).getByRole('region',{name:'Saved integration status',exact:true})).toContainText('Result unknown');
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(0);
 expect(service.calls).toHaveLength(1);
});

for(const failure of ['readback','response'] as const)test(`an unknown test does not block recovery of an unconfirmed metadata save (${failure})`,async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 await editIntegration(page);await testButton(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('couldn’t confirm the test');
 if(failure==='readback')service.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 else service.settings.disconnectAfter='update-integration';
 await panel(page).getByLabel('Name',{exact:true}).fill('Metadata with unknown test');
 await panel(page).getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();
 await expect(panel(page).getByRole('alert')).toContainText(/confirm the sav|confirm the saved/);
 service.settings.failure.clear();
 await panel(page).getByRole('button',{name:'Check saved integration',exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 await page.getByRole('button',{name:'View Metadata with unknown test',exact:true}).click();
 await expect(panel(page).getByLabel('Name',{exact:true})).toBeEditable();
 await expect(testButton(page)).toBeDisabled();
 await expect(panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true})).toBeVisible();
 expect(service.calls).toHaveLength(1);
 expect(service.settings.calls.filter(call=>call.operation==='update-integration')).toHaveLength(1);
});

test('request review stays disabled until an unconfirmed save is reconciled',async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 await editIntegration(page);await testButton(page).click();
 const recovery=panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true});
 await recovery.getByRole('checkbox').check();
 service.settings.failure.set('retrieve-integration',{status:503,body:{message:'Readback unavailable.'}});
 await panel(page).getByLabel('Name',{exact:true}).fill('Unconfirmed saved metadata');
 await panel(page).getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();
 await expect(panel(page).getByRole('alert')).toContainText('Couldn’t confirm the saved changes');
 await expect(recovery.getByRole('checkbox')).toBeDisabled();
 await expect(recovery.getByRole('button',{name:'Allow a new test',exact:true})).toBeDisabled();
 await expect(recovery).toContainText('finish checking the save');
 await recovery.scrollIntoViewIfNeeded();
 await capture(page,'pending-save-review');
 expect(service.calls).toHaveLength(1);
});

test('review identifies the original test request after the API URL is edited and saved',async({page})=>{
 const service=await installIntegrationTesting(page);service.disconnectAfter=true;
 const original='https://inventory.example.invalid/v1',replacement='https://replacement.example.invalid/v2';
 await editIntegration(page);await testButton(page).click();
 await expect(panel(page).getByRole('alert')).toContainText('couldn’t confirm the test');
 await panel(page).getByLabel('API URL',{exact:true}).fill(replacement);
 await panel(page).getByRole('button',{name:/^Save(?: integration)?$/,exact:true}).click();
 await expect(panel(page)).toHaveCount(0);
 await page.getByRole('button',{name:'View Inventory API',exact:true}).click();
 await expect(panel(page).getByLabel('API URL',{exact:true})).toHaveValue(replacement);
 const recovery=panel(page).getByRole('region',{name:'Unconfirmed connection test',exact:true});
 await expect(recovery.getByText(original,{exact:true})).toBeVisible();
 await expect(recovery.getByText(replacement,{exact:true})).toHaveCount(0);
 await capture(page,'original-request-after-url-change');
 expect(service.calls).toHaveLength(1);
});

test('Collection loading and empty states and enlarged forms retain their actions',async({page})=>{
 const service=await installIntegrationTesting(page);service.settings.records.clear();service.sync();
 let release!:()=>void;const held=new Promise<void>(resolve=>release=resolve);
 service.settings.api.beforeRead=async view=>{if(view==='integrations')await held;};
 await page.goto(route);const collection=catalog(page).locator('acorn-collection');
 await expect(startupStatus(page)).toBeVisible();
 await expect(addIntegration(page)).toHaveCount(0);
 await capture(page,'collection-loading');release();
 await expect(collection.getByRole('heading',{name:'No integrations yet',exact:true})).toBeVisible();
 await capture(page,'collection-empty');
 await page.setViewportSize({width:390,height:844});await page.emulateMedia({forcedColors:'active',reducedMotion:'reduce'});
 await page.addStyleTag({content:':root {font-size:200%}'});
 await page.evaluate(()=>document.documentElement.dir='rtl');
 await addIntegration(page).click();
 await fillIntegration(page);const save=panel(page).getByRole('button',{name:/^Save(?: integration)?$/,exact:true});
 await expect(save).toBeInViewport();await expect(panel(page).getByRole('combobox',{name:'Auth',exact:true})).toHaveCount(1);
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await capture(page,'enlarged-rtl-forced-colors');
 await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));
 const decision=page.getByRole('alertdialog',{name:'Unsaved changes',exact:true});
 await expect(decision.getByRole('button',{name:'Keep editing',exact:true})).toBeFocused();
 await decision.getByRole('button',{name:'Discard changes',exact:true}).click();
 await expect(addIntegration(page)).toBeFocused();
});

test('nested integration creation uses the same recovery and keeps its tool draft',async({page})=>{
 const service=await installToolAuthoring(page);await openAuthoringDraft(page);
 await draftPanel(page).getByRole('region',{name:'Saved integrations',exact:true}).getByRole('button',{name:'New integration',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'New integration',exact:true});await fillIntegration(page,dialog);
 service.integration.disconnectAfter=true;
 await dialog.getByRole('button',{name:'Save and test',exact:true}).click();
 const saved=page.getByRole('dialog',{name:'Support API',exact:true});
 await expect(saved.getByRole('region',{name:'Unconfirmed connection test',exact:true})).toBeVisible();
 const recovery=saved.getByRole('region',{name:'Unconfirmed connection test',exact:true});
 await expect(recovery.getByText('https://support.example.invalid/v1',{exact:true})).toBeVisible();
 await expect(recovery.getByRole('checkbox')).toBeEnabled();
 await expect(saved.getByLabel('Name',{exact:true})).toBeEditable();
 await expect(saved.getByRole('button',{name:'Cancel',exact:true})).toHaveCount(0);
 await clickSettledClose(saved.getByRole('button',{name:'Close integration settings',exact:true}));
 await expect(draftPanel(page).getByLabel('Name',{exact:true})).toHaveValue('lookup_account');
 expect(service.integration.calls).toHaveLength(1);
});

function contrast(foreground:string,background:string){
 const luminance=(color:string)=>{const values=(color.match(/[\d.]+/g)??[]).slice(0,3).map(Number).map(value=>color.startsWith('color(')?value:value/255).map(value=>value<=.04045?value/12.92:((value+.055)/1.055)**2.4);return values.reduce((sum,value,index)=>sum+value*[.2126,.7152,.0722][index]!,0);};
 const a=luminance(foreground),b=luminance(background);return(Math.max(a,b)+.05)/(Math.min(a,b)+.05);
}
test('primary integration action uses light text in light theme and stays readable in normal, hover and pressed states',async({page})=>{
 await installIntegrationTesting(page);await page.goto(route);
 const add=page.getByRole('button',{name:'Add integration',exact:true});await expect(add).toBeEnabled();
 await expect(add).toHaveCSS('color','rgb(255, 255, 255)');
 const ratio=async()=>add.evaluate(element=>{const style=getComputedStyle(element);return{foreground:style.color,background:style.backgroundColor};});
 const normal=await ratio();expect(contrast(normal.foreground,normal.background)).toBeGreaterThanOrEqual(4.5);
 await add.hover();await page.waitForTimeout(200);const hover=await ratio();expect(contrast(hover.foreground,hover.background)).toBeGreaterThanOrEqual(4.5);
 await page.mouse.down();await page.waitForTimeout(200);const pressed=await ratio();await page.mouse.up();expect(contrast(pressed.foreground,pressed.background)).toBeGreaterThanOrEqual(4.5);
 await clickSettledClose(panel(page).getByRole('button',{name:'Close integration settings',exact:true}));
 await page.evaluate(()=>{document.documentElement.dataset.theme='dark';});
 const dark = await ratio();
 expect(contrast(dark.foreground, dark.background)).toBeGreaterThanOrEqual(4.5);
});
