import { chooseDrawerAction, drawerActionTrigger } from './drawer-actions';
import { viewportWidths } from './viewport-lanes';
import {expect,test} from '@playwright/test';
import {installMcpDiscovery,openServer,panel as mcpPanel,removeServerTrigger,chooseRemoveServer,expectRemoveServerEnabled,removal} from './mcp-discovery-fixture';
import {deferred,edit,installSettings,openTool,panel as toolPanel} from './tools-settings-fixture';
import {editIntegration,installIntegrationSettings,integrationPanel} from './integration-settings-fixture';

test('MCP footer appears only for changed values and Clear restores fields and replacement secrets',async({page})=>{
 const api=await installMcpDiscovery(page);
 await openServer(page);
 const panel=mcpPanel(page),name=panel.getByLabel('Display name (required)',{exact:true});
 const footer=panel.locator('.unsaved-changes-framed');
 await expect(footer).toHaveCount(0);
 await expect(removeServerTrigger(page)).toBeVisible();
 await name.fill('Edited connector');
 await expect(footer).toContainText('There are unsaved changes');
 await name.fill('Static connector');
 await expect(footer).toHaveCount(0);
 await name.fill('Clear this name');
 await panel.getByLabel('Header 1',{exact:true}).fill('Authorization');
 await panel.getByLabel('Value 1',{exact:true}).fill('fixture-only-discard');
 await footer.getByRole('button',{name:'Clear',exact:true}).click();
 await expect(panel).toBeVisible();
 await expect(name).toHaveValue('Static connector');
 await expect(panel.getByLabel('Value 1',{exact:true})).toHaveValue('');
 await expect(footer).toHaveCount(0);
 await expect(panel.getByRole('heading',{name:'Static connector',exact:true})).toBeFocused();
 expect(api.settings.calls).toHaveLength(0);
 await expect(panel.getByRole('button',{name:'Remove server',exact:true})).toHaveCount(0);
 await chooseRemoveServer(page);
 await expect(removal(page)).toContainText('Static connector');
 await page.keyboard.press('Escape');
 await expect(removeServerTrigger(page)).toBeFocused();
 expect(api.calls.some(call=>call.operation==='delete-mcp-server')).toBe(false);
});

test('MCP Save preserves a failed credential draft after saving metadata and retries only that scope',async({page})=>{
 const api=await installMcpDiscovery(page),pending=deferred();
 await openServer(page);
 const panel=mcpPanel(page),footer=panel.locator('.unsaved-changes-framed');
 await panel.getByLabel('Display name (required)',{exact:true}).fill('Saved connector');
 await panel.getByLabel('Header 1',{exact:true}).fill('X-Replacement');
 await panel.getByLabel('Value 1',{exact:true}).fill('fixture-only-new');
 api.settings.failures.set('upsert-mcp-credential',{status:503,body:{message:'Credential replacement rejected.'}});
 api.settings.before=async call=>{if(call.operation==='update-mcp-server')await pending.promise;};
 await footer.getByRole('button',{name:'Save',exact:true}).click();
 await expect(footer.getByRole('button',{name:'Save',exact:true})).toBeDisabled();
 await expect(footer.getByRole('button',{name:'Clear',exact:true})).toBeDisabled();
 await expectRemoveServerEnabled(page,false);
 pending.resolve();
 await expect(panel.getByRole('alert')).toContainText('Credential replacement rejected');
 expect(api.settings.inspect().server?.display_name).toBe('Saved connector');
 await expect(panel.getByLabel('Value 1',{exact:true})).toHaveValue('fixture-only-new');
 await expect(footer).toContainText('There are unsaved changes');
 api.settings.failures.clear();
 await footer.getByRole('button',{name:'Save',exact:true}).click();
 await expect(footer).toHaveCount(0);
 expect(api.settings.inspect().headers).toEqual({'X-Replacement':'fixture-only-new'});
 expect(api.settings.calls.filter(call=>call.operation==='update-mcp-server')).toHaveLength(1);
 expect(api.settings.calls.filter(call=>call.operation==='upsert-mcp-credential')).toHaveLength(2);
 await expect(panel.getByLabel('Value 1',{exact:true})).toHaveValue('');
});

test('MCP Save validates credentials before writing changed metadata',async({page})=>{
 const api=await installMcpDiscovery(page);
 await openServer(page);
 const panel=mcpPanel(page);
 await panel.getByLabel('Display name (required)',{exact:true}).fill('Uncommitted connector');
 await panel.getByLabel('Header 1',{exact:true}).fill('Invalid header name');
 await panel.getByLabel('Value 1',{exact:true}).fill('fixture-only-new');
 await panel.getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel.getByRole('alert')).toContainText('HTTP header names');
 expect(api.settings.calls).toHaveLength(0);
 expect(api.settings.inspect().server?.display_name).toBe('Static connector');
 await expect(panel.getByLabel('Display name (required)',{exact:true})).toHaveValue('Uncommitted connector');
 await expect(panel.getByRole('button',{name:'Clear',exact:true})).toBeEnabled();
});

test('tool edit starts without a footer and Clear keeps editing the saved values',async({page})=>{
 const api=await installSettings(page);
 await openTool(page);
 await edit(page);
 const panel=toolPanel(page),footer=panel.locator('.unsaved-changes-framed');
 await expect(footer).toHaveCount(0);
 const description=panel.getByLabel('Description',{exact:true});
 await description.fill('Discard this tool edit');
 await expect(footer).toContainText('There are unsaved changes');
 await chooseDrawerAction(panel, 'Delete tool');
 const confirmation=page.getByRole('alertdialog',{name:'Delete tool',exact:true});
 await expect(confirmation).toContainText('Fetch customer');
 await expect(confirmation).toContainText('Unsaved changes will also be discarded.');
 await page.keyboard.press('Escape');
 await expect(drawerActionTrigger(panel)).toBeFocused();
 await expect(description).toHaveValue('Discard this tool edit');
 await footer.getByRole('button',{name:'Discard tool changes',exact:true}).click();
 await expect(description).toHaveValue('Authoritative description');
 await expect(footer).toHaveCount(0);
 await expect(description).toBeEditable();
 await description.fill('Saved tool edit');
 await footer.getByRole('button',{name:'Save tool settings',exact:true}).click();
 await expect(footer).toHaveCount(0);
 expect(api.inspect().description).toBe('Saved tool edit');
});

test('integration Clear restores saved values without a write and failed Save retains its footer',async({page})=>{
 const api=await installIntegrationSettings(page);
 await editIntegration(page);
 const panel=integrationPanel(page),footer=panel.locator('.unsaved-changes-framed');
 await expect(footer).toHaveCount(0);
 await expect(panel.getByRole('button',{name:'Save and test',exact:true})).toHaveCount(0);
 await panel.getByLabel('Name (required)',{exact:true}).fill('Discarded integration');
 await panel.getByLabel('API key',{exact:true}).fill('fixture-only-discard');
 await footer.getByRole('button',{name:'Clear',exact:true}).click();
 await expect(panel.getByLabel('Name (required)',{exact:true})).toHaveValue('Inventory API');
 await expect(panel.getByLabel('API key',{exact:true})).toHaveValue('');
 await expect(footer).toHaveCount(0);
 expect(api.calls.filter(call=>call.operation!=='retrieve-integration')).toHaveLength(0);
 api.failure.set('update-integration',{status:503,body:{message:'Save rejected.'}});
 await panel.getByLabel('Name (required)',{exact:true}).fill('Retained integration');
 await footer.getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel.getByRole('alert')).toContainText('request was rejected');
 await expect(footer).toContainText('There are unsaved changes');
 await expect(panel.getByLabel('Name (required)',{exact:true})).toHaveValue('Retained integration');
 api.failure.clear();
 await footer.getByRole('button',{name:'Save',exact:true}).click();
 await expect(panel).toHaveCount(0);
 expect(api.records.get('saved-api')?.display_name).toBe('Retained integration');
});

test('dirty footer and header action menu stay reachable at narrow widths and in RTL',{ tag: '@viewport-matrix' }, async({page})=>{
 await installMcpDiscovery(page);
 await page.emulateMedia({reducedMotion:'reduce'});
 for(const width of viewportWidths([1440,390,320])){
  await page.setViewportSize({width,height:900});
  await openServer(page);
  await page.locator('html').evaluate((element: HTMLElement)=>element.dir='rtl');
  const panel=mcpPanel(page),footer=panel.locator('.unsaved-changes-framed');
  await panel.getByLabel('Description',{exact:true}).fill('Changed settings');
  await expect(footer.getByRole('button',{name:'Save',exact:true})).toBeInViewport();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.screenshot({path:test.info().outputPath(`split-panel-actions-dirty-${width}.png`),animations:'disabled'});
  await removeServerTrigger(page).scrollIntoViewIfNeeded();
  await expect(removeServerTrigger(page)).toBeInViewport();
  await footer.getByRole('button',{name:'Clear',exact:true}).click();
  await expect(footer).toHaveCount(0);
  await expect(removeServerTrigger(page)).toBeVisible();
  await page.screenshot({path:test.info().outputPath(`split-panel-actions-clean-${width}.png`),animations:'disabled'});
 }
});
